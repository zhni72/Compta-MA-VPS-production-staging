"""FISC-UX-01/02 : valeurs affichees, provenance et lecture seule."""
from html.parser import HTMLParser
import secrets

import pytest
from sqlalchemy import func, select

from app.core.rates_ma import SOURCES_REFERENTIELS
from app.models import Entry
from app.services.vat import SOURCES_ECHEANCES_TVA


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = self.row = self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None


@pytest.fixture
def fiscal_tables(client, db, ctx):
    from app.db.seed import create_user
    password = "Aa1!" + secrets.token_urlsafe(24)
    create_user(db, "fisc-ux-reader@example.test", password, roles=("LECTEUR",), company=ctx["company"])
    db.commit()
    login = client.post("/connexion", data={"email": "fisc-ux-reader@example.test", "password": password}, follow_redirects=False)
    assert login.status_code == 303
    before = db.scalar(select(func.count(Entry.id)))
    response = client.get("/parametres/referentiels", follow_redirects=False)
    assert response.status_code == 200
    assert db.scalar(select(func.count(Entry.id))) == before
    parser = _Tables()
    parser.feed(response.text)
    return {tuple(table[0]): table[1:] for table in parser.tables if table}


@pytest.mark.parametrize("year,expected", [
    (2025, "standard : 20 % | small_profit : 17,5 % | large_company : 34 % | middle_profit : 22,75 % | special_20_large : 31,25 % | industrial : 21,5 % | financial : 39,25 % | cfc : 18,75 %"),
    (2026, "standard : 20 % | large_company : 35 % | financial : 40 % | cfc : 20 %"),
])
def test_is_display(fiscal_tables, year, expected):
    assert dict(fiscal_tables[("Exercice", "Detail par tranche")])[str(year)] == expected


def test_cm_display(fiscal_tables):
    expected = "Taux : 0,25 % | Minimum : 3 000,00 DH | Exonération : 36 mois | Butée depuis la constitution : 60 mois"
    assert dict(fiscal_tables[("Exercice", "Parametres")]) == {"2025": expected, "2026": expected}


def test_source_labels_and_provenance(fiscal_tables):
    rows = fiscal_tables[("Exercice", "Parametre", "Valeur", "Base", "Source", "Statut")]
    expected = [[str(year), *(source[k] for k in ("element", "valeur", "base", "source", "statut"))] for year, sources in sorted(SOURCES_REFERENTIELS.items()) for source in sources]
    assert len(rows) == 16
    assert all(row[1] for row in rows)
    assert rows == [[" ".join(cell.split()) for cell in row] for row in expected]


def test_vat_deadlines_unchanged(fiscal_tables):
    rows = fiscal_tables[("Exercice", "Element", "Regle", "Source", "Statut")]
    expected = [[str(year), *(source[k] for k in ("element", "valeur", "source", "statut"))] for year, sources in sorted(SOURCES_ECHEANCES_TVA.items()) for source in sources]
    assert rows == [[" ".join(cell.split()) for cell in row] for row in expected]
