import json
import sqlite3
import hashlib
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
import pytest
from regulatory.collector import checked_url,discover,validate_content,public_addresses,MAX_BYTES
from regulatory.registry import connect,transaction,record
from regulatory.sync import sync,monitor,load_config
from regulatory.packs import transition
from regulatory.cli import seed,safe_root

PDF=b'%PDF-1.4\ncontent\n%%EOF\n'
URL='https://www.finances.gov.ma/test.pdf'
INDEX='https://www.finances.gov.ma/index.aspx'
CFG={'sources':[{'id':'MEF','url':URL,'kind':'document','title':'test'}]}

@pytest.fixture
def db(tmp_path):
    c=connect(tmp_path/'state'); yield c; c.close()

def transport(url,expected): return url,'application/pdf',PDF

@pytest.mark.parametrize('url',['http://www.finances.gov.ma/a','https://localhost/a','https://www.finances.gov.ma.evil.test/a','https://a@www.finances.gov.ma/a','https://www.finances.gov.ma:8443/a','https://www.finances.gov.ma\\@evil.test/a'])
def test_unsafe_urls(url):
    with pytest.raises(ValueError): checked_url(url)

def test_dns_private():
    with patch('socket.getaddrinfo',return_value=[(2,1,6,'',('127.0.0.1',443))]):
        with pytest.raises(ValueError): public_addresses('www.finances.gov.ma')

def test_content_checks():
    assert validate_content(PDF,'application/pdf')=='application/pdf'
    for body,mime in [(b'<html>blocked</html>','application/pdf'),(b'%PDF-1.4','application/pdf'),(b'<?xml version="1.0"?><!DOCTYPE foo><foo/>','application/xml')]:
        with pytest.raises(ValueError): validate_content(body,mime)

def test_discovery():
    data=b'<html><a href="/test.pdf#page=1">pdf</a><a href="/test.pdf">duplicate</a><a href="https://bad.test/evil.pdf">bad</a><a href="/page">html</a></html>'
    assert discover(INDEX,data)==[URL]

def test_sync_dedupe_and_due(db):
    assert sync(db,CFG,transport)[0]=='PASS'
    assert sync(db,CFG,transport)[0]=='PASS'
    assert db.execute('select count(*) from blobs').fetchone()[0]==1
    assert db.execute('select count(*) from packs').fetchone()[0]==1
    assert sync(db,CFG,lambda *_a,**_k: pytest.fail('network called'),due=True)[1][0]['status']=='NOT_DUE'

def test_changed_preserved(db):
    sync(db,CFG,transport)
    sync(db,CFG,lambda url,expected:(url,'application/pdf',PDF.replace(b'content',b'changed')))
    versions=db.execute('select * from versions order by id').fetchall()
    assert len(versions)==2 and versions[1]['previous_id']==versions[0]['id']
    assert db.execute('select data from blobs where sha=?',(versions[0]['sha'],)).fetchone()[0]==PDF

def test_index_and_backlog(db):
    cfg={'sources':[{'id':'MEF','url':INDEX,'kind':'index','title':'test'}]}
    html=b'<html>'+b''.join(f'<a href="/{i}.pdf">x</a>'.encode() for i in range(9))+b'</html>'
    def t(url,expected): return (url,'text/html',html) if expected=='index' else transport(url,expected)
    assert sync(db,cfg,t)[0]=='HOLD'
    assert sync(db,cfg,t)[0]=='PASS'
    assert db.execute('select count(*) from packs').fetchone()[0]==9

def test_empty_index_hold(db):
    cfg={'sources':[{'id':'MEF','url':INDEX,'kind':'index','title':'test'}]}
    assert sync(db,cfg,lambda u,expected:(u,'text/html',b'<html>empty</html>'))[0]=='HOLD'

def test_failure_and_missed(db):
    def fail(*a,**k): raise OSError('network down')
    assert sync(db,CFG,fail)[0]=='HOLD'
    assert monitor(db,CFG)
    sync(db,CFG,transport)
    assert not monitor(db,CFG)
    assert monitor(db,CFG,datetime.now(timezone.utc)+timedelta(days=17))

def test_lock_and_rollback(db,tmp_path):
    other=connect(tmp_path/'state')
    try:
        with transaction(db):
            with pytest.raises(sqlite3.OperationalError):
                with transaction(other): pass
        with pytest.raises(RuntimeError):
            with transaction(db):
                record(db,'x',URL,URL,'application/pdf',PDF,'ONLINE'); raise RuntimeError()
        assert db.execute('select count(*) from versions').fetchone()[0]==0
    finally: other.close()

def test_pack_gates(db):
    sync(db,CFG,transport)
    with pytest.raises(ValueError): transition(db,1,'APPROVED','a','bad')
    transition(db,1,'ANALYZED','a','impact to review')
    with pytest.raises(ValueError): transition(db,1,'REVIEWED','b','check')
    transition(db,1,'REVIEWED','b','checked','Article X','2026-01-01','2026-01-02')
    with pytest.raises(ValueError): transition(db,1,'APPROVED','b','bad')
    transition(db,1,'APPROVED','c','ok')
    with pytest.raises(ValueError): transition(db,1,'INTEGRATED','c','no release')
    transition(db,1,'INTEGRATED','c','release','',release_ref='a'*40)
    assert db.execute('select status from packs').fetchone()[0]=='INTEGRATED'

def test_seed_idempotent_atomic(db,tmp_path):
    (tmp_path/'a.pdf').write_bytes(PDF)
    doc={'path':'a.pdf','sha256':hashlib.sha256(PDF).hexdigest(),'source':'MEF','title':'local'}
    cfg={'seeds':[doc]}
    seed(db,cfg,tmp_path); seed(db,cfg,tmp_path)
    assert db.execute('select count(*) from versions').fetchone()[0]==1
    assert db.execute('select count(*) from packs').fetchone()[0]==0
    with pytest.raises(ValueError): seed(db,{'seeds':[dict(doc,source='other'),dict(doc,sha256='bad')]},tmp_path)
    assert db.execute('select count(*) from versions').fetchone()[0]==1

def test_state_guard():
    from regulatory.cli import REPO
    with pytest.raises(ValueError): safe_root(REPO/'state')

def test_config():
    from regulatory.cli import CONFIG
    cfg=load_config(CONFIG)
    assert len(cfg['seeds'])==5 and {s['id'] for s in cfg['sources']} >= {'SGG','CNC','DGI-NC','DGI-CGI2026','CNSS'}

def test_foreign_sqlite_refused(tmp_path):
    foreign=tmp_path/'registry.sqlite3'
    c=sqlite3.connect(foreign); c.execute('create table accounting(x int)'); c.commit(); c.close()
    before=foreign.read_bytes()
    with pytest.raises(ValueError): connect(tmp_path)
    assert foreign.read_bytes()==before

def test_registry_reopens(tmp_path):
    c=connect(tmp_path); c.close(); c=connect(tmp_path)
    assert c.execute('PRAGMA application_id').fetchone()[0]==0x4C414352
    c.close()
