"""Operator CLI; all state outside the project; explicit online opt-in."""
import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from .registry import connect,transaction,record,event
from .collector import validate_content,MAX_BYTES
from .sync import load_config,sync,monitor
from .packs import transition

REPO=Path(__file__).resolve().parents[1]
CONFIG=REPO/'referentiels'/'regulatory'/'sources.json'


def safe_root(root):
    p=Path(root).resolve()
    if p==REPO or REPO in p.parents or p in REPO.parents:
        raise ValueError('Stockage externe au depot obligatoire')
    return p


def seed(c,cfg,library):
    library=Path(library).resolve()
    result=[]
    with transaction(c):
        for doc in cfg['seeds']:
            p=(library/doc['path']).resolve()
            if library not in p.parents or not p.is_file() or p.stat().st_size>MAX_BYTES:
                raise ValueError('Fichier historique absent ou invalide: '+doc['path'])
            data=p.read_bytes()
            if hashlib.sha256(data).hexdigest()!=doc['sha256']:
                raise ValueError('Empreinte historique differente: '+doc['path'])
            mime=validate_content(data,'application/pdf')
            status,vid,sha=record(c,doc['source'],'local:'+doc['path'],'',mime,data,'LOCAL',doc['title'],doc.get('publication_date'))
            result.append({'version':vid,'status':status,'sha256':sha,'title':doc['title']})
        event(c,'SEED',result)
    return result


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state',required=True)
    p.add_argument('--config',default=str(CONFIG))
    sub=p.add_subparsers(dest='cmd',required=True)
    a=sub.add_parser('seed'); a.add_argument('--library',required=True)
    a=sub.add_parser('sync'); a.add_argument('--online',action='store_true',required=True); a.add_argument('--due',action='store_true')
    sub.add_parser('monitor'); sub.add_parser('status'); sub.add_parser('packs'); sub.add_parser('documents')
    a=sub.add_parser('export-original'); a.add_argument('version',type=int); a.add_argument('--destination',required=True)
    a=sub.add_parser('transition'); a.add_argument('pack',type=int); a.add_argument('target',choices=['ANALYZED','REVIEWED','APPROVED','REJECTED','INTEGRATED']); a.add_argument('--actor',required=True); a.add_argument('--note',required=True); a.add_argument('--legal-ref'); a.add_argument('--publication-date'); a.add_argument('--effective-date'); a.add_argument('--release-ref')
    a=sub.add_parser('export-approved')
    args=p.parse_args(argv)
    c=None
    try:
        cfg=load_config(args.config)
        c=connect(safe_root(args.state))
        rc=0
        if args.cmd=='seed': result=seed(c,cfg,args.library)
        elif args.cmd=='sync':
            status,result=sync(c,cfg,due=args.due); rc=0 if status=='PASS' else 2
        elif args.cmd=='monitor':
            result=monitor(c,cfg); rc=2 if result else 0
        elif args.cmd=='status':
            result={'versions':c.execute('SELECT count(*) FROM versions').fetchone()[0],'blobs':c.execute('SELECT count(*) FROM blobs').fetchone()[0],'last_run':[dict(r) for r in c.execute('SELECT * FROM runs ORDER BY id DESC LIMIT 1')],'alerts':[dict(r) for r in c.execute("SELECT * FROM events WHERE kind IN ('COLLECTION_HOLD','MISSED_OR_UNQUALIFIED') ORDER BY id DESC LIMIT 20")]}
        elif args.cmd=='documents': result=[dict(r) for r in c.execute('SELECT v.*,b.mime,length(b.data) AS size FROM versions v JOIN blobs b ON b.sha=v.sha ORDER BY v.id')]
        elif args.cmd=='export-original':
            row=c.execute('SELECT b.sha,b.mime,b.data FROM versions v JOIN blobs b ON b.sha=v.sha WHERE v.id=?',(args.version,)).fetchone()
            if not row or hashlib.sha256(row['data']).hexdigest()!=row['sha']:
                raise ValueError('Version absente ou empreinte invalide')
            dest=safe_root(args.destination)
            dest.mkdir(parents=True,exist_ok=True)
            ext='.pdf' if row['mime']=='application/pdf' else '.bin'
            path=dest/(row['sha']+ext)
            with path.open('xb') as f: f.write(row['data'])
            result={'path':str(path),'sha256':row['sha']}
        elif args.cmd=='packs': result=[dict(r) for r in c.execute('SELECT p.*,v.url,v.sha,v.previous_id FROM packs p JOIN versions v ON v.id=p.version_id ORDER BY p.id')]
        elif args.cmd=='transition':
            transition(c,args.pack,args.target,args.actor,args.note,args.legal_ref,args.publication_date,args.effective_date,args.release_ref); result={'status':args.target,'pack':args.pack}
        elif args.cmd=='export-approved':
            # Metadata only; operator still must approve publication rights and publish manually.
            result=[dict(r) for r in c.execute("SELECT p.id,p.status,p.legal_ref,p.publication_date,p.effective_date,v.url,v.sha,p.release_ref FROM packs p JOIN versions v ON v.id=p.version_id WHERE p.status IN ('APPROVED','INTEGRATED') ORDER BY p.id")]
        print(json.dumps({'operation':args.cmd,'result':result,'exit_code':rc},ensure_ascii=True,indent=2))
        if rc: print('LAC_REG_SYNC=HOLD',file=sys.stderr)
        return rc
    except (OSError,ValueError,sqlite3.Error,KeyError) as e:
        print('LAC_REG_SYNC=HOLD: '+str(e),file=sys.stderr)
        return 2
    finally:
        if c: c.close()

if __name__=='__main__':
    sys.exit(main())
