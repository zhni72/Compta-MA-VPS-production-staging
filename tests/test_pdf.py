"""Tests du service PDF (moteur ReportLab retenu au POC du jalon J0).

L'import de `reportlab` est ignore proprement si la dependance n'est pas
installee : les tests de rendu sont alors sautes, sans casser la suite.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.services.pdf import (
    TAILLE_MAX_GREFFE,
    Colonne,
    Document,
    PdfError,
    Tableau,
    controle_taille_pdf,
    moteur_disponible,
    rendre_pdf,
)

pytest.importorskip("reportlab", reason="moteur PDF ReportLab non installe")


def document_simple() -> Document:
    """Document de test : un tableau de trois lignes avec totaux."""
    return Document(
        titre="Balance generale — test",
        sous_titre="Compta MA",
        entete=["Societe Demo — IF 1234567"],
        tableaux=[
            Tableau(
                titre="Comptes de charges",
                colonnes=[
                    Colonne("Compte"),
                    Colonne("Libelle"),
                    Colonne("Debit", alignement="right"),
                ],
                lignes=[
                    ["61455", "Frais de telephone", "4 162,05"],
                    ["61473", "Frais bancaires", "696,00"],
                ],
                total=["TOTAL", "", "4 858,05"],
            )
        ],
        pied="Document de travail",
        filigrane="BROUILLON",
    )


def test_moteur_pdf_disponible():
    """Le moteur de rendu est ReportLab (decision D1 du CDC GLOBAL)."""
    assert moteur_disponible().startswith("reportlab")


def test_rendu_pdf_reel():
    """Le rendu produit un PDF valide, de taille conforme au depot au greffe."""
    pdf = rendre_pdf(document_simple())

    assert pdf.startswith(b"%PDF-")
    assert b"%%EOF" in pdf[-2048:]
    assert len(pdf) > 1000
    assert len(pdf) <= TAILLE_MAX_GREFFE  # limite du portail greffe (10 Mo)
    assert controle_taille_pdf(pdf) == len(pdf)


def test_controle_taille_refuse_un_pdf_trop_volumineux():
    """Un PDF depassant la limite demandee est refuse (controle bloquant)."""
    pdf = rendre_pdf(document_simple())
    with pytest.raises(PdfError):
        controle_taille_pdf(pdf, limite=len(pdf) - 1)
    with pytest.raises(PdfError):
        rendre_pdf(document_simple(), taille_max=len(pdf) - 1)


def test_document_vide_reste_rendu():
    """Un document sans tableau ne doit pas lever (bordereau vide)."""
    pdf = rendre_pdf(Document(titre="Bordereau", entete=["Sans tableau"]))
    assert pdf.startswith(b"%PDF-")


def test_montants_decimaux_rendus_en_texte():
    """Les montants Decimal sont convertis proprement (aucune exception)."""
    document = Document(
        titre="Controle des montants",
        tableaux=[
            Tableau(
                colonnes=[Colonne("Montant")],
                lignes=[[str(Decimal("198.61"))]],
            )
        ],
    )
    assert rendre_pdf(document).startswith(b"%PDF-")


# WORKSPACE-04 final acceptance: differential invoice/logo coverage.
def _ws04_invoice(db, org, name, kind="vente", credit=False):
    from datetime import date
    from app.db.seed import create_company
    from app.models import ThirdParty, Invoice, InvoiceLine, FiscalYear
    from sqlalchemy import select
    company = create_company(db, name, 2026, organization_id=org.id, ice="001234567000012")
    # Two private accounts for a synthetic PDF fixture, not a substitute CGNC.
    from app.services.accounts import ensure_account
    party_account = "34210001" if kind == "vente" else "44110001"
    line_account = "71110001" if kind == "vente" else "61110001"
    for number in (party_account, line_account):
        ensure_account(db, number, "Compte fictif PDF", company_id=company.id)
    party = ThirdParty(company_id=company.id, code="TI01", name="Tiers fictif", kind="client" if kind == "vente" else "fournisseur", account_number=party_account)
    db.add(party); db.flush()
    year = db.scalar(select(FiscalYear).where(FiscalYear.company_id == company.id))
    invoice = Invoice(company_id=company.id, fiscal_year_id=year.id, invoice_type=kind, is_credit_note=credit, partner_id=party.id, invoice_date=date(2026, 5, 4), total_ht=Decimal("1000"), total_vat=Decimal("200"), total_ttc=Decimal("1200"), paid_amount=Decimal("0"))
    invoice.lines.append(InvoiceLine(designation="Prestation fictive", quantity=Decimal("1"), unit_price=Decimal("1000"), vat_rate=Decimal("20"), account_number=line_account, line_ht=Decimal("1000"), line_vat=Decimal("200"), line_ttc=Decimal("1200")))
    db.add(invoice); db.flush()
    return company, invoice


def _ws04_png(color):
    from io import BytesIO
    from PIL import Image
    result = BytesIO()
    Image.new("RGB", (120, 40), color).save(result, "PNG")
    return result.getvalue()


def _ws04_read(pdf):
    from io import BytesIO
    from pypdf import PdfReader
    reader = PdfReader(BytesIO(pdf))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    colors = [image.image.convert("RGB").getpixel((0, 0)) for page in reader.pages for image in page.images]
    return text, colors


@pytest.mark.parametrize("credit,duplicata", [(False, False), (False, True), (True, False)])
def test_ws04_sale_logo_text_and_totals(db, credit, duplicata):
    from app.models.workspace import Organization, OrganizationLogo, CompanyLogo
    from app.services.pdf_documents import pdf_facture
    org = Organization(name="Cabinet fictif", kind="cabinet")
    db.add(org); db.flush()
    company, invoice = _ws04_invoice(db, org, "Emetteur fictif", credit=credit)
    other, _ = _ws04_invoice(db, org, "Autre dossier")
    db.add_all([OrganizationLogo(organization_id=org.id, png=_ws04_png("blue")), CompanyLogo(company_id=other.id, png=_ws04_png("yellow"))]); db.flush()
    without = pdf_facture(db, invoice, duplicata=duplicata)
    before, images = _ws04_read(without)
    assert not images
    db.add(CompanyLogo(company_id=company.id, png=_ws04_png("red"))); db.flush()
    branded = pdf_facture(db, invoice, duplicata=duplicata)
    after, images = _ws04_read(branded)
    assert images == [(255, 0, 0)]
    assert before == after and "1 200,00" in after and "BROUILLON" in after
    assert ("DUPLICATA" in after) == duplicata
    assert ("AVOIR" in after) == credit
    assert len(branded) <= TAILLE_MAX_GREFFE


def test_ws04_purchase_and_corrupt_logo_no_leak(db):
    from app.models.workspace import Organization, OrganizationLogo, CompanyLogo
    from app.services.pdf_documents import pdf_facture, DocumentIncoherentError
    org = Organization(name="Entreprise fictive", kind="enterprise")
    db.add(org); db.flush()
    company, invoice = _ws04_invoice(db, org, "Acheteur fictif", kind="achat")
    db.add_all([OrganizationLogo(organization_id=org.id, png=_ws04_png("blue")), CompanyLogo(company_id=company.id, png=_ws04_png("red"))]); db.flush()
    assert not _ws04_read(pdf_facture(db, invoice))[1]
    company2, sale = _ws04_invoice(db, org, "Vendeur fictif")
    db.add(CompanyLogo(company_id=company2.id, png=b"invalid image")); db.flush()
    assert not _ws04_read(pdf_facture(db, sale))[1]
    sale.total_ttc = Decimal("999")
    with pytest.raises(DocumentIncoherentError):
        pdf_facture(db, sale)


def test_ws04_footer_and_watermark_each_page():
    from io import BytesIO
    from pypdf import PdfReader
    doc = Document(titre="Etat fictif", pied="Pied de page de recette " * 10, filigrane="PROVISOIRE", tableaux=[Tableau(colonnes=[Colonne("Compte"), Colonne("Libelle")], lignes=[[str(i), "Ligne fictive"] for i in range(180)])])
    reader = PdfReader(BytesIO(rendre_pdf(doc)))
    assert len(reader.pages) > 1
    for index, page in enumerate(reader.pages, 1):
        text = page.extract_text()
        assert "PROVISOIRE" in text and "Pied de page de recette" in text and f"page {index}" in text
        # Physical PDF coordinates: footer remains horizontal and at bottom.
        positions = []
        def visitor(text, cm, tm, font, size):
            if f"page {index}" in text:
                positions.append((cm[0], cm[1], tm[5]))
        page.extract_text(visitor_text=visitor)
        assert any(abs(a - 1) < 0.01 and abs(b) < 0.01 and 0 < y < 55 for a, b, y in positions)
