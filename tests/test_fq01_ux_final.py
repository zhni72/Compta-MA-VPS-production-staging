"""Recette UX différentielle : HTML réel, données fictives, réseau bloqué."""
from datetime import date
from pathlib import Path
import os, shutil, re, base64
import pytest
from app.services import accounting, greffe, training, professional
from test_workspace02_training import setup

WIDTHS=(320,360,390,412,430,600,768,820,1024,1025,1180,1280,1366,1440,1920,2560,3840)
PAGES=('/', '/etats/journal?year=2026','/etats/grand-livre?year=2026&account_number=5141','/etats/balance?year=2026','/etats/bilan?year=2026','/etats/cpc?year=2026','/etats/esg?year=2026','/etats/etic?year=2026','/audit','/formation','/parametres/espaces','/greffe?year=2026','/mon-compte','/assistance','/parametres/exercices','/tva','/liasse','/factures/nouvelle','/ecritures/nouvelle','/paie','/stocks','/immobilisations','/tiers')

def test_ux_final(client,db,ctx,setup):
    pw=pytest.importorskip('playwright.sync_api')
    chrome=os.environ.get('LAC_FQ01_CHROMIUM') or shutil.which('chromium') or shutil.which('chrome')
    if not chrome: pytest.skip('Chromium absent : HOLD navigateur')
    admin,learner,other,trainer,_=setup
    c=ctx['company']
    for i in range(3):
        accounting.create_entry(db,company_id=c.id,fiscal_year=accounting.get_fiscal_year(db,c.id,2026),journal=accounting.get_journal(db,c.id,'OD'),entry_date=date(2026,3,i+1),label='Écriture de qualification : libellé long pour vérifier le retour à la ligne',lines=[{'account_number':'5141','debit':1234567.89},{'account_number':'7111','credit':1234567.89}],created_by=admin.id,validate=True)
    greffe.creer_depot(db,company=c,exercice=2026,user_id=admin.id,forme_juridique='SARL',date_ag=date(2027,2,1))
    for name in ('Groupe fictif actif','Groupe fictif archivé'):
        g=training.create_space(db,admin.id,name,'group')
        training.enroll(db,admin.id,g.id,learner.id,'learner');training.enroll(db,admin.id,g.id,trainer.id,'trainer')
        if 'archivé' in name:training.archive(db,admin.id,g.id)
    professional.create_organization(db,admin.id,'Entreprise de qualification','enterprise')
    professional.create_organization(db,admin.id,'Fiduciaire de qualification','cabinet')
    db.commit()
    assert client.post('/connexion',data={'email':'admin@test.ma','password':'MotDePasse123','next':'/'},follow_redirects=False).status_code==303
    html={}
    for url in PAGES:
        r=client.get(url,follow_redirects=False);assert r.status_code==200,(url,r.status_code);html[url]=r.text
    assert 'Écriture de qualification' in html[PAGES[1]] and 'Écriture de qualification' in html[PAGES[2]]
    assert 'Groupe fictif actif' in html['/formation'] and 'Groupe fictif archivé' in html['/formation']
    assert 'Entreprise de qualification' in html['/parametres/espaces'] and 'Taxes et certificat' in html['/greffe?year=2026']
    root=Path(__file__).resolve().parents[1]/'app/web/static'
    def inline(text):
        def css(m):
            f=root/m.group(1);return '<style>'+f.read_text()+'</style>' if f.is_file() else ''
        def js(m):
            f=root/m.group(1);return '<script>'+f.read_text()+'</script>' if f.is_file() else ''
        def img(m):
            f=root/m.group(1);return 'src="data:image/png;base64,'+base64.b64encode(f.read_bytes()).decode()+'"' if f.is_file() else 'src=""'
        text=re.sub(r'<link[^>]+href="/static/([^"?]+\.css)(?:\?[^" ]+)?"[^>]*>',css,text)
        text=re.sub(r'<script[^>]+src="/static/([^"?]+\.js)(?:\?[^" ]+)?"[^>]*></script>',js,text)
        return re.sub(r'src="/static/([^"?]+\.png)"',img,text)
    html={url:inline(text) for url,text in html.items()}
    errors=[]
    with pw.sync_playwright() as p:
        b=p.chromium.launch(executable_path=chrome,headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        context=b.new_context(viewport={'width':1440,'height':900},offline=True)
        page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
        try:
            for width in WIDTHS:
                page.set_viewport_size({'width':width,'height':900})
                for url in PAGES:
                    page.goto('about:blank');page.set_content(html[url],wait_until='load')
                    result=page.evaluate(r'''() => {
                      const r=e=>e.getBoundingClientRect(), vis=e=>e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
                      const bad=[];for(const f of document.querySelectorAll('form.filters')) {
                        const es=[...f.querySelectorAll('.field > input:not([type=hidden]),.field > select, :scope > .btn')].filter(vis);
                        for(let i=0;i<es.length;i++)for(let j=i+1;j<es.length;j++){const a=r(es[i]),b=r(es[j]);if(Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>10 && Math.abs(a.bottom-b.bottom)>1.05)bad.push([es[i].name||es[i].textContent,es[j].name||es[j].textContent,a.bottom,b.bottom]);}}
                      const clipped=[...document.querySelectorAll('table.data .num')].filter(vis).filter(e=>e.scrollWidth>e.clientWidth+2).map(e=>e.textContent.trim());
                      const wrong=[...document.querySelectorAll('table.data .text-cell')].filter(e=>!['left','start'].includes(getComputedStyle(e).textAlign)).map(e=>e.textContent);
                      const dateBroken=[...document.querySelectorAll('table.data .date-cell, table.data .code')].filter(vis).filter(e=>{const text=e.textContent.trim();if(!/^(?:\d{2}\/\d{2}\/\d{4}(?: \d{2}:\d{2}:\d{2})?|[A-Z]+\d{5,}|\d{4,})$/.test(text))return false;const range=document.createRange();range.selectNodeContents(e);return [...range.getClientRects()].some(x=>x.height>0)&&new Set([...range.getClientRects()].filter(x=>x.width>0).map(x=>Math.round(x.top))).size>1;}).map(e=>e.textContent.trim());
                      const squeezed=[...document.querySelectorAll('table.data thead th')].filter(vis).filter(e=>e.textContent.trim().length>3&&r(e).width<28).map(e=>e.textContent.trim());
                      return {overflow:document.documentElement.scrollWidth-innerWidth,bad,clipped,wrong,dateBroken,squeezed};}''')
                    assert result['overflow']<=2 and not result['bad'] and not result['clipped'] and not result['wrong'] and not result['dateBroken'] and not result['squeezed'],(width,url,result)
                    if url==PAGES[7]:assert page.locator('table.data th.num').count()>0 and page.locator('table.data td.num').first.evaluate('e=>getComputedStyle(e).textAlign')=='right'
                    if url==PAGES[11]:assert page.locator('.grid.align-start').count()==1
                    print('UX_VIEWPORT',width,url,'PASS',flush=True)
            for width in (320,820,1024,1440):
                page.set_viewport_size({'width':width,'height':800});page.goto('about:blank');page.set_content(html['/'],wait_until='load')
                if width<=1024:
                    toggle=page.locator('.nav-toggle');assert toggle.is_visible();toggle.click()
                    assert page.locator('#main-nav').get_attribute('aria-modal')=='true'
                    assert page.locator('.nav-close').evaluate('e=>document.activeElement===e')
                    page.keyboard.press('Escape');assert toggle.evaluate('e=>document.activeElement===e')
                    assert page.locator('#main-nav').evaluate('e=>e.inert');page.locator('.ws-context-toggle').click();assert page.locator('#global-company').is_visible()
                else:assert not page.locator('.nav-toggle').is_visible()
                page.locator('#personal-menu > summary').click();assert page.locator('#personal-menu a[href="/assistance"]').is_visible()
                panel=page.locator('.personal-menu-panel').bounding_box();assert panel['x']>=0 and panel['x']+panel['width']<=width+1,(width,panel)
                page.keyboard.press('Escape');assert page.locator('#personal-menu > summary').evaluate('e=>document.activeElement===e')
                for url,sel in [('/formation','.training-card'),('/parametres/espaces','.org-card')]:
                    page.goto('about:blank');page.set_content(html[url],wait_until='load');first=page.locator(sel).first;first.locator('details > summary').first.click()
                    assert first.locator('details').first.get_attribute('open') is not None and page.evaluate('document.documentElement.scrollWidth<=innerWidth+2'),(width,url,'open')
                print('UX_INTERACTION',width,'PASS',flush=True)
            # The native table remains complete and its horizontal scroll is keyboard reachable.
            page.set_viewport_size({'width':320,'height':700});page.goto('about:blank');page.set_content(html[PAGES[3]],wait_until='load')
            scrollers=page.locator('[data-ux-scroll-focus]');assert scrollers.count()>0
            scroller=scrollers.first;scroller.focus();assert scroller.evaluate('e=>document.activeElement===e')
            assert scroller.get_attribute('role')=='region' and scroller.get_attribute('aria-label')
            page.keyboard.press('ArrowRight');page.wait_for_timeout(250);assert scroller.evaluate('e=>e.scrollLeft')>0
            # Portrait and landscape on a touch context; important controls >= 44 CSS px.
            touch=b.new_context(viewport={'width':820,'height':600},has_touch=True,is_mobile=True,offline=True)
            try:
                t=touch.new_page();t.set_content(html[PAGES[2]],wait_until='load')
                assert t.evaluate('matchMedia("(pointer:coarse)").matches')
                assert t.locator('form.filters button').evaluate('e=>e.getBoundingClientRect().height')>=44
                assert t.locator('form.filters input[type=search]').evaluate('e=>e.getBoundingClientRect().height')>=44
                assert t.evaluate('document.documentElement.scrollWidth<=innerWidth+2')
            finally:touch.close()
            print('UX_SCROLL_KEYBOARD_AND_TOUCH=PASS',flush=True)
            evidence=os.environ.get('LAC_UX_EVIDENCE_DIR')
            if evidence:
                dest=Path(evidence);dest.mkdir(parents=True,exist_ok=True)
                for width in (390,1440):
                    page.set_viewport_size({'width':width,'height':900})
                    for name,url in [('grand-livre',PAGES[2]),('balance',PAGES[3]),('formation',PAGES[9]),('organisations',PAGES[10]),('greffe',PAGES[11])]:
                        page.goto('about:blank');page.set_content(html[url],wait_until='load')
                        page.screenshot(path=str(dest/f'{name}-{width}.png'),full_page=False)
            assert not errors,errors
        finally:context.close();b.close()
