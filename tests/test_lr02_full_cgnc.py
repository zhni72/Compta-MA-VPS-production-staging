"""Only in the temporary candidate; real CGNC and service workflows."""
from datetime import date
from decimal import Decimal as D
import xml.etree.ElementTree as ET
from sqlalchemy import select
import pytest
from app.core.config import settings
from app.db.seed import get_or_create_fiscal_year
from app.models import Payslip, Entry, EntryLine, TaxDeclaration
from app.services import vat, edi_dts
from app.services.vat_reconciliation import rapprochement_preparatoire
from test_edi_tva import fournisseur, achat, register_payment
from test_payroll import _salarie, _paie_validee


def scope(db):
    assert settings.environment == 'test' and settings.mail_simulation
    assert settings.database_url == 'sqlite://' and db.get_bind().dialect.name == 'sqlite'
    assert db.get_bind().url.database in (None, '', ':memory:')


def snapshot(db):
    return {m.__tablename__: [tuple(getattr(o,c.name) for c in m.__table__.columns) for o in db.scalars(select(m).order_by(m.id))] for m in (Entry,EntryLine,Payslip,TaxDeclaration)}


def test_lr02_full_cgnc_vat(db, ctx):
    scope(db)
    company=ctx['company']; company.vat_regime='mensuel'
    get_or_create_fiscal_year(db, company, 2025);db.flush()
    supplier=fournisseur(db,ctx,name='FOURNISSEUR FICTIF LR02')
    a=achat(db,ctx,supplier,ht='100',jour=date(2025,12,10),reference='LR02-FICTIF-2025')
    b=achat(db,ctx,supplier,ht='200',jour=date(2026,1,10),reference='LR02-FICTIF-2026')
    register_payment(db,a,amount='60',payment_date=date(2026,1,15),method='virement')
    register_payment(db,a,amount='60',payment_date=date(2026,2,15),method='virement')
    register_payment(db,b,amount='240',payment_date=date(2026,3,15),method='virement');db.commit()
    before=snapshot(db)
    for start,end,gl,pay in [(date(2025,12,1),date(2025,12,31),20,0),(date(2026,1,1),date(2026,1,31),40,10),(date(2026,2,1),date(2026,2,28),0,10),(date(2026,3,1),date(2026,3,31),0,40)]:
        r=rapprochement_preparatoire(db,company,start,end)
        assert r['tva_gl_3455']==D(gl)
        assert r['achats_fraction_payee']==r['rd_paiement_hypothese_100pct']==D(pay)
        assert r['montant_a_declarer'] is None and r['statut_reglementaire']=='HOLD' and not r['depot_autorise']
    assert snapshot(db)==before
    print('TVA_CGNC_RAPPROCHEMENT=PASS',flush=True)


def test_lr02_full_cgnc_dts(db, ctx):
    scope(db)
    company=ctx['company'];e=_salarie(db,ctx,nom='RECETTE Fictif')
    _paie_validee(db,ctx,periode='2026-01');_paie_validee(db,ctx,periode='2026-02')
    slips=db.scalars(select(Payslip).where(Payslip.company_id==company.id,Payslip.employee_id==e.id)).all()
    assert len(slips)==2
    before=snapshot(db)
    sums={k:sum((getattr(p,k) for p in slips),D(0)) for k in ('brut_imposable','net_imposable','net','ir','frais_professionnels')}
    assert sums['net_imposable']==D('14737.80') and sums['net']==D('18866.46')
    m=edi_dts.construire_dts(db,company,2026);x=ET.fromstring(edi_dts.build_dts_control_xml(m))
    assert x.tag=='ControleDTSNonDeposable'
    for tag,expected in [('totalMtRevenuNetImposablePP',sums['net_imposable']),('.//mtRevenuNetImposable',sums['net_imposable']),('.//mtFraisProfess',sums['frais_professionnels']),('totalMtTotalDeductionPP',sums['brut_imposable']-sums['net_imposable']),('.//mtTotalDeduction',sums['brut_imposable']-sums['net_imposable']),('.//irPreleve',sums['ir'])]:
        assert D(x.findtext(tag))==expected
    assert x.findtext('.//numCNSS')==e.cnss and x.find('.//numCE') is None
    assert x.findtext('.//numMatricule')==e.matricule and x.find('montantPermanent') is None
    assert m['statut_reglementaire']=='HOLD' and not m['depot_autorise']
    with pytest.raises(edi_dts.DtsError,match='LR02-DTS'):edi_dts.build_dts_xml(m,forcer=True)
    assert snapshot(db)==before
    print('DTS_CGNC_RAPPROCHEMENT=PASS',flush=True)
