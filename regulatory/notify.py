"""Independent read-only documentary monitor and TLS SMTP summary.
Configuration is external; no application DB or application credentials imported.
"""
import argparse
import hashlib
import json
import os
import re
import smtplib
import sqlite3
import ssl
import tempfile
from datetime import datetime,timedelta,timezone
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from .cli import CONFIG,safe_root
from .sync import load_config,INTERVAL


def report(state,cfg,at=None):
    at=at or datetime.now(timezone.utc)
    db=state/'registry.sqlite3'
    if not db.is_file() or db.is_symlink(): raise ValueError('Registre absent ou invalide')
    with closing(sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=10)) as c:
        c.execute('PRAGMA query_only=ON')
        if c.execute('PRAGMA application_id').fetchone()[0]!=0x4C414352: raise ValueError('Registre non reconnu')
        last=c.execute('SELECT finished,status FROM runs ORDER BY id DESC LIMIT 1').fetchone()
        issues=[]
        if not last or at-datetime.fromisoformat(last[0])>timedelta(days=2): issues.append('Ordonnanceur: absence de passage termine depuis 48 heures')
        elif last[1]!='PASS': issues.append('Dernier passage: '+last[1])
        for s in cfg['sources']:
            row=c.execute('SELECT value FROM meta WHERE key=?',('ok:'+s['id'],)).fetchone()
            if s.get('hold_reason') or not row or at-datetime.fromisoformat(row[0])>INTERVAL+timedelta(days=1): issues.append(s['id']+': couverture non qualifiee ou echeance depassee')
        pending=c.execute("SELECT count(*) FROM packs WHERE status IN ('DETECTED','ANALYZED','REVIEWED')").fetchone()[0]
        maxid=c.execute('SELECT coalesce(max(id),0) FROM packs').fetchone()[0]
    return {'issues':issues,'pending_review':pending,'latest_pack_id':maxid}


def send(summary):
    host=os.environ['LAC_REG_SMTP_HOST'];port=int(os.environ['LAC_REG_SMTP_PORT'])
    sender=os.environ['LAC_REG_SMTP_FROM'];recipient=os.environ['LAC_REG_SMTP_TO']
    for a in (sender,recipient):
        if not re.fullmatch(r'[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+',a): raise ValueError('Adresse SMTP invalide')
    if port not in (465,587): raise ValueError('Port SMTP TLS requis: 465 ou 587')
    msg=EmailMessage();msg['From']=sender;msg['To']=recipient;msg['Subject']='LACOMPTA - veille reglementaire'
    msg.set_content(json.dumps(summary,ensure_ascii=False,indent=2)+'\nAucune regle comptable modifiee automatiquement.')
    ctx=ssl.create_default_context()
    smtp=smtplib.SMTP_SSL(host,port,timeout=20,context=ctx) if port==465 else smtplib.SMTP(host,port,timeout=20)
    with smtp:
        if port==587: smtp.ehlo();smtp.starttls(context=ctx);smtp.ehlo()
        smtp.login(os.environ['LAC_REG_SMTP_USER'],os.environ['LAC_REG_SMTP_PASSWORD'])
        if smtp.send_message(msg): raise OSError('SMTP: destinataire refuse')


def notify(state,cfg,deliver=send,at=None,force=False):
    at=at or datetime.now(timezone.utc);summary=report(state,cfg,at)
    stamp=state/'notification.json'
    if stamp.is_symlink(): raise ValueError('Lien symbolique notification interdit')
    previous=json.loads(stamp.read_text()) if stamp.is_file() else {}
    digest=hashlib.sha256(json.dumps(summary,sort_keys=True).encode()).hexdigest()
    unchanged=previous.get('digest')==digest
    if not force and unchanged and at-datetime.fromisoformat(previous['at'])<INTERVAL: return 'NOT_DUE'
    deliver(summary)
    fd,name=tempfile.mkstemp(dir=state,prefix='.notification-')
    try:
        with os.fdopen(fd,'w') as f: json.dump({'digest':digest,'at':at.isoformat()},f);f.flush();os.fsync(f.fileno())
        os.replace(name,stamp)
    finally:
        if os.path.exists(name): os.unlink(name)
    return 'SENT'


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--state',required=True);p.add_argument('--config',default=str(CONFIG));p.add_argument('--send',action='store_true',required=True);p.add_argument('--force',action='store_true');a=p.parse_args()
    try: print('REGULATORY_NOTIFICATION='+notify(safe_root(a.state),load_config(a.config),force=a.force))
    except Exception as e: print('REGULATORY_NOTIFICATION=HOLD '+type(e).__name__);return 2
    return 0

if __name__=='__main__': raise SystemExit(main())
