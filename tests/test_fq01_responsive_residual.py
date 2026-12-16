"""Recette ciblée des templates réels, hors réseau, sur données fictives.
Ne démarre pas l'application, n'accède pas à une base et ne teste pas le RBAC.
Exécution directe : python tests/test_fq01_responsive_residual.py
"""
import argparse
import os
import re
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace as NS

from jinja2 import Environment, FileSystemLoader, select_autoescape

WIDTHS = (320, 360, 390, 412, 430, 600, 768, 820, 1024, 1025, 1180, 1280, 1281, 1366, 1440, 1920)
LABELS = dict(draft='Brouillon', validated='Validée', partially_paid='Partiellement réglée', paid='Réglée', cancelled='Annulée')
BADGES = dict(zip(LABELS, ('badge-grey', 'badge-blue', 'badge-orange', 'badge-green', 'badge-red')))
NAME = 'Administrateur de qualification — Prénom et nom professionnel très longs'

def amount(value):
    return f'{Decimal(str(value or 0)):,.2f}'.replace(',', ' ').replace('.', ',')

def fixture(empty=False):
    records = [NS(id=i+1, number=None if i==0 else f'FV20260000{i}', invoice_date=date(2026, 10, 22), due_date=date(2027, 1, 15), invoice_type='vente' if i%2==0 else 'achat', is_credit_note=i==4, partner_id=i, total_ht=Decimal('12345678.90')+i, total_vat=Decimal('2469135.78'), total_ttc=Decimal('14814814.68')+i, remaining_amount=Decimal('12345678.90')+i, status=status) for i,status in enumerate(LABELS)]
    unpaid = records[1:3]
    company=NS(id=1,name='SOCIÉTÉ DE QUALIFICATION — COMPTABILITÉ MAROC SARL AU')
    values=dict(title='Tableau de bord',app_name='LACOMPTA',user=NS(full_name=NAME),workspace_role_codes=['ADMIN'],workspace_platform_admin=True,workspace_accounting_available=True,workspace_formation_available=True,workspace_admin=True,workspace_dossiers=[company],workspace_years=[2025,2026],workspace_read_year=2026,company=company,year=2026,today=date(2026,12,15),is_demo=True,active='tableau-de-bord',csrf_token='fixture',resultat=79840,total_produits=432000,total_charges=352160,tva_periode='12/2026',tva_regime='mensuel',tva_a_payer=500,tva_collectee=2500,tva_deductible=2000,tresorerie=230500,creances_clients=90200,dettes_fournisseurs=15080,nb_factures_impayees=len(unpaid),echeance_tva_en_retard=True,echeance_tva_statut='en_retard',echeance_tva_periode='2026-01',echeance_tva=date(2026,2,28),echeance_tva_libelle_statut='En retard',derniers_documents=[] if empty else records,factures_impayees=[] if empty else unpaid,tiers_map={i: ('CLT-DEMO-01 — Client Formation Alpha et département administratif à dénomination longue (fictif)' if i!=3 else 'FOURNISSEUR'+('LONG'*16)) for i in range(len(records))},STATUS_LABELS=LABELS,STATUS_BADGES=BADGES)
    return values

def render(root, values):
    env=Environment(loader=FileSystemLoader(root/'app/web/templates'),autoescape=select_autoescape(['html']))
    env.filters.update(amount=amount,money=lambda x:amount(x)+' DH',date_fr=lambda x:x.strftime('%d/%m/%Y') if x else '')
    env.globals['can_web_action']=lambda user,action: True
    html=env.get_template('dashboard.html').render(**values)
    static=root/'app/web/static'
    html=re.sub(r'<link[^>]+href="/static/([^"?]+\.css)"[^>]*>',lambda m:'<style>'+ (static/m[1]).read_text(encoding='utf-8')+'</style>',html)
    html=re.sub(r'<script[^>]+src="/static/([^"?]+\.js)"[^>]*></script>',lambda m:'<script>'+ (static/m[1]).read_text(encoding='utf-8')+'</script>',html)
    # Emblème non nécessaire à la mesure des cellules : dimensions du template conservées.
    html=re.sub(r'src="/static/[^"?]+\.png"','src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"',html)
    return html

METRICS = r'''() => {
 const visible = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
 const rect = e => e.getBoundingClientRect();
 const outside = (e,p) => {const a=rect(e), b=rect(p); return a.left<b.left-1 || a.right>b.right+1;};
 const textLines = e=>{const r=document.createRange();r.selectNodeContents(e);return new Set([...r.getClientRects()].filter(x=>x.width>0).map(x=>Math.round(x.top))).size;};
 const mobile=[...document.querySelectorAll('.ws-invoice-list')].filter(visible);
 const bad=[];
 for(const l of mobile) {
   if(l.scrollWidth>l.clientWidth+1)bad.push('list-overflow');
   for(const item of l.querySelectorAll('.ws-invoice-item')) {
     if(item.scrollWidth>item.clientWidth+1)bad.push('item-overflow');
     for(const e of item.querySelectorAll('.badge,.ws-invoice-partner,.ws-invoice-reference,dd')) {
       if(outside(e,item)||e.scrollWidth>e.clientWidth+1)bad.push('clipped:'+e.textContent);
       if(e.matches('dd') && textLines(e)>1)bad.push('split-amount-or-date:'+e.textContent);
       if(e.matches('.badge') && (getComputedStyle(e).overflowWrap!=='normal'||getComputedStyle(e).wordBreak!=='normal'))bad.push('status-word-break:'+e.textContent);
       if(e.matches('.badge') && textLines(e)>2)bad.push('status-lines:'+e.textContent);
       if(e.matches('a')&&rect(e).height<44)bad.push('target:'+e.textContent);
     }
   }
 }
 const tables=[...document.querySelectorAll('.ws-dashboard-activity table')].filter(visible);
 for(const t of tables)for(const e of t.querySelectorAll('.badge,.num,.date-cell')) {
   if(e.scrollWidth>e.clientWidth+1 || textLines(e)>1)bad.push('desktop-cell:'+e.textContent);
 }
 const cards=[...document.querySelectorAll('.ws-dashboard-followup > .card')];
 return {bad,overflow:document.documentElement.scrollWidth-innerWidth,lists:mobile.length,tables:tables.length,stacked:rect(cards[1]).top>=rect(cards[0]).bottom-1};
}'''

def assert_content(page, values, compact):
    lists=page.locator('.ws-invoice-list');tables=page.locator('.ws-invoice-table')
    for i,(records,empty) in enumerate(((values['derniers_documents'],'Aucune facture enregistrée pour ce dossier.'),(values['factures_impayees'],'Aucune facture en attente de règlement.'))):
        view=lists.nth(i) if compact else tables.nth(i)
        hidden=tables.nth(i) if compact else lists.nth(i)
        assert view.is_visible() and not hidden.is_visible()
        if not records:
            assert empty in view.inner_text();continue
        rows=view.locator('.ws-invoice-item' if compact else 'tbody tr')
        assert rows.count()==len(records)
        for j,f in enumerate(records):
            row=rows.nth(j);text=' '.join(row.inner_text().split())
            expected=[f.number or 'Brouillon #'+str(f.id),values['tiers_map'][f.partner_id]]
            if i==0:
                expected.extend([f.invoice_date.strftime('%d/%m/%Y'),amount(f.total_ht),amount(f.total_vat),amount(f.total_ttc),LABELS[f.status],('Vente' if f.invoice_type=='vente' else 'Achat')+(' (avoir)' if f.is_credit_note else '')])
            else:expected.extend([f.due_date.strftime('%d/%m/%Y'),amount(f.remaining_amount)])
            assert all(x in text for x in expected),(expected,text)
            assert row.locator(f'a[href="/factures/{f.id}"]').count()==1
            assert row.locator(f'a[href="/factures/{f.id}"]').is_visible()

def run(root, evidence=None):
    from playwright.sync_api import sync_playwright
    chrome=os.environ.get('LAC_FQ01_CHROMIUM') or shutil.which('chromium') or shutil.which('chrome')
    if not chrome: raise RuntimeError('HOLD : Chromium non disponible (LAC_FQ01_CHROMIUM)')
    full,empty=fixture(),fixture(True)
    html,blank=render(root,full),render(root,empty)
    errors=[]
    with sync_playwright() as p:
        b=p.chromium.launch(executable_path=chrome,headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        context=b.new_context(viewport={'width':1440,'height':900},offline=True)
        page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
        try:
            for w in WIDTHS:
                page.set_viewport_size({'width':w,'height':900});page.goto('about:blank');page.set_content(html,wait_until='load')
                result=page.evaluate(METRICS);compact=w<=1280
                assert result['overflow']<=1 and not result['bad'],(w,result)
                assert (result['lists'],result['tables'])==((2,0) if compact else (0,2)),(w,result)
                assert result['stacked']==compact,(w,result)
                assert_content(page,full,compact)
                if evidence and w in (320,390,768,1440):
                    # Capture de la zone corrigée, à la largeur réelle du test.
                    evidence.mkdir(parents=True,exist_ok=True)
                    page.locator('.ws-dashboard-activity').screenshot(path=str(evidence/f'activite-{w}.png'))
                print(f'VIEWPORT_{w}=PASS; '+('LISTS' if compact else 'TABLES'),flush=True)
            for w in (320,768,1280,1440):
                page.set_viewport_size({'width':w,'height':900});page.goto('about:blank');page.set_content(blank,wait_until='load')
                assert_content(page,empty,w<=1280)
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
                print(f'EMPTY_{w}=PASS',flush=True)
            page.set_viewport_size({'width':390,'height':800});page.goto('about:blank');page.set_content(html,wait_until='load')
            page.locator('#personal-menu > summary').click()
            identity=page.locator('.ws-personal-identity');assert identity.is_visible() and identity.inner_text()==NAME
            assert identity.evaluate('e=>e.scrollWidth<=e.clientWidth+1')
            page.keyboard.press('Escape');assert page.locator('#personal-menu > summary').evaluate('e=>e===document.activeElement')
            link=page.locator('.ws-invoice-list').first.locator('a').first;link.focus();assert link.evaluate('e=>e===document.activeElement')
            assert page.locator('.ws-invoice-table').first.locator('a').first.evaluate('e=>e.getClientRects().length===0')
            print('MOBILE_IDENTITY_AND_KEYBOARD=PASS',flush=True)
            page.emulate_media(media='print')
            assert_content(page,full,False)
            print('PRINT_PRESENTATION_NO_DUPLICATION=PASS (not physical A4)',flush=True)
            assert not errors,errors
        finally:context.close();b.close()
    print('RESPONSIVE_RESIDUAL=PASS_RENDERED_FIXTURES; VIEWPORTS=16; EMPTY=4; EXTRA=2; DB_TOUCHED=NO',flush=True)

def test_responsive_residual():
    import pytest
    pytest.importorskip('playwright.sync_api')
    if not (os.environ.get('LAC_FQ01_CHROMIUM') or shutil.which('chromium') or shutil.which('chrome')):
        pytest.skip('Chromium absent : HOLD navigateur')
    run(Path(__file__).resolve().parents[1])

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[1]);ap.add_argument('--evidence',type=Path);args=ap.parse_args();run(args.root,args.evidence)
