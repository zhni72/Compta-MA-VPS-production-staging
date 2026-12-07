"""One bounded collection pass and persistent monitoring, no accounting access."""
import json
import http.client
from urllib.parse import unquote
from datetime import datetime,timedelta,timezone
from .collector import fetch, discover, checked_url, HOSTS
from .registry import now, record, event, transaction

INTERVAL=timedelta(days=15)
BATCH=8


def load_config(path):
    with open(path,encoding='utf-8') as f:
        cfg=json.load(f)
    ids=set()
    for s in cfg['sources']:
        if s['id'] in ids or s['kind'] not in ('index','document'):
            raise ValueError('Source dupliquee ou invalide')
        ids.add(s['id'])
        checked_url(s['url'])
    if not ids:
        raise ValueError('Aucune source')
    return cfg


def sync(c,cfg,transport=fetch,due=False):
    report=[]
    with transaction(c):
        started=now()
        c.execute("INSERT OR IGNORE INTO meta VALUES('initialized',?)",(started,))
        for s in cfg['sources']:
            sid,url,kind=s['id'],s['url'],s['kind']
            last=c.execute('SELECT value FROM meta WHERE key=?',('ok:'+sid,)).fetchone()
            if due and last and datetime.now(timezone.utc)-datetime.fromisoformat(last[0])<INTERVAL:
                report.append({'source':sid,'status':'NOT_DUE'})
                continue
            errors=[]; changes=[]; backlog=0; links=[]
            try:
                final,mime,data=transport(url,expected=kind)
                changes.append(record(c,sid,url,final,mime,data,'INDEX' if kind=='index' else 'ONLINE',s['title'])[0])
                if kind=='index':
                    links=discover(final,data)
                    if s.get("link_terms"):
                        links=[link for link in links if any(unquote(term).casefold() in unquote(link).casefold() for term in s["link_terms"])]
                    if not links:
                        errors.append('Aucun lien documentaire direct: couverture a verifier')
                    for link in links:
                        c.execute('INSERT OR IGNORE INTO queue(source,url) VALUES(?,?)',(sid,link))
            except (OSError,ValueError,TimeoutError,http.client.HTTPException) as e:
                errors.append(str(e))
            if kind=='index' and links:
                cutoff=(datetime.now(timezone.utc)-INTERVAL).isoformat(timespec='seconds')
                # One attempt per URL per run; previously failed links remain pending.
                pending=c.execute('SELECT url FROM queue WHERE source=? AND (last_ok IS NULL OR last_ok<=?) ORDER BY last_attempt IS NOT NULL,last_attempt,url LIMIT ?',(sid,cutoff,BATCH)).fetchall()
                for row in pending:
                    link=row[0]
                    c.execute('UPDATE queue SET last_attempt=? WHERE source=? AND url=?',(now(),sid,link))
                    try:
                        final,mime,data=transport(link,expected='document')
                        changes.append(record(c,sid,link,final,mime,data,'ONLINE')[0])
                        c.execute('UPDATE queue SET last_ok=? WHERE source=? AND url=?',(now(),sid,link))
                    except (OSError,ValueError,TimeoutError,http.client.HTTPException) as e:
                        errors.append(f'{link}: {e}')
                backlog=c.execute('SELECT count(*) FROM queue WHERE source=? AND (last_ok IS NULL OR last_ok<=?)',(sid,cutoff)).fetchone()[0]
            status='HOLD' if errors or backlog else 'PASS'
            detail={'source':sid,'status':status,'errors':errors,'pending':backlog,'links':len(links),'changes':changes}
            report.append(detail)
            if status=='PASS':
                c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',('ok:'+sid,now()))
            else:
                event(c,'COLLECTION_HOLD',detail)
        status='PASS' if all(r['status'] in ('PASS','NOT_DUE') for r in report) else 'HOLD'
        c.execute('INSERT INTO runs(started,finished,status,detail) VALUES(?,?,?,?)',(started,now(),status,json.dumps(report,ensure_ascii=False)))
    return status,report


def monitor(c,cfg,at=None):
    at=at or datetime.now(timezone.utc)
    issues=[]
    with transaction(c):
        for s in cfg['sources']:
            last=c.execute('SELECT value FROM meta WHERE key=?',('ok:'+s['id'],)).fetchone()
            if not last or at-datetime.fromisoformat(last[0])>INTERVAL+timedelta(days=1):
                issues.append({'source':s['id'],'last_success':last[0] if last else None})
        if issues:
            event(c,'MISSED_OR_UNQUALIFIED',issues)
    return issues
