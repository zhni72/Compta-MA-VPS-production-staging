"""Mesures de géométrie sur les gabarits réellement rendus par le serveur de test.
Aucun accès réseau ou navigateur distant. Dépendances facultatives déjà installées.
"""
from pathlib import Path
import re
import base64
import os
import shutil
import pytest


@pytest.mark.parametrize("scope", ["shell", "business"] )
def test_geometry_fq01(client, scope):
    playwright = pytest.importorskip('playwright.sync_api')
    chrome = os.environ.get('LAC_FQ01_CHROMIUM') or shutil.which('chromium') or shutil.which('chrome')
    if not chrome:
        pytest.skip('Chromium local absent; géométrie non qualifiée')
    assert client.post('/connexion', data={'email':'admin@test.ma','password':'MotDePasse123','next':'/'},follow_redirects=False).status_code == 303
    static = Path(__file__).resolve().parents[1] / 'app/web/static'
    def inline(html):
        def css(m):
            path = static/m.group(1)
            return '<style>'+path.read_text(encoding='utf-8')+'</style>' if path.is_file() else ''
        def js(m):
            path = static/m.group(1)
            return '<script>'+path.read_text(encoding='utf-8')+'</script>' if path.is_file() else ''
        def img(m):
            path = static/m.group(1)
            return 'src="data:image/png;base64,'+base64.b64encode(path.read_bytes()).decode()+'"' if path.is_file() else 'src=""'
        html = re.sub(r'<link[^>]+href="/static/([^"?]+\.css)(?:\?[^" ]+)?"[^>]*>', css, html)
        html = re.sub(r'<script[^>]+src="/static/([^"?]+\.js)(?:\?[^" ]+)?"[^>]*></script>', js, html)
        return re.sub(r'src="/static/([^"?]+\.png)"',img,html)
    pages={}
    urls = ('/', '/parametres/exercices', '/formation', '/assistance') if scope=='shell' else ('/tiers','/tiers/nouveau','/factures','/factures/nouvelle','/reglements','/ecritures','/ecritures/nouvelle','/comptes','/etats/balance','/etats/grand-livre','/etats/cpc','/etats/bilan','/etats/journal','/tva','/tva/edi','/parametres/societe','/parametres/utilisateurs','/immobilisations','/immobilisations/etats','/immobilisations/nouvelle','/audit','/rapprochement','/stocks','/greffe','/paie','/liasse','/parametres/espaces')
    for url in urls:
        response=client.get(url,follow_redirects=False)
        assert response.status_code==200,(url,response.status_code)
        pages[url]=inline(response.text)
    with playwright.sync_playwright() as p:
        browser=p.chromium.launch(executable_path=chrome,headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        try:
            for width in ((1440,1024,768,390) if scope=="shell" else (1440,390)):
                page=browser.new_page(viewport={'width':width,'height':900},offline=True)
                try:
                    for url,html in pages.items():
                        page.set_content(html,wait_until='domcontentloaded')
                        page.wait_for_timeout(40)
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+2'),(width,url,'overflow',page.evaluate('document.documentElement.scrollWidth'))
                        if url=='/parametres/exercices':
                            row=page.locator('.exercice-actions').first
                            assert row.locator('a').count()==2
                            assert row.locator('details').count()==1
                            row.locator('summary').click()
                            assert row.locator('details').get_attribute('open') is not None
                            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+2'),(width,url,'open overflow')
                            for button in row.locator('button').all():
                                assert button.is_visible()
                            table=page.locator('table.data').first
                            assert table.locator('xpath=..').evaluate('(el)=>el.scrollWidth >= el.clientWidth')
                        if url=='/' and width>=1024:
                            pairs=page.locator('.context-picker').evaluate_all('fs=>fs.map(f=>[f.querySelector("select")?.getBoundingClientRect().height,f.querySelector("button")?.getBoundingClientRect().height])')
                            assert all(abs(a-b)<=1 for a,b in pairs if a is not None and b is not None),(width,pairs)
                        # Native table rows: edges of visible cell boxes must agree.
                        gaps=page.locator('table.data tr').evaluate_all("""rs=>rs.flatMap(r=>{let cells=Array.from(r.cells).filter(c=>c.getBoundingClientRect().height>0 && c.rowSpan===1);if(cells.length<2)return [];let a=cells.map(c=>c.getBoundingClientRect());return [Math.max(...a.map(x=>x.top))-Math.min(...a.map(x=>x.top)),Math.max(...a.map(x=>x.bottom))-Math.min(...a.map(x=>x.bottom))]})""")
                        assert all(g<=1 for g in gaps),(width,url,'row geometry',max(gaps))
                        print('GEOMETRY',width,url,'PASS',flush=True)
                finally:page.close()
        finally:browser.close()
