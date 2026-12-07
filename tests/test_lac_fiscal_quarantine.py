"""Qualification ciblee de la suspension fiscale. Aucune base reelle."""
from decimal import Decimal
from types import SimpleNamespace
import pytest
from app.services import fiscal_deficits as deficits, fiscal_liasse as fiscal, fiscal_regime as regime, liasse_edi as edi

@pytest.mark.parametrize("action,args,kwargs,error", [
    (deficits.enregistrer_deficit, (None,None,2020,100), {}, deficits.DeficitError),
    (deficits.imputer_deficits, (None,None,2026,100), {}, deficits.DeficitError),
    (deficits.imputer_deficits, (None,None,2026,100), {"simulation":True}, deficits.DeficitError),
    (deficits.verrouiller_deficit, (None,None,1), {}, deficits.DeficitError),
    (regime.qualifier_regime_is, (None,None,2026), {}, regime.RegimeIsError),
    (edi.produire_liasse_xml, (None,None,2026), {"forcer":True}, edi.LiasseError),
    (edi.produire_liasse_xml, (None,None,2026), {}, edi.LiasseError),
    (edi.build_liasse_xml, ({},), {"forcer":True}, edi.LiasseError),
    (edi.efi_liasse_csv, ({},), {}, edi.LiasseError),
    (edi.enregistrer_liasse, (None,None,{}), {}, edi.LiasseError),
    (edi.soumettre_declaration, (None,None), {}, edi.LiasseError),
])
def test_mutation_ou_export_refuse_avant_acces_db(action,args,kwargs,error):
    with pytest.raises(error,match="LAC-FISCAL-QUARANTINE"):
        action(*args,**kwargs)

@pytest.mark.parametrize("annee,attendu,perte", [(2023,7000,0),(2025,2000,2000)])
def test_solde_net_sans_double_soustraction(monkeypatch,annee,attendu,perte):
    origine=SimpleNamespace(id=1, montant_origine=Decimal(15000),fraction_amortissements=Decimal(5000),annee_origine=2020,verrouille=False,justificatif="Test",verrouille_le=None)
    usages=[{"id":1,"annee_imputation":2023,"montant":Decimal(8000)}, {"id":2,"annee_imputation":2025,"montant":Decimal(3000)}]
    monkeypatch.setattr(deficits,"_charger_origines",lambda *_:[(origine,Decimal(11000),usages)])
    r=deficits.etat_registre(None,1,annee)
    assert r["disponible_total"]==r["disponible_restant"]==Decimal(attendu)
    assert r["origines"][0]["perte_ordinaire"]==Decimal(perte)

def test_imputation_anterieure_ne_consomme_pas():
    r=deficits.etat_origine(15000,5000,500,annee_origine=2020,annee=2023,imputations=[{"annee_imputation":2019,"montant":500}])
    assert r["consomme"]==0 and r["disponible"]==15000 and r["anomalies"]

def test_calcul_indicatif_sans_deduction_automatique(monkeypatch,db,ctx):
    monkeypatch.setattr(fiscal,"resultat_avant_impot",lambda *_:{"resultat_comptable":Decimal(50000),"impots_resultats_comptabilises":Decimal(0),"resultat_avant_impot":Decimal(50000)})
    monkeypatch.setattr(fiscal,"etat_registre",lambda *a,**k:{"disponible_restant":Decimal(10000),"total_consomme_exercice":Decimal(20000),"messages":[],"anomalies":[]})
    calc=fiscal.calculer_is(db,ctx["company"],ctx["year"],detection_automatique=False)
    assert calc["resultat_fiscal"]==Decimal(30000)
    assert calc["report_deficitaire_utilise"]==Decimal(20000)
    assert calc["report_deficitaire_complement_simulable"]==Decimal(10000)
    assert calc["report_deficitaire_restant"]==Decimal(10000)
    assert calc["fiscal_quarantine"] is True and calc["report_deficitaire_qualifie"] is False
    assert any(c["code"]=="fiscal.quarantaine" and c["niveau"]=="bloquant" for c in fiscal.controles_fiscaux(db,ctx["company"],ctx["year"],calcul=calc))


def test_http_fiscal_lecture_et_mutations(client,ctx,auth_headers):
    year=ctx["year"]
    for url in (f"/api/fiscal/deficits/{year}", f"/api/fiscal/regime/{year}"):
        r=client.get(url,headers=auth_headers)
        assert r.status_code==200,r.text
    operations=[("/api/fiscal/deficits",{"annee_origine":year,"montant_origine":"100","justificatif":"Test quarantaine"}),
        ("/api/fiscal/deficits/imputer",{"annee":year,"montant":"100","reference":"TEST"}),
        (f"/api/fiscal/regime/{year}/qualifier",{"regime":"standard"})]
    for url,payload in operations:
        r=client.post(url,json=payload,headers=auth_headers)
        assert 400<=r.status_code<500 and "LAC-FISCAL-QUARANTINE" in r.text,r.text
    for suffix in ("xml","efi.csv"):
        r=client.get(f"/api/liasse/{year}/{suffix}",headers=auth_headers)
        assert 400<=r.status_code<500 and "LAC-FISCAL-QUARANTINE" in r.text,r.text


def test_web_consultation_sans_actions(client,ctx):
    client.post("/connexion",data={"email":"admin@test.ma","password":"MotDePasse123"},follow_redirects=False)
    r=client.get(f"/liasse?year={ctx['year']}")
    assert r.status_code==200,r.text
    assert "IS / liasse — consultation provisoire" in r.text
    assert 'action="/liasse/enregistrer"' not in r.text
    assert 'action="/liasse/depot"' not in r.text
    assert 'href="/etats/liasse-efi.csv' not in r.text
