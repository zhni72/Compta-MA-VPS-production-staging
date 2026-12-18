"""Tests autonomes, sans DB, dépendance externe ou données réelles."""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from app.services.fiscal_evidence import Evidence, EvidenceError, segments, remaining_right, payment_control

D = date.fromisoformat

def record(kind, payload, start="2026-01-01", end="2026-12-31", subject=1, ref="SYNTHETIQUE-1", company=1):
    return Evidence(company, kind, subject, D(start), D(end), ref, "a"*64, 1, "EXEMPLE TEST NON REGLEMENTAIRE", payload)

class FiscalEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.regime = record("tva_regime", {"exigibilite":"encaissement","periodicite":"mensuel"})
        self.right = record("tva_droit", {"ligne_facture_id":11,"paiement_id":12,"date_effective":"2026-01-01","montant_tva":"20.00","nature":"charges"})
    def test_regime_complet(self):
        self.assertEqual(segments(1,"tva_regime",1,D("2026-02-01"),D("2026-02-28"),[self.regime])[0][2]["exigibilite"],"encaissement")
    def test_regime_changement_et_trou(self):
        a=replace(self.regime,valid_to=D("2026-06-30"))
        b=replace(self.regime,valid_from=D("2026-07-01"),payload={"exigibilite":"debit","periodicite":"mensuel"})
        self.assertEqual(len(segments(1,"tva_regime",1,D("2026-01-01"),D("2026-12-31"),[b,a])),2)
        self.assertIsNone(segments(1,"tva_regime",1,D("2026-01-01"),D("2026-12-31"),[a,replace(b,valid_from=D("2026-07-02"))]))
    def test_regime_overlap(self):
        self.assertIsNone(segments(1,"tva_regime",1,D("2026-01-01"),D("2026-12-31"),[self.regime,self.regime]))
    def test_scope(self):
        self.assertIsNone(segments(2,"tva_regime",2,D("2026-01-01"),D("2026-12-31"),[self.regime]))
    def test_prorata_explicite(self):
        for amount in ("101", None, 100.0, "NaN"):
            with self.subTest(amount=amount), self.assertRaises(EvidenceError):
                record("tva_prorata",{"pourcentage":amount}).validate()
        record("tva_prorata",{"pourcentage":"0"}).validate()
    def test_manque_piece(self):
        with self.assertRaises(EvidenceError): replace(self.regime,sha256="").validate()
    def test_right_exclusion(self):
        with self.assertRaises(EvidenceError): replace(self.right,payload={**self.right.payload,"nature":"exclusion"}).validate()
    def test_right_consumption(self):
        a=record("tva_exercice_droit",{"droit_id":1,"declaration_id":2,"montant_tva":"8.50"})
        b=record("tva_exercice_droit",{"droit_id":1,"declaration_id":3,"montant_tva":"11.50"})
        self.assertEqual(remaining_right(1,1,self.right,[a,b]),Decimal("0"))
        with self.assertRaises(EvidenceError): remaining_right(1,1,self.right,[a,a])
        with self.assertRaises(EvidenceError): remaining_right(1,1,self.right,[a,replace(b,payload={**b.payload,"montant_tva":"12.00"})])
    def test_right_scope(self):
        with self.assertRaises(EvidenceError): remaining_right(2,1,self.right,[])
    def test_dts_category_no_default(self):
        with self.assertRaises(EvidenceError): record("dts_categorie",{"categorie":None}).validate()
    def test_dts_identite_no_split(self):
        with self.assertRaises(EvidenceError): record("dts_identite",{"nom":"FICTIF","prenom":"","type_identite":"CNI","numero_identite":"TEST"}).validate()
    def test_dts_cross_year(self):
        a=record("dts_versement",{"bulletin_id":1,"date_effective":"2025-12-31","montant_net_verse":"30"},start="2025-12-31",end="2025-12-31",ref="SYNTH-A")
        b=record("dts_versement",{"bulletin_id":1,"date_effective":"2026-01-01","montant_net_verse":"70"},ref="SYNTH-B")
        self.assertEqual(payment_control(1,1,"100",[a,b],2026)["versements_documentes_annee"],Decimal("70"))
        self.assertIsNone(payment_control(1,1,"100",[],2026)["versements_documentes_annee"])
        with self.assertRaises(EvidenceError): payment_control(1,1,"100",[b,b],2026)
        with self.assertRaises(EvidenceError): payment_control(1,1,"50",[b],2026)
    def test_date_effective_missing(self):
        with self.assertRaises(EvidenceError): record("dts_versement",{"bulletin_id":1,"date_effective":None,"montant_net_verse":"70"}).validate()
    def test_unknown_fields(self):
        with self.assertRaises(EvidenceError): replace(self.regime,payload={**self.regime.payload,"depot_autorise":True}).validate()

if __name__ == "__main__":
    unittest.main()
