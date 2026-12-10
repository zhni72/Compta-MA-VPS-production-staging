"""PG6E1 - tests de durcissement de la configuration de production.

Ces tests construisent `Settings` **directement** (arguments explicites) : ils ne
dependent ni d'un fichier `.env`, ni d'un serveur PostgreSQL. Les controles de
securite ne s'appliquent qu'en `environment == "production"` ; les valeurs par
defaut de developpement restent valides.
"""

from __future__ import annotations

import secrets

import pytest
from pydantic import ValidationError

from app.core.config import (
    MIN_SECRET_KEY_LENGTH,
    PLACEHOLDER_SECRET_KEY,
    Settings,
)

# Configurations valides reutilisables (aucun secret reel : valeurs de test).
PG_DATABASE_URL = "postgresql+psycopg://compta_ma_app:motdepasse_test@db:5432/compta_ma"
PG_MIGRATION_URL = (
    "postgresql+psycopg://compta_ma_migrator:motdepasse_test@db:5432/compta_ma"
)
SQLITE_DATABASE_URL = "sqlite:///./compta_ma.db"
# Secret de test suffisamment long (>= 32) et different du placeholder.
VALID_SECRET_KEY = secrets.token_urlsafe(32)


def test_a_development_defaults_remain_valid():
    """A. Les valeurs par defaut de developpement restent acceptees."""
    assert Settings.model_fields["environment"].default == "development"

    settings = Settings(
        environment="development",
        debug=True,
        database_url=SQLITE_DATABASE_URL,
        secret_key=PLACEHOLDER_SECRET_KEY,
    )
    assert settings.environment == "development"
    assert settings.debug is True
    assert settings.is_sqlite is True
    assert settings.secret_key == PLACEHOLDER_SECRET_KEY


def test_a_test_environment_also_accepts_defaults():
    """A (bis). L'environnement `test` n'applique aucun controle de production."""
    settings = Settings(
        environment="test",
        debug=True,
        database_url=SQLITE_DATABASE_URL,
        secret_key=PLACEHOLDER_SECRET_KEY,
    )
    assert settings.environment == "test"


def test_b_production_rejects_debug_true():
    """B. La production refuse DEBUG=true."""
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=True,
            database_url=PG_DATABASE_URL,
            secret_key=VALID_SECRET_KEY,
        )
    assert "DEBUG" in str(excinfo.value)


def test_c_production_rejects_sqlite_database_url():
    """C. La production refuse une DATABASE_URL SQLite."""
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=SQLITE_DATABASE_URL,
            secret_key=VALID_SECRET_KEY,
        )
    assert "SQLite" in str(excinfo.value)


def test_d_production_rejects_placeholder_secret_key():
    """D. La production refuse le SECRET_KEY d'exemple."""
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=PG_DATABASE_URL,
            secret_key=PLACEHOLDER_SECRET_KEY,
        )
    assert "SECRET_KEY" in str(excinfo.value)


def test_e_production_rejects_short_secret_key():
    """E. La production refuse un SECRET_KEY de moins de 32 caracteres."""
    secret_court = "secret-trop-court"  # < MIN_SECRET_KEY_LENGTH et != placeholder
    assert len(secret_court) < MIN_SECRET_KEY_LENGTH
    assert secret_court != PLACEHOLDER_SECRET_KEY

    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=PG_DATABASE_URL,
            secret_key=secret_court,
        )
    assert "SECRET_KEY" in str(excinfo.value)


def _cle_mfa_test() -> str:
    """Clé Fernet de test générée en mémoire (jamais un secret réel)."""
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def test_f_valid_production_postgresql_runtime_config_accepted():
    """F. Une configuration runtime PostgreSQL de production valide est acceptee.

    `MIGRATION_DATABASE_URL` n'est PAS requise pour demarrer l'application.
    LAC-IAM-01 : `MFA_ENCRYPTION_KEY` (distincte, hors dépôt) est requise.
    """
    settings = Settings(
        environment="production",
        debug=False,
        database_url=PG_DATABASE_URL,
        secret_key=VALID_SECRET_KEY,
        mfa_encryption_key=_cle_mfa_test(),
    )
    assert settings.environment == "production"
    assert settings.debug is False
    assert settings.is_sqlite is False
    assert settings.migration_database_url is None
    # sans URL de migration, Alembic retombe sur DATABASE_URL
    assert settings.alembic_database_url == PG_DATABASE_URL


def test_g_alembic_database_url_defaults_to_database_url():
    """G. Sans MIGRATION_DATABASE_URL, Alembic utilise DATABASE_URL."""
    settings = Settings(database_url=SQLITE_DATABASE_URL)
    assert settings.migration_database_url is None
    assert settings.alembic_database_url == SQLITE_DATABASE_URL


def test_h_alembic_database_url_prefers_migration_database_url():
    """H. Avec MIGRATION_DATABASE_URL, Alembic l'utilise en priorite."""
    settings = Settings(
        database_url=PG_DATABASE_URL,
        migration_database_url=PG_MIGRATION_URL,
    )
    assert settings.alembic_database_url == PG_MIGRATION_URL
    assert settings.migration_database_url == PG_MIGRATION_URL


def test_i_production_requiert_cle_mfa_distincte():
    """I (LAC-IAM-01). La production exige MFA_ENCRYPTION_KEY."""
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=PG_DATABASE_URL,
            secret_key=VALID_SECRET_KEY,
        )
    assert "MFA_ENCRYPTION_KEY" in str(excinfo.value)


def test_j_production_smtp_reel_exige_tls_et_base_publique():
    """J (LAC-IAM-01). SMTP réel : TLS + identifiants + base https requis."""
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=PG_DATABASE_URL,
            secret_key=VALID_SECRET_KEY,
            mfa_encryption_key=_cle_mfa_test(),
            mail_simulation=False,
        )
    assert "smtp_host" in str(excinfo.value)
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            environment="production",
            debug=False,
            database_url=PG_DATABASE_URL,
            secret_key=VALID_SECRET_KEY,
            mfa_encryption_key=_cle_mfa_test(),
            mail_simulation=False,
            smtp_host="smtp.lacompta.ma",
            smtp_username="noreply",
            smtp_password="motdepasse_test",
            public_base_url="https://demo.lacompta.ma",
            smtp_use_tls=False,
        )
    assert "TLS" in str(excinfo.value)


def test_k_demo_exposee_exige_cle_mfa(monkeypatch):
    """K (LAC-IAM-01). DEMO exposée : clé MFA requise, base https requise."""
    monkeypatch.setenv("LACOMPTA_ENV", "demo")
    monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
    monkeypatch.setenv("PUBLIC_SIGNUP_COMPANY_IDS", "1")
    monkeypatch.setenv("ADMIN_NOTIFICATION_EMAIL", "admin@example.test")
    with pytest.raises(ValidationError) as excinfo:
        Settings(database_url=SQLITE_DATABASE_URL)
    assert "MFA_ENCRYPTION_KEY" in str(excinfo.value)
    settings = Settings(
        database_url=SQLITE_DATABASE_URL, mfa_encryption_key=_cle_mfa_test()
    )
    assert settings.is_demo is True