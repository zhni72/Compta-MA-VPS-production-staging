"""Bounded documentary collection; independent discovery and backlog cadence."""
import json
import http.client
import shutil
from pathlib import Path
from urllib.parse import unquote
from datetime import datetime,timedelta,timezone
from .collector import fetch, discover, checked_url
from .registry import now, record, event, transaction
from . import sgg

INTERVAL=timedelta(days=15)
BATCH=8
ERRORS=(OSError,ValueError,TimeoutError,http.client.HTTPException)


def load_config(path):
    with open(path,encoding='utf-8') as f:
        cfg=json.load(f)
    ids=set()
    for s in cfg['sources']:
        if s['id'] in ids or s['kind'] not in ('index','document'):
            raise ValueError('Source dupliquee ou invalide')
        ids.add(s['id']); checked_url(s['url'])
        if s.get('catalog') and (s['catalog']!='sgg' or s['id'] not in sgg.MODULES or s['kind']!='index'):
            raise ValueError('Catalogue non autorise')
    if not ids: raise ValueError('Aucune source')
    limits=cfg.get('limits',{})
    if limits and any(type(limits.get(k)) is not int or limits[k]<=0 for k in ('max_registry_bytes','min_free_bytes')):
        raise ValueError('Limites de stockage invalides')
    return cfg


def eligible(s,link):
    value=unquote(link).casefold()
    return (not s.get('link_terms') or any(unquote(t).casefold() in value for t in s['link_terms'])) and not any(unquote(t).casefold() in value for t in s.get('exclude_terms',[]))


def discover_source(s,transport=fetch,catalog=sgg.collect):
    if s.get('hold_reason'): raise ValueError(s['hold_reason'])
    if s.get('catalog')=='sgg':
        final,mime,data,links=catalog(s)
    else:
        final,mime,data=transport(s['url'],expected=s['kind'])
        links=discover(final,data) if s['kind']=='index' else []
    links=[link for link in links if eligible(s,link)]
    if s['kind']=='index' and not links:
        raise ValueError('Aucun lien documentaire direct: couverture a verifier')
    return final,mime,data,links


def recent(c,key):
    row=c.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
    return bool(row and datetime.now(timezone.utc)-datetime.fromisoformat(row[0])<INTERVAL)


def stamp(c,key):
    c.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',(key,now()))


def guard_capacity(c,cfg,size):
    limits=cfg.get('limits')
    if not limits: return
    path=Path(c.execute('PRAGMA database_list').fetchone()[2])
    current=c.execute('PRAGMA page_count').fetchone()[0]*c.execute('PRAGMA page_size').fetchone()[0]
    # Reserve room for the transaction journal and metadata; no purge.
    if current+size+1024*1024>limits['max_registry_bytes'] or shutil.disk_usage(path.parent).free<limits['min_free_bytes']+3*size+16*1024*1024:
        raise ValueError('STORAGE_LIMIT: collecte suspendue; aucune purge')


def sync(c,cfg,transport=fetch,due=False,catalog=sgg.collect):
    report=[]; started=now()
    with transaction(c):
        c.execute("INSERT OR IGNORE INTO meta VALUES('initialized',?)",(started,))
    for s in cfg['sources']:
        sid,url,kind=s['id'],s['url'],s['kind']
        with transaction(c):
            errors=[]; changes=[]; links=[]; backlog=0; skipped=0
            cutoff=(datetime.now(timezone.utc)-INTERVAL).isoformat(timespec='seconds')
            if s.get('hold_reason'):
                errors.append(s['hold_reason'])
            elif kind=='document' and due and recent(c,'ok:'+sid):
                report.append({'source':sid,'status':'NOT_DUE'}); continue
            else:
                discover_due=(not due or not recent(c,'discovered:'+sid) or kind=='document')
                if discover_due:
                    try:
                        final,mime,data,links=discover_source(s,transport,catalog)
                        guard_capacity(c,cfg,len(data))
                        changes.append(record(c,sid,url,final,mime,data,'INDEX' if kind=='index' else 'ONLINE',s['title'])[0])
                        if kind=='index':
                            for link in links:
                                c.execute('INSERT OR IGNORE INTO queue(source,url) VALUES(?,?)',(sid,link))
                            stamp(c,'discovered:'+sid)
                    except ERRORS as e:
                        errors.append(str(e))
                if kind=='index':
                    # New/failed URLs and periodic refreshes are independent of discovery.
                    # Old out-of-scope rows are preserved, never erased.
                    rows=c.execute('SELECT url FROM queue WHERE source=? AND (last_ok IS NULL OR last_ok<=?) ORDER BY last_attempt IS NOT NULL,last_attempt,url',(sid,cutoff)).fetchall()
                    pending=[r[0] for r in rows if eligible(s,r[0])]
                    skipped=len(rows)-len(pending)
                    if not discover_due and not pending:
                        report.append({'source':sid,'status':'NOT_DUE','pending':0,'excluded_pending':skipped}); continue
                    for link in pending[:BATCH]:
                        c.execute('UPDATE queue SET last_attempt=? WHERE source=? AND url=?',(now(),sid,link))
                        try:
                            final,mime,data=transport(link,expected='document')
                            guard_capacity(c,cfg,len(data))
                            changes.append(record(c,sid,link,final,mime,data,'ONLINE')[0])
                            c.execute('UPDATE queue SET last_ok=? WHERE source=? AND url=?',(now(),sid,link))
                        except ERRORS as e:
                            errors.append(f'{link}: {e}')
                    rows=c.execute('SELECT url FROM queue WHERE source=? AND (last_ok IS NULL OR last_ok<=?)',(sid,cutoff)).fetchall()
                    backlog=sum(eligible(s,r[0]) for r in rows)
            status='HOLD' if errors or backlog else 'PASS'
            detail={'source':sid,'status':status,'errors':errors,'pending':backlog,'links':len(links),'changes':changes,'excluded_pending':skipped}
            report.append(detail)
            if status=='PASS': stamp(c,'ok:'+sid)
            else: event(c,'COLLECTION_HOLD',detail)
    status='PASS' if all(r['status'] in ('PASS','NOT_DUE') for r in report) else 'HOLD'
    with transaction(c):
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
        if issues: event(c,'MISSED_OR_UNQUALIFIED',issues)
    return issues
