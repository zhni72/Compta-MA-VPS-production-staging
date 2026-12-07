"""Recette pure des nouvelles conventions CGNC-01 (sans acces aux donnees)."""
from decimal import Decimal as D
from app.services import etats_synthese as s
from app.core.rates_ma import compute_is


def ligne(n, solde):
    return {"account_number": n, "account_class": int(n[0]), "solde": D(solde), "label": n}


def test_cgnc01_structure_dossier_demo():
    rows = [ligne(n,v) for n,v in [("2340","90000"),("2834","-27000"),("3111","25000"),("34552","32880"),("3421","90200"),("5141","230500"),("1111","-150000"),("1181","-75900"),("4411","-15080"),("4441","-14400"),("4453","-19960"),("4455","-86400")]]
    a,d,p = s._classer_bilan(rows)
    r=s._structure_bilan(a,d,p,D("79840"))
    assert r["total_actif_brut"] == D("468580")
    assert r["total_amortissements"] == D("27000")
    assert r["total_actif_net"] == r["total_general_passif"] == D("441580")
    assert r["total_capitaux_propres"] == D("305740")
    assert not r["non_ventiles_actif"] and not r["non_ventiles_passif"]


def test_cgnc01_tvp_reserves_provisions_et_sens_contraires():
    rows = [ligne(n,v) for n,v in [("3501","1000"),("3950","-100"),("2510","300"),("2951","-20"),("3141","300"),("3914","-30"),("4411","200"),("3421","-150"),("5141","-80"),("5161","-10"),("1119","50"),("1130","-20"),("1140","-40"),("1152","-30"),("1169","10"),("4501","-15"),("4701","-5")]]
    a,d,p=s._classer_bilan(rows)
    r=s._structure_bilan(a,d,p,D(0))
    aa={x["id"]:x for x in r["actif"]}; pp={x["id"]:x for x in r["passif"]}
    assert aa["tvp"]["net"]==D(900)
    assert aa["financieres"]["net"]==D(280)
    assert aa["stocks"]["net"]==D(270)
    assert aa["fournisseurs_deb"]["net"]==D(200)
    assert aa["caisses"]["net"]==D(-10)
    assert pp["circ_442"]["montant"]==D(150)
    assert pp["treso_514"]["montant"]==D(80)
    assert pp["cp_1119"]["montant"]==D(-50)
    assert pp["cp_113"]["montant"]==D(20)
    assert pp["cp_114"]["montant"]==D(40)
    assert pp["cp_115"]["montant"]==D(30)
    assert pp["cp_116"]["montant"]==D(-10)
    assert pp["circ_45"]["montant"]==D(15)
    assert pp["circ_47"]["montant"]==D(5)
    assert not r["non_ventiles_actif"] and not r["non_ventiles_passif"]


def test_cgnc01_resultat_reporte_et_perte():
    a,d,p=s._classer_bilan([ligne("1111","-200000"),ligne("1191","-52043.87"),ligne("5141","380822.60"),ligne("4411","-242085.93")])
    r=s._structure_bilan(a,d,p,D("-113307.20"),report_119=D("52043.87"))
    assert r["total_capitaux_propres"]==D("138736.67")
    assert r["total_general_passif"]==D("380822.60")
    assert not r["solde_119_a_justifier"]
    r=s._structure_bilan(a,d,p,D("-113307.20"))
    assert r["solde_119_a_justifier"]==D("52043.87")
    assert r["total_general_passif"]==D("380822.60")


def test_cgnc01_identifiants_stables_et_non_ventiles():
    a,d,p=s._classer_bilan([ligne("2999","-50"),ligne("1299","-80"),ligne("5141","100")])
    r=s._structure_bilan(a,d,p,D(0)); vide=s._structure_bilan([],[],[],D(0))
    for cote in ("actif","passif"):
        ids=[x["id"] for x in r[cote]]
        assert len(set(ids))==len(ids)
        assert ids==[x["id"] for x in vide[cote]]
    assert r["non_ventiles_actif"]==["2999"]
    assert r["non_ventiles_passif"]==["1299"]


def test_cgnc01_is_seuil_inclusif():
    assert compute_is(D("100000000"), annee=2026)==D("35000000")
    assert compute_is(D("99999999"), annee=2026)==D("19999999.80")
    assert compute_is(D("100000000"), annee=2026, category="cfc")==D("20000000")
