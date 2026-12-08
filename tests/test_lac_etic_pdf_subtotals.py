"""Regression PDF ETIC : restitution des sous-totaux sans recalcul."""
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
import re
import unicodedata
from pypdf import PdfReader
from app.services import pdf_documents as p
from app.services.pdf import texte_pdf


def test_pdf_etic_restitue_sous_totaux(monkeypatch):
    # Montants distincts et non nuls : detecte toute permutation ou omission.
    rows = [
        ("Amortissements cumules (28x) — stock au bilan", Decimal("-27001.25")),
        ("Provisions pour depreciation des immobilisations (29x)", Decimal("-2222.50")),
        ("Dotations aux amortissements (6191/6192/6193) — flux du CPC", Decimal("15003.75")),
        ("Autres dotations 619x — hors amortissements", Decimal("4444.80")),
    ]
    note = dict(numero=4, titre="Amortissements, provisions et dotations", colonnes=("Compte", "Libelle", "Montant"), lignes=[("2834", "Amortissement", Decimal("-100"))], sous_totaux=rows, total=rows[0][1], total_libelle="Total amortissements cumules (stock bilan)", commentaire=None)
    model = {"notes": [note], "indisponibles": [("Information", "A renseigner")]}
    company = SimpleNamespace(id=1, name="SOCIETE TEST PDF", ice=None, fiscal_id=None, rc=None, patente=None)
    monkeypatch.setattr(p, "notes_etic", lambda *a: model)
    monkeypatch.setattr(p, "mention_provisoire", lambda *a: "PROVISOIRE")
    monkeypatch.setattr(p, "_entete", lambda *a: ["SOCIETE TEST PDF"])
    original = p.rendre_pdf
    captured = []
    def render(doc):
        captured.append(doc)
        return original(doc)
    monkeypatch.setattr(p, "rendre_pdf", render)
    data = p.pdf_etic(None, company, 2026)
    assert data.startswith(b"%PDF")
    table = captured[0].tableaux[1]
    assert len(table.colonnes) == 2
    assert captured[0].tableaux[0].total is None
    for label, amount in rows:
        assert [label, p.format_montant(amount)] in table.lignes
    assert table.total == [note["total_libelle"], "-27 001,25"]
    def normalize(s):
        s = unicodedata.normalize("NFKD", texte_pdf(s)).encode("ascii", "ignore").decode().lower()
        return re.sub(r"\s+", "", s)
    text = normalize(" ".join(page.extract_text() or "" for page in PdfReader(BytesIO(data), strict=True).pages))
    for label, amount in rows:
        assert normalize(label + " " + p.format_montant(amount)) in text
    assert normalize(note["total_libelle"] + " " + p.format_montant(rows[0][1])) in text
