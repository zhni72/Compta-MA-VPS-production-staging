"""Fixtures pytest : base SQLite en memoire (defaut) ou PostgreSQL reel (option).

Mode par defaut (``TEST_DATABASE_URL`` absent) : **SQLite en memoire** - aucun
fichier n'est cree, chaque test part d'une base vierge.

Mode PostgreSQL (``TEST_DATABASE_URL`` renseigne) : le schema est **pre-cree par
Alembic** (``alembic upgrade head`` vers la revision courante) ; aucun
``create_all`` n'est jamais utilise. Chaque test s'execute dans une transaction
externe annulee au teardown : les ``commit()`` internes des tests deviennent des
``SAVEPOINT`` (via ``join_transaction_mode="create_savepoint"``) et sont donc
defaits, ce qui isole totalement les tests malgre ces commits.

Garde-fou : l'URL PostgreSQL doit cibler **exactement** la base ``compta_ma_test``
(jamais ``compta_ma_staging``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import seed as seed_module
from app.db.base import Base

TEST_YEAR = 2026
TEST_ICE = "001234567000012"

# Base PostgreSQL autorisee pour les tests (garde-fou dur, cf. PG5B).
EXPECTED_PG_DATABASE = "compta_ma_test"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


def _postgres_engine():
    """Moteur PostgreSQL de test, apres validation stricte de l'URL cible."""
    url = make_url(TEST_DATABASE_URL)
    if url.get_backend_name() != "postgresql":
        raise RuntimeError(
            "TEST_DATABASE_URL doit cibler PostgreSQL, recu : " + url.drivername
        )
    if url.database != EXPECTED_PG_DATABASE:
        raise RuntimeError(
            "Garde-fou PG5B : la base de test doit etre exactement "
            f"'{EXPECTED_PG_DATABASE}', refus d'utiliser '{url.database}'."
        )
    return create_engine(TEST_DATABASE_URL, pool_pre_ping=True, future=True)


@pytest.fixture()
def db() -> Iterator[Session]:
    """Session SQLAlchemy isolee par test (SQLite memoire ou PostgreSQL reel).

    - SQLite (defaut) : moteur memoire + ``create_all`` + ``StaticPool``.
    - PostgreSQL (``TEST_DATABASE_URL``) : schema Alembic reassocie, chaque test
      dans une transaction externe (SAVEPOINT pour les ``commit()`` internes)
      annulee au teardown.
    """
    if TEST_DATABASE_URL:
        engine = _postgres_engine()
        connection = engine.connect()
        # Transaction externe : jamais validee -> tout est annule au teardown.
        transaction = connection.begin()
        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
            autoflush=False,
            expire_on_commit=False,
        )
        try:
            yield session
        finally:
            session.close()
            if transaction.is_active:
                transaction.rollback()
            connection.close()
            engine.dispose()
        return

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def ctx(db: Session) -> dict:
    """Plan comptable CGNC, taux de TVA, roles, une societe et un administrateur."""
    seed_module.load_plan_comptable(db)
    seed_module.seed_vat_rates(db)
    seed_module.seed_roles(db)
    company = seed_module.create_company(
        db,
        "Atlas Test SARL",
        year=TEST_YEAR,
        ice=TEST_ICE,
        fiscal_id="1234567",
        rc="12345",
        address="12 rue des Tests",
        city="Casablanca",
    )
    user = seed_module.create_user(
        db,
        "admin@test.ma",
        "MotDePasse123",
        full_name="Admin Test",
        roles=("ADMIN", "EXPERT_COMPTABLE"),
        company=company,
        is_superadmin=True,
    )
    db.commit()
    return {"company": company, "user": user, "year": TEST_YEAR}



@pytest.fixture()
def greffe_chronologie(db, ctx, monkeypatch):
    """Horloge métier isolée, indépendante de la date système, sur demande."""
    from datetime import date, timedelta
    from app.services import greffe
    from app.services.accounting import get_fiscal_year

    exercice = get_fiscal_year(db, ctx["company"].id, ctx["year"])
    fin = exercice.end_date or date(ctx["year"], 12, 31)
    ag = fin + timedelta(days=30)
    jour = ag + timedelta(days=5)

    class Horloge(date):
        @classmethod
        def today(cls):
            return cls(jour.year, jour.month, jour.day)

    monkeypatch.setattr(greffe, "date", Horloge)
    ctx["greffe_fin_exercice"] = fin
    ctx["greffe_date_ag"] = ag
    ctx["greffe_jour"] = jour
    return ctx


def _envelopper_csrf(test_client):
    """Simule un navigateur conforme (LAC-IAM-01, CSRF synchroniseur).

    Ajoute automatiquement la preuve CSRF aux requêtes web non sûres quand un
    cookie d'authentification est présent et que l'appelant n'a fourni aucune
    preuve explicite — exactement comme un formulaire rendu par le serveur.
    Les tests CSRF dédiés contournent l'enveloppe via `client.request(...)`
    (non enveloppé) ou une preuve explicitement fausse.
    """
    from app.core.security import decode_token_unverified
    from app.web.deps import (
        MFA_PENDING_COOKIE,
        SESSION_COOKIE,
        csrf_token_for_jti,
    )

    def _preuve() -> str | None:
        jeton = test_client.cookies.get(SESSION_COOKIE) or test_client.cookies.get(
            MFA_PENDING_COOKIE
        )
        payload = decode_token_unverified(jeton) if jeton else None
        jti = (payload or {}).get("jti")
        return csrf_token_for_jti(str(jti)) if jti else None

    def _envelopper(methode, originale):
        def envoi(url, **kwargs):
            if "json" in kwargs:
                # Appels API JSON (Bearer explicite, surface non-cookie) :
                # aucune preuve CSRF à simuler, transmission intacte.
                return originale(url, **kwargs)
            headers = dict(kwargs.get("headers") or {})
            donnees = kwargs.get("data")
            explicite = "x-csrf-token" in {k.lower() for k in headers} or (
                isinstance(donnees, dict) and "csrf_token" in donnees
            )
            preuve = None if explicite else _preuve()
            if preuve is not None:
                if isinstance(donnees, dict):
                    kwargs["data"] = {**donnees, "csrf_token": preuve}
                elif donnees is None and "files" not in kwargs and "content" not in kwargs:
                    kwargs["data"] = {"csrf_token": preuve}
                else:
                    headers["X-CSRF-Token"] = preuve
                    kwargs["headers"] = headers
            else:
                kwargs["headers"] = headers
            return originale(url, **kwargs)

        return envoi

    for methode in ("post", "put", "patch", "delete"):
        originale = getattr(test_client, methode)
        setattr(test_client, methode, _envelopper(methode.upper(), originale))


@pytest.fixture()
def client(db: Session, ctx: dict):
    """Client HTTP de test partageant la base en memoire du test."""
    from fastapi.testclient import TestClient

    from app.db.session import get_db
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        _envelopper_csrf(test_client)
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def auth_headers(client) -> dict:
    """En-tetes d'authentification de l'administrateur de test (API sous /api)."""
    response = client.post(
        "/api/auth/token", data={"username": "admin@test.ma", "password": "MotDePasse123"}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture(autouse=True)
def _reglage_mfa_tests(monkeypatch):
    """Réglage MFA des tests : obligation désactivée sauf opt-in explicite.

    La production/DEMO garde `mfa_required_privileged=True` (défaut). Les
    600+ tests historiques utilisent un superadmin sans enrôlement : les faire
    tous enrôler serait du bruit. Les tests MFA dédiés réactivent
    l'obligation par `monkeypatch` (comportement production prouvé).
    """
    from app.core.config import settings as _settings

    monkeypatch.setattr(_settings, "mfa_required_privileged", False, raising=False)


@pytest.fixture(autouse=True)
def _cle_mfa_ephemere(monkeypatch):
    """Clé Fernet éphémère pour les tests MFA (LAC-IAM-01).

    Les compteurs et sessions sont persistés dans la base éphémère du test :
    l'isolation est native (plus de registre mémoire à vider).
    """
    from cryptography.fernet import Fernet

    from app.core.config import settings

    monkeypatch.setattr(
        settings, "mfa_encryption_key", Fernet.generate_key().decode(), raising=False
    )