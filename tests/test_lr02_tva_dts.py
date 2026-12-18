"""LR02 differential qualification. No real dossiers, mail or external filings.
The small synthetic ORM fixture tests arithmetic only; the separate Windows
scenarios use the repository's genuine CGNC fixture and accounting services.
"""
from datetime import date
from decimal import Decimal as D
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select, func
from app.db import seed
from app.models import Company, Account, Entry, EntryLine, Invoice, InvoiceLine, Payment, ThirdParty, Payslip, Employee, FiscalYear, Journal, TaxDeclaration
from app.models.payroll import PayrollRun
from app.services import edi_dts, edi_tva, vat, activity_events
from app.services.vat_reconciliation import rapprochement_preparatoire
from test_lr_final_consistency import isolated


@pytest.fixture
def fictif(db):
    assert db.get_bind().url.database in (None, '', ':memory:')
    for number in ('34552','4455','61455','4411','3421','7111','5141','6171'):
        # Test-only account identifiers, not a replacement CGNC seed.
        db.add(Account(number=number, label='Compte fictif '+number, account_class=int(number[0]), is_standard=True))
    db.flush()
    c = seed.create_company(db,'Société fictive LR02',2026,fiscal_id='1234567',ice='001234567000012',vat_regime='mensuel')
    seed.get_or_create_fiscal_year(db,c,2025)
    db.commit()
    return c


def exercice(db,c,year):
    return db.scalar(select(FiscalYear.id).where(FiscalYear.company_id==c.id,FiscalYear.year==year))


def tiers(db,c,kind):
    obj=ThirdParty(company_id=c.id,code=kind,kind=kind,name='Tiers fictif',ice='001234567000012',fiscal_id='1234567',account_number='4411' if kind=='fournisseur' else '3421')
    db.add(obj);db.flush();return obj


def facture(db,c,t,jour,lines,ref,credit=False):
    achat=t.kind=='fournisseur'
    ht=sum((D(x[0]) for x in lines),D(0)); tv=sum((D(x[1]) for x in lines),D(0))
    f=Invoice(company_id=c.id,fiscal_year_id=exercice(db,c,jour.year),number=ref,reference=ref,invoice_type='achat' if achat else 'vente',partner_id=t.id,invoice_date=jour,total_ht=ht,total_vat=tv,total_ttc=ht+tv,status='validated',is_credit_note=credit)
    db.add(f);db.flush()
    for base,tax,rate in lines:
        f.lines.append(InvoiceLine(designation='Ligne fictive',account_number='61455' if achat else '7111',line_ht=D(base),line_vat=D(tax),line_ttc=D(base)+D(tax),vat_rate=D(rate)))
    j=db.scalar(select(Journal.id).where(Journal.company_id==c.id,Journal.code==('AC' if achat else 'VE')))
    e=Entry(company_id=c.id,fiscal_year_id=f.fiscal_year_id,journal_id=j,entry_date=jour,label='Ecriture fictive',status='validated',source='invoice',source_id=f.id)
    db.add(e);db.flush();f.entry_id=e.id
    if achat:
        e.lines.extend([EntryLine(account_number='61455',debit=ht),EntryLine(account_number='34552',debit=tv),EntryLine(account_number='4411',credit=ht+tv)])
    else:
        e.lines.extend([EntryLine(account_number='3421',debit=ht+tv),EntryLine(account_number='7111',credit=ht),EntryLine(account_number='4455',credit=tv)])
    if credit:
        for l in e.lines:
            l.debit,l.credit=l.credit or D(0),l.debit or D(0)
    db.flush();return f


def paiement(db,c,f,jour,montant,method='virement'):
    p=Payment(company_id=c.id,fiscal_year_id=exercice(db,c,jour.year),invoice_id=f.id,partner_id=f.partner_id,payment_date=jour,amount=D(montant),method=method,treasury_account='5141')
    db.add(p);f.paid_amount+=p.amount;db.flush();return p


def state(db):
    classes=(Company,Invoice,InvoiceLine,Payment,Entry,EntryLine,Payslip,PayrollRun,TaxDeclaration)
    return {m.__tablename__:[tuple(getattr(obj,k.name) for k in m.__table__.columns) for obj in db.scalars(select(m).order_by(m.id))] for m in classes}


def test_interexercices_et_grand_livre_intact(db,fictif):
    c=fictif;t=tiers(db,c,'fournisseur')
    a=facture(db,c,t,date(2025,12,10),[('100','20','20')],'F-A')
    b=facture(db,c,t,date(2026,1,10),[('200','40','20')],'F-B')
    paiement(db,c,a,date(2026,1,15),'60');paiement(db,c,a,date(2026,2,15),'60');paiement(db,c,b,date(2026,3,15),'240')
    db.commit();before=state(db)
    for start,end,gl,expected in [(date(2025,12,1),date(2025,12,31),20,0),(date(2026,1,1),date(2026,1,31),40,10),(date(2026,2,1),date(2026,2,28),0,10),(date(2026,3,1),date(2026,3,31),0,40)]:
        r=rapprochement_preparatoire(db,c,start,end)
        assert r['tva_gl_3455']==D(gl)
        assert r['achats_fraction_payee']==r['rd_paiement_hypothese_100pct']==D(expected)
        assert r['ecart_achats_gl_fraction_payee']==D(gl-expected)
        assert r['statut_reglementaire']=='HOLD' and r['montant_a_declarer'] is None and not r['depot_autorise']
    assert state(db)==before


def test_ventes_encaissement_distinct_facturation(db,fictif):
    c=fictif;t=tiers(db,c,'client');f=facture(db,c,t,date(2025,12,10),[('100','20','20')],'V-A')
    paiement(db,c,f,date(2026,1,15),'30');paiement(db,c,f,date(2026,2,15),'90');db.commit()
    r=rapprochement_preparatoire(db,c,date(2026,1,1),date(2026,1,31))
    assert r['ventes_facturation']==r['tva_gl_4455']==0
    assert r['ventes_fraction_encaissee']==D(5)
    assert r['regime_exigibilite_qualifie'] is None


def test_multitaux_et_reglements_distincts(db,fictif):
    c=fictif;t=tiers(db,c,'fournisseur');f=facture(db,c,t,date(2026,1,1),[('100','20','20'),('100','10','10')],'F-M')
    paiement(db,c,f,date(2026,1,10),'115','virement');paiement(db,c,f,date(2026,1,12),'115','cheque');db.commit()
    r=rapprochement_preparatoire(db,c,date(2026,1,1),date(2026,1,31))
    assert r['achats_fraction_payee']==30 and len(r['evenements'])==2
    assert {e['mode'] for e in r['evenements']}=={'virement','cheque'}
    for e in r['evenements']:
        assert [(x['taux'],x['tva']) for x in e['ventilation']]==[(D(10),D(5)),(D(20),D(10))]
    assert any(a['code']=='mode_et_date_effective_a_qualifier' for a in r['anomalies'])


def test_arrondis_cumules_et_avoir_non_qualifie(db,fictif):
    c=fictif;t=tiers(db,c,'fournisseur');f=facture(db,c,t,date(2026,1,1),[('100','20','20')],'F-R')
    for day,amount in [(1,'39.99'),(2,'39.99'),(3,'40.02')]:paiement(db,c,f,date(2026,2,day),amount)
    facture(db,c,t,date(2026,2,4),[('10','2','20')],'AV',credit=True);db.commit()
    r=rapprochement_preparatoire(db,c,date(2026,2,1),date(2026,2,28))
    assert r['achats_fraction_payee']==20 and r['rd_paiement_hypothese_100pct']==18
    assert r['ecart_achats_rd_fraction_payee']==-2
    assert any(a['code']=='avoir_a_qualifier' for a in r['anomalies'])
    assert sum(x['tva'] for e in r['evenements'] for x in e['ventilation'])==20


def test_isolation_dossiers(db,fictif):
    c=fictif;other=seed.create_company(db,'Autre fictif',2026);t=tiers(db,other,'fournisseur');f=facture(db,other,t,date(2026,1,1),[('100','20','20')],'F-AUTRE');paiement(db,other,f,date(2026,1,2),'120');db.commit()
    r=rapprochement_preparatoire(db,c,date(2026,1,1),date(2026,1,31))
    assert r['achats_fraction_payee']==r['rd_paiement_hypothese_100pct']==0 and not r['evenements']


def bulletin(db,c,employee,month,statut,*,mutuelle='0',net_imposable='7368.90'):
    day=date(2026,month,28);run=PayrollRun(company_id=c.id,fiscal_year_id=exercice(db,c,2026),periode=f'2026-{month:02d}',date_paie=day,statut=statut,date_paiement=day if statut=='paye' else None)
    db.add(run);db.flush()
    slip=Payslip(company_id=c.id,run_id=run.id,employee_id=employee.id,periode=run.periode,date_paie=day,brut=D('10500'),brut_imposable=D('10500'),frais_professionnels=D('2625'),net_imposable=D(net_imposable),cnss_salariale=D('268.80'),amo_salariale=D('237.30'),mutuelle=D(mutuelle),cotisations_salariales=D('506.10')+D(mutuelle),ir=D('560.67'),net=D('9433.23')-D(mutuelle),cout_employeur=D('12310.35'))
    db.add(slip);db.flush();return slip


def salarie(db,c,mat='S01',contract='cdi',exonere=False):
    emp=Employee(company_id=c.id,matricule=mat,nom='TEST Fictif',cnss='987654321',cin='BK123456',date_entree=date(2025,1,1),type_contrat=contract,exoneration_art_57_20=exonere)
    db.add(emp);db.flush();return emp


def test_dts_cumuls_et_xml_non_deposable(db,fictif):
    c=fictif;e=salarie(db,c);bulletin(db,c,e,1,'paye');bulletin(db,c,e,2,'paye');bulletin(db,c,e,3,'brouillon');db.commit();before=state(db)
    m=edi_dts.construire_dts(db,c,2026);assert m['bulletins_exclus']==1
    x=ET.fromstring(edi_dts.build_dts_control_xml(m));assert x.tag=='ControleDTSNonDeposable'
    assert x.findtext('totalMtRevenuNetImposablePP')=='14737.80'
    assert x.findtext('.//mtRevenuNetImposable')=='14737.80'
    assert x.findtext('.//mtFraisProfess')=='5250.00'
    assert x.findtext('totalMtTotalDeductionPP')=='6262.20'
    assert x.findtext('.//mtTotalDeduction')=='6262.20'
    assert x.findtext('.//numCNSS')=='987654321' and x.find('.//numCE') is None
    assert x.findtext('.//numMatricule')=='S01'
    assert x.findtext('.//irPreleve')=='1121.34'
    assert m['totaux']['net_a_payer']==D('18866.46') and x.find('montantPermanent') is None
    assert m['statut_reglementaire']=='HOLD' and not m['depot_autorise']
    assert state(db)==before


def test_dts_mutuelle_non_deduite_et_ecart_bloque(db,fictif):
    c=fictif;e=salarie(db,c);bulletin(db,c,e,1,'valide',mutuelle='100');db.commit()
    m=edi_dts.construire_dts(db,c,2026);s=m['personnel_permanent'][0]
    assert s['cotisations_sociales']==D('606.10') and s['total_deductions_bulletins']==D('3131.10')
    assert s['deductions_rapprochees'] and s['mois_non_payes']==['2026-01']
    b=db.scalar(select(Payslip).where(Payslip.company_id==c.id));b.net_imposable=D('7000');db.commit()
    m=edi_dts.construire_dts(db,c,2026);assert m['totaux_edi']['totalMtTotalDeductionPP'] is None
    assert ET.fromstring(edi_dts.build_dts_control_xml(m)).find('.//mtTotalDeduction') is None


def test_dts_categories_et_donnees_non_inventees(db,fictif):
    c=fictif;e=salarie(db,c,'PO','interim');bulletin(db,c,e,1,'paye');e2=salarie(db,c,'STG','stage');bulletin(db,c,e2,2,'paye');e3=salarie(db,c,'EXO','cdi',True);bulletin(db,c,e3,3,'paye');db.commit()
    m=edi_dts.construire_dts(db,c,2026);x=ET.fromstring(edi_dts.build_dts_control_xml(m))
    po=x.find("ControleSalarie[@categorieProvisoire='PO']");st=x.find("ControleSalarie[@categorieProvisoire='STG']");pp=x.find("ControleSalarie[@categorieProvisoire='PP']")
    assert po.find('irPreleve') is not None and po.find('mtBrutSommes') is None
    assert st.find('mtRevenuNetImposable') is not None and st.find('irPreleve') is None
    assert pp.find('motif') is not None
    assert all(not s['categorie_qualifiee'] for k in ('personnel_permanent','personnel_occasionnel','stagiaires') for s in m[k])
    assert m['totaux_edi']['totalSommePayeRTS'] is None


def test_sorties_definitives_bloquees_avant_mutation(db,fictif):
    c=fictif;before=state(db)
    for action in (lambda:edi_dts.build_dts_xml({},forcer=True),lambda:edi_dts.enregistrer_declaration(db,c,{}),lambda:edi_dts.soumettre_declaration(db,None)):
        with pytest.raises(edi_dts.DtsError,match='LR02-DTS'):action()
    for action in (lambda:activity_events.enregistrer_declaration_tva(db,c,None),lambda:activity_events.construire_rd_sortie(db,c,None),lambda:activity_events.soumettre_declaration(db,None)):
        with pytest.raises(activity_events.ActiviteError,match='LR02-TVA'):action()
    assert state(db)==before


def test_routes_http_exports_et_consultation(db,isolated):
    c,admin,company,person,login,*_=isolated
    # Separate authentication test: no business fixture or chart fabricated.
    assert c.get('/tva?year=2026&month=1').status_code==200
    r=c.get('/tva/edi/xml?year=2026&month=1',follow_redirects=False)
    assert r.status_code==303 and r.headers['location'].startswith('/tva/edi') and 'attachment' not in r.headers.get('content-disposition','')
    from app.core.security import decode_token
    from app.web.deps import SESSION_COOKIE
    token=c.cookies.get(SESSION_COOKIE);headers={'Authorization':'Bearer '+token}
    r=c.get('/api/vat/return?year=2026&month=1',headers=headers)
    assert r.status_code==200 and r.json()['rapprochement']['montant_a_declarer'] is None
    r=c.get('/api/vat/edi/rd?year=2026&month=1&blocage_anomalies=false',headers=headers)
    assert r.status_code==400 and 'LR02-TVA' in r.text


def test_routes_http_dts_et_registre(db,isolated):
    c,admin,company,person,login,h,*_=isolated
    e=salarie(db,company);bulletin(db,company,e,1,'paye');db.commit()
    from app.web.deps import SESSION_COOKIE
    token=c.cookies.get(SESSION_COOKIE);headers={'Authorization':'Bearer '+token,**h}
    before=state(db)
    r=c.get('/api/payroll/dts/2026',headers=headers)
    assert r.status_code==200 and r.json()['statut_reglementaire']=='HOLD'
    r=c.get('/api/payroll/dts/2026/efi',headers=headers)
    assert r.status_code==200 and r.json()[0]['depot_autorise'] is False
    r=c.get('/api/payroll/dts/2026/xml',headers=headers)
    assert r.status_code==400 and 'LR02-DTS' in r.text
    r=c.post('/api/payroll/dts/2026/declaration',headers=headers)
    assert r.status_code==400 and 'LR02-DTS' in r.text
    r=c.get('/paie/dts.xml?year=2026',follow_redirects=False)
    assert r.status_code==303 and r.headers['location'].startswith('/paie')
    assert state(db)==before
