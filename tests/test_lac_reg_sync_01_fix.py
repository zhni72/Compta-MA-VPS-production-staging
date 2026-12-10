from unittest.mock import patch
import ssl
import pytest
from regulatory import collector as c
from regulatory.sync import load_config, sync
from regulatory.cli import CONFIG
from regulatory.registry import connect

PDF=b'%PDF-1.4\ncontent\n%%EOF\n'
URL='https://www.cnss.ma/test.pdf'

def test_encoded_document_and_embed():
    html=b'<html><iframe src="/BO/FR/2026/BO%2Epdf"></iframe><object data="/x.pdf"></object><a href="https://evil.test/a.pdf">x</a></html>'
    assert c.discover('https://www.sgg.gov.ma/',html)==['https://www.sgg.gov.ma/BO/FR/2026/BO%2Epdf','https://www.sgg.gov.ma/x.pdf']

def test_timeout_no_fallback():
    with patch.object(c,'_fetch_python',side_effect=TimeoutError('CONNECT_TIMEOUT')),patch.object(c,'_fetch_windows') as win:
        with pytest.raises(TimeoutError): c.fetch(URL)
        win.assert_not_called()

def test_windows_cert_fallback():
    with patch.object(c.os,'name','nt'),patch.object(c,'_fetch_python',side_effect=ssl.SSLCertVerificationError('cert')),patch.object(c,'_fetch_windows',return_value=(URL,'application/pdf',PDF)) as win:
        assert c.fetch(URL)[2]==PDF
        win.assert_called_once()

def test_windows_redirect_refused():
    with patch.object(c,'_windows_request',return_value=(307,{'Location':'https://evil.test/file.pdf'},b'')) as req:
        with pytest.raises(ValueError): c._fetch_windows(URL,c.HOSTS,'document')
        req.assert_called_once()

def test_windows_redirect_validated():
    with patch.object(c,'_windows_request',side_effect=[(307,{'Location':'https://cnss.ma/file.pdf'},b''),(200,{'Content-Type':'application/pdf','Content-Length':str(len(PDF))},PDF)]):
        assert c._fetch_windows(URL,c.HOSTS,'document')[0]=='https://cnss.ma/file.pdf'

def test_windows_wrong_content():
    with patch.object(c,'_windows_request',return_value=(200,{'Content-Type':'application/pdf'},b'<html>error</html>')):
        with pytest.raises(ValueError): c._fetch_windows(URL,c.HOSTS,'document')

def test_config_preserves_and_adds():
    cfg=load_config(CONFIG)
    assert len(cfg['seeds'])==5
    assert {x['id'] for x in cfg['sources']}=={'SGG','CNC','DGI-NC','DGI-CGI2026','CNSS','SGG-AR','SGG-FR-ACCUEIL','MEF-PUBLICATIONS','SGG-AR-ACCUEIL','MEF-PLF2027'}

def test_supplement_does_not_mask_failure(tmp_path):
    db=connect(tmp_path/'state')
    cfg={'sources':[{'id':'DGI-NC','kind':'index','url':'https://www.tax.gov.ma/test','title':'DGI'},{'id':'MEF-PUBLICATIONS','kind':'index','url':'https://www.finances.gov.ma/test','title':'MEF','link_terms':['circulaire']}]}
    def transport(url,expected):
        if 'tax.gov' in url: raise ValueError('HTTP 405')
        if expected=='index': return url,'text/html',b'<html><a href="/circulaire.pdf">x</a><a href="/other.pdf">y</a></html>'
        assert 'circulaire' in url
        return url,'application/pdf',PDF
    try:
        status,report=sync(db,cfg,transport)
        assert status=='HOLD' and report[0]['status']=='HOLD' and report[1]['status']=='PASS' and report[1]['links']==1
    finally: db.close()


def test_literal_sgg_bo_only():
    html=b'<html><script>var a="/BO/AR/3111/2026/BO_7564_Ar.pdf"; var b="/other.pdf";</script></html>'
    assert c.discover('https://www.sgg.gov.ma/',html)==['https://www.sgg.gov.ma/BO/AR/3111/2026/BO_7564_Ar.pdf']

def test_curl_certificate_fallback_scope():
    with patch.object(c.os,'name','nt'),patch.object(c,'_fetch_python',side_effect=ssl.SSLCertVerificationError('cert')),patch.object(c,'_fetch_windows') as win:
        with pytest.raises(OSError,match='CERTIFICATE_VERIFY_FAILED'):
            c.fetch('https://www.finances.gov.ma/test.pdf')
        win.assert_not_called()
