import json
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import patch
import pytest
from regulatory import sgg,notify
from regulatory.collector import discover,checked_url
from regulatory.sync import sync,eligible,load_config
from regulatory.registry import connect

PDF=b'%PDF-1.4\ncontent\n%%EOF\n'
MEF='https://www.finances.gov.ma/fr/Pages/publications.aspx'
URL='https://www.finances.gov.ma/Publication/dgi/2026/NC737LF2026.pdf'

def test_final_mef_http_normalization():
    html=b'<html><a href="http://www.finances.gov.ma/Publication/dgi/2026/NC737LF2026.pdf">NC</a><a href="http://www.finances.gov.ma/Publication/db/A B.pdf">space</a><a href="http://evil.test/Publication/bad.pdf">bad</a><a href="http://www.finances.gov.ma/other.pdf">other</a><a href="http://www.finances.gov.ma:80/Publication/port.pdf">port</a></html>'
    assert discover(MEF,html)==['https://www.finances.gov.ma/Publication/db/A%20B.pdf',URL]
    with pytest.raises(ValueError): checked_url(URL.replace('https','http'))
    assert discover('https://www.sgg.gov.ma/',html)==[]

def page(sid):
    return ('<html><input name="__RequestVerificationToken" value="'+'a'*40+'"><script>"DesktopModules/MVC/TableListBO/BO/AjaxMethod";'+''.join(f'var ModuleId = {m}; var TabId = {t};' for m,t in sorted(sgg.MODULES[sid]))+'</script></html>').encode()

@pytest.mark.parametrize('sid',['SGG','SGG-AR'])
def test_final_sgg_public_protocol(sid):
    url='https://www.sgg.gov.ma/Bulletinofficiel.aspx'; calls=[]
    class Session:
        def get(self,u,extra=None,expected='index'):
            calls.append((u,extra,expected))
            if expected=='index': return page(sid)
            return json.dumps([{'BoUrl':f'/BO/FR/{extra["ModuleId"]}/2026/BO_7562_Fr.pdf'},{'BoUrl':f'/BO/FR/{extra["ModuleId"]}/2024/BO_1_Fr.pdf'}]).encode()
    result=sgg.collect({'url':url,'id':sid},Session())
    assert len(result[3])==2 and all('/2026/' in l for l in result[3])
    assert len(calls)==3 and all(c[0]==sgg.ENDPOINT for c in calls[1:])
    assert all(c[1]['RequestVerificationToken']=='a'*40 for c in calls[1:])

@pytest.mark.parametrize('raw',['https://evil.test/BO/FR/2873/2026/BO.pdf','https://www.sgg.gov.ma/other.pdf','https://www.sgg.gov.ma/BO/FR/2873/2026/BO.pdf?x=1'])
def test_final_sgg_rejects_invalid_row(raw):
    with pytest.raises(ValueError): sgg.parse_rows(json.dumps([{'BoUrl':raw}]))

def test_final_sgg_refusal_no_retry():
    calls=[]
    class Session:
        def get(self,u,extra=None,expected='index'):
            calls.append(u)
            if expected=='index': return page('SGG')
            raise ValueError('HTTP 403')
    with pytest.raises(ValueError,match='403'): sgg.collect({'url':'https://www.sgg.gov.ma/','id':'SGG'},Session())
    assert len(calls)==2

def test_final_catalog_changed_hold():
    with pytest.raises(ValueError): sgg.page_parameters(page('SGG').replace(b'2873',b'2874'),'SGG')

def test_final_queued_docs_without_repeating_discovery(tmp_path):
    db=connect(tmp_path);cfg={'sources':[{'id':'MEF','url':MEF,'kind':'index','title':'MEF'}]};calls=[]
    html=b'<html>'+b''.join(f'<a href="/{i}.pdf">x</a>'.encode() for i in range(10))+b'</html>'
    def t(url,expected):
        calls.append((url,expected));return (url,'text/html',html) if expected=='index' else (url,'application/pdf',PDF)
    try:
        assert sync(db,cfg,t,due=True)[0]=='HOLD'
        assert sync(db,cfg,t,due=True)[0]=='PASS'
        assert len([x for x in calls if x[1]=='index'])==1
        assert db.execute('SELECT count(*) FROM packs').fetchone()[0]==10
        assert sync(db,cfg,t,due=True)[1][0]['status']=='NOT_DUE'
        assert len(calls)==11
    finally:db.close()

def test_final_blocked_dgi_remains_hold(tmp_path):
    db=connect(tmp_path)
    try:
        cfg={'sources':[{'id':'DGI-NC','kind':'index','url':MEF,'title':'blocked','hold_reason':'HTTP 405'}]}
        status,r=sync(db,cfg,lambda *a,**k:pytest.fail('blocked source contacted'),due=True)
        assert status=='HOLD' and r[0]['errors']==['HTTP 405']
    finally:db.close()

def test_final_config_and_scope():
    cfg=load_config(Path(__file__).resolve().parents[1]/'referentiels/regulatory/sources.json');s={x['id']:x for x in cfg['sources']}
    assert eligible(s['MEF-PUBLICATIONS'],URL)
    assert not eligible(s['CNSS'],'https://www.cnss.ma/sitemap.xml')
    assert not eligible(s['MEF-PUBLICATIONS'],'https://www.finances.gov.ma/Publication/dgi/2026/rapport-activité-2025-DGI.pdf')
    assert eligible(s['MEF-PLF2027'],'https://www.finances.gov.ma/Publication/db/2027/corps-PLF2027-fr.pdf')
    assert not eligible(s['MEF-PLF2027'],'https://www.finances.gov.ma/Publication/db/2027/Rapport-Dette-publique_Fr.pdf')

def test_final_monitor_read_only_dedupe(tmp_path):
    db=connect(tmp_path);db.close();before=(tmp_path/'registry.sqlite3').read_bytes();sent=[];cfg={'sources':[{'id':'CNC'}]};now=datetime.now(timezone.utc)
    assert notify.notify(tmp_path,cfg,deliver=sent.append,at=now)=='SENT'
    assert notify.notify(tmp_path,cfg,deliver=sent.append,at=now+timedelta(days=1))=='NOT_DUE'
    assert notify.notify(tmp_path,cfg,deliver=sent.append,at=now+timedelta(days=15))=='SENT'
    assert len(sent)==2 and '48 heures' in sent[0]['issues'][0]
    assert (tmp_path/'registry.sqlite3').read_bytes()==before

def test_final_notification_failure_keeps_no_stamp(tmp_path):
    db=connect(tmp_path);db.close()
    def fail(summary): raise OSError('SMTP offline')
    with pytest.raises(OSError): notify.notify(tmp_path,{'sources':[]},deliver=fail)
    assert not (tmp_path/'notification.json').exists()

def test_final_storage_guard(tmp_path):
    db=connect(tmp_path)
    try:
        cfg={'sources':[{'id':'DGI','url':URL,'kind':'document','title':'test'}],'limits':{'max_registry_bytes':1,'min_free_bytes':1}}
        status,r=sync(db,cfg,lambda u,expected:(u,'application/pdf',PDF))
        assert status=='HOLD' and 'STORAGE_LIMIT' in r[0]['errors'][0]
        assert db.execute('SELECT count(*) FROM versions').fetchone()[0]==0
    finally:db.close()
