"""One read-only online qualification pass of the changed public connectors."""
import argparse
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from .cli import CONFIG
from .collector import fetch
from .sync import load_config, discover_source, ERRORS

TARGETS=('SGG','SGG-AR','MEF-PUBLICATIONS','SGG-AR-ACCUEIL','MEF-PLF2027')

def probe(s):
    out={'source':s['id']}
    try:
        final,mime,data,links=discover_source(s)
        out.update(index='PASS', links=len(links), final_url=final)
        if s['id']=='MEF-PUBLICATIONS':
            chosen=[x for x in links if x.endswith('/NC737LF2026.pdf')]
            chosen+= [x for x in links if 'corps-plf' in x.lower()][:1]
            if not chosen: raise ValueError('MEF: document fiscal attendu absent')
        elif s['id']=='MEF-PLF2027':
            chosen=[x for x in links if 'corps-plf' in x.lower()][:1]
        else:
            # One current BO example, no bulk download during qualification.
            chosen=sorted(links,key=lambda x:('/2026/' in x or '/2027/' in x,'/BO_' in x,x),reverse=True)[:1]
        if not chosen: raise ValueError('Aucun echantillon pertinent')
        docs=[]
        for link in chosen:
            dest,kind,body=fetch(link,expected='document')
            docs.append({'url':dest,'mime':kind,'bytes':len(body),'sha256':hashlib.sha256(body).hexdigest()})
        out.update(status='PASS_TECHNIQUE',samples=docs)
    except ERRORS as e:
        out.update(status='HOLD',error=str(e))
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',default=str(CONFIG));p.add_argument('--online',action='store_true',required=True);args=p.parse_args()
    cfg=load_config(args.config)
    selected=[s for s in cfg['sources'] if s['id'] in TARGETS]
    if {s['id'] for s in selected}!=set(TARGETS): raise SystemExit('HOLD: sources attendues absentes')
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(probe,selected))
    print(json.dumps({'results':results,'registry_writes':0,'accounting_db_writes':0,'qualification':'PASS_TECHNIQUE' if all(r['status']=='PASS_TECHNIQUE' for r in results) else 'HOLD','residual':['DGI-NC: HTTP 405; complement MEF, couverture non equivalente','CNSS: timeout VPS; couverture sociale non qualifiee']},ensure_ascii=True,indent=2))
    return 0 if all(r['status']=='PASS_TECHNIQUE' for r in results) else 2

if __name__=='__main__': sys.exit(main())
