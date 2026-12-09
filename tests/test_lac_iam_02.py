"""Recette LAC-IAM-02 — fin de la boucle post-enrôlement, codes de secours
optionnels, réinitialisation MFA administrée et autorisation de ré-enrôlement
à usage unique.

Périmètre prouvé ici (numérotation du lot) :

- **S01** : après confirmation de l'enrôlement, la session de transition est
  remplacée par une session validée MFA (plus de boucle 303 `/` ↔ `/mfa/enroler`).
- **S02** : aucun code de secours n'est créé automatiquement ; ils sont générés
  à la demande depuis la page Sécurité (mot de passe + TOTP exigés).
- **S03** : la réinitialisation MFA par un administrateur exige rôle ADMIN,
  ré-authentification, motif obligatoire, périmètre (jamais soi-même, SUPERADMIN
  réservé au SUPERADMIN) et laisse une trace d'audit exploitable.
- **S04** : le ré-enrôlement n'est possible qu'avec une autorisation à usage
  unique remise hors bande ; elle est hachée en base, expire et reste
  « fail-closed » une fois échue.
"""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db import seed as seed_module
from app.db.base import Base
from app.models import AuditLog, RecoveryCode, User, UserTotp
from app.services import totp as totp_service
from app.services.mfa_recovery import (
    MfaRecoveryError,
    authorization_expired,
    consume_authorization,
    enrollment_secret,
    issue_authorization,
    pending_authorization,
    valider_motif,
    verify_actor_totp,
)
from app.services.sessions import create_session, list_active_sessions

pytestmark = pytest.mark.usefixtures("ctx")

UTC = timezone.utc
OUTIL = Path(__file__).resolve().parent.parent / "tools" / "reset_admin_mfa.py"
MOTIF = "Telephone perdu, identite verifiee par le support"


def _naif(moment: datetime) -> datetime:
    return moment.replace(tzinfo=None)


def _connecter(client, email="admin@test.ma", password="MotDePasse123"):
    reponse = client.post(
        "/connexion", data={"email": email, "password": password, "next": "/"},
        follow_redirects=False,
    )
    assert reponse.status_code == 303, reponse.text
    return reponse


def _activer_mfa(db: Session, user: User) -> bytes:
    """Enrôle la MFA directement en base (miroir du parcours web confirmé)."""
    secret = totp_service.generate_secret()
    db.add(UserTotp(
        user_id=user.id, secret_encrypted=totp_service.encrypt_secret(secret),
        enabled=True, enrolled_at=_naif(datetime.now(UTC)),
        confirmed_at=_naif(datetime.now(UTC)), last_counter=-1,
    ))
    db.commit()
    return secret


def _code_courant(secret: bytes) -> str:
    return totp_service.code_at(secret, totp_service.current_counter())


def _code_affiche(html: str) -> str:
    """Extrait le code d'autorisation rendu une seule fois (page de reset)."""
    trouve = re.search(r'<p class="code"[^>]*>([^<]+)</p>', html)
    assert trouve, "code d'autorisation absent de la page de réinitialisation"
    return trouve.group(1).strip()


def _cible(db: Session, ctx: dict, roles: tuple[str, ...] = ("COMPTABLE",),
           email: str = "cible2@test.ma", **extra) -> User:
    utilisateur = seed_module.create_user(
        db, email, "MotDePasse12345!", full_name="Cible",
        roles=roles, company=ctx["company"], **extra,
    )
    db.commit()
    return utilisateur


# ---------------------------------------------------------------------------
# S01 — plus de boucle après l'enrôlement
# ---------------------------------------------------------------------------
class TestS01BoucleEnrolement:
    def test_confirmation_ouvre_une_session_utilisable(self, client, db: Session, ctx):
        _connecter(client)
        page = client.get("/mfa/enroler")
        assert page.status_code == 200 and "data:image/png;base64," in page.text
        db.expire_all()
        secret = totp_service.decrypt_secret(db.get(UserTotp, ctx["user"].id).secret_encrypted)
        reponse = client.post(
            "/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
            follow_redirects=False,
        )
        assert reponse.status_code == 303
        assert client.cookies.get("compta_session") is not None
        # S01 : l'accueil n'est plus refusé, donc plus de rebond vers /mfa/enroler.
        accueil = client.get("/", follow_redirects=False)
        assert accueil.status_code == 200, accueil.headers.get("location")
        # Et la page Sécurité affiche l'état actif (pas un second enrôlement).
        securite = client.get("/mfa/enroler")
        assert securite.status_code == 200 and "Second facteur actif" in securite.text

    def test_ancienne_session_transition_invalidee(self, client, db: Session, ctx):
        from app.core.security import decode_token
        from app.services.sessions import SessionRefused, validate_session

        _connecter(client)
        jeton_transition = client.cookies.get("compta_session")
        assert client.get("/mfa/enroler").status_code == 200  # posture de transition
        db.expire_all()
        secret = totp_service.decrypt_secret(db.get(UserTotp, ctx["user"].id).secret_encrypted)
        assert client.post(
            "/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
            follow_redirects=False,
        ).status_code == 303
        assert client.cookies.get("compta_session") != jeton_transition
        # L'ancien jeton de transition est révoqué (rotation atomique, S01).
        db.expire_all()
        with pytest.raises(SessionRefused):
            validate_session(db, decode_token(jeton_transition))


# ---------------------------------------------------------------------------
# S02 — codes de secours optionnels (opt-in)
# ---------------------------------------------------------------------------
class TestS02CodesOptIn:
    def test_enrolement_ne_cree_aucun_code(self, client, db: Session, ctx):
        _connecter(client)
        client.get("/mfa/enroler")
        db.expire_all()
        secret = totp_service.decrypt_secret(db.get(UserTotp, ctx["user"].id).secret_encrypted)
        client.post("/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
                    follow_redirects=False)
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == ctx["user"].id
        ).count() == 0
        page = client.get("/mfa/enroler")
        assert "Aucun code de secours actif" not in page.text
        assert 'action="/mfa/codes/renouveler"' not in page.text
        assert 'href="/mfa/codes"' in page.text  # accès volontaire via le menu

    def test_generation_sur_demande_exige_mot_de_passe_et_totp(self, client, db: Session, ctx):
        _connecter(client)  # session pleine AVANT l'enrôlement
        secret = _activer_mfa(db, ctx["user"])
        page = client.get("/mfa/codes")
        assert page.status_code == 200 and "Générer des codes de secours" in page.text
        # Mot de passe erroné : aucun code créé.
        client.post("/mfa/codes/renouveler",
                    data={"password": "MauvaisMotDePasse!", "code": _code_courant(secret)})
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == ctx["user"].id
        ).count() == 0
        # TOTP erroné : aucun code créé.
        client.post("/mfa/codes/renouveler",
                    data={"password": "MotDePasse123", "code": "000000"})
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == ctx["user"].id
        ).count() == 0
        # Preuve complète : 10 codes affichés une seule fois.
        reponse = client.post("/mfa/codes/renouveler",
                              data={"password": "MotDePasse123",
                                    "code": _code_courant(secret)})
        assert reponse.status_code == 200 and "usage unique" in reponse.text
        actifs = db.execute(
            select(RecoveryCode).where(
                RecoveryCode.user_id == ctx["user"].id, RecoveryCode.used_at.is_(None)
            )
        ).scalars().all()
        assert len(actifs) == 10

    def test_renouvellement_invalide_les_anciens(self, client, db: Session, ctx):
        _connecter(client)
        secret = _activer_mfa(db, ctx["user"])
        compteur = totp_service.current_counter()
        client.post("/mfa/codes/renouveler",
                    data={"password": "MotDePasse123", "code": _code_courant(secret)})
        empreintes = {c.code_hash for c in db.execute(
            select(RecoveryCode).where(RecoveryCode.user_id == ctx["user"].id)
        ).scalars().all()}
        assert len(empreintes) == 10
        # Rejeu du même pas temporel : refusé (anti-rejeu), codes inchangés.
        client.post("/mfa/codes/renouveler",
                    data={"password": "MotDePasse123", "code": _code_courant(secret)})
        inchangees = {c.code_hash for c in db.execute(
            select(RecoveryCode).where(RecoveryCode.user_id == ctx["user"].id)
        ).scalars().all()}
        assert inchangees == empreintes
        # Pas temporel suivant : renouvellement accepté, anciens codes invalidés.
        client.post("/mfa/codes/renouveler",
                    data={"password": "MotDePasse123",
                          "code": totp_service.code_at(secret, compteur + 1)})
        nouvelles = {c.code_hash for c in db.execute(
            select(RecoveryCode).where(RecoveryCode.user_id == ctx["user"].id)
        ).scalars().all()}
        assert len(nouvelles) == 10 and not (empreintes & nouvelles)


# ---------------------------------------------------------------------------
# S03 — réinitialisation MFA administrée (page Utilisateurs)
# ---------------------------------------------------------------------------
def _reset(client, cible_id: int, **donnees):
    corps = {"reauth_password": "MotDePasse123", "motif": MOTIF, **donnees}
    return client.post(
        f"/parametres/utilisateurs/{cible_id}/reinitialiser-mfa",
        data=corps, follow_redirects=False,
    )


class TestS03ReinitAdmin:
    def test_soi_meme_refuse(self, client, db: Session, ctx):
        _connecter(client)
        _activer_mfa(db, ctx["user"])
        reponse = _reset(client, ctx["user"].id)
        assert reponse.status_code == 303
        db.expire_all()
        ligne = db.get(UserTotp, ctx["user"].id)
        assert ligne is not None and ligne.enabled  # rien n'a bougé

    def test_role_insuffisant_refuse(self, client, db: Session, ctx):
        acteur = _cible(db, ctx, roles=("COMPTABLE",), email="comptable@test.ma")
        cible = _cible(db, ctx, email="cible3@test.ma")
        _activer_mfa(db, cible)
        _connecter(client, email=acteur.email, password="MotDePasse12345!")
        reponse = _reset(client, cible.id, reauth_password="MotDePasse12345!")
        assert reponse.status_code == 403
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled

    def test_superadmin_protege(self, client, db: Session, ctx):
        acteur = _cible(db, ctx, roles=("ADMIN",), email="admin2@test.ma")
        superadmin = _cible(db, ctx, roles=("ADMIN",), email="super@test.ma",
                            is_superadmin=True)
        _activer_mfa(db, superadmin)
        _connecter(client, email=acteur.email, password="MotDePasse12345!")
        reponse = _reset(client, superadmin.id, reauth_password="MotDePasse12345!")
        assert reponse.status_code == 303
        db.expire_all()
        assert db.get(UserTotp, superadmin.id).enabled  # refusé

    def test_audit_et_autorisation_jamais_stockee(self, client, db: Session, ctx):
        cible = _cible(db, ctx, email="cible4@test.ma")
        _activer_mfa(db, cible)
        db.add(RecoveryCode(user_id=cible.id, code_hash="empreinte-de-test"))
        create_session(db, cible)
        db.commit()
        _connecter(client)
        reponse = _reset(client, cible.id)
        assert reponse.status_code == 200, reponse.text
        code = _code_affiche(reponse.text)
        db.expire_all()
        # Effets en base : plus de second facteur utilisable, plus de session.
        ligne = db.get(UserTotp, cible.id)
        assert ligne is not None and ligne.enabled is False
        assert pending_authorization(db, cible.id) is not None
        assert list_active_sessions(db, cible.id) == []
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == cible.id
        ).count() == 0
        # Le code n'existe en clair nulle part : ni en base, ni dans l'audit.
        assert code not in (ligne.secret_encrypted or "")
        traces = db.execute(
            select(AuditLog).where(AuditLog.action == "MFA_RESET_BY_ADMIN")
        ).scalars().all()
        assert traces, "opération non journalisée"
        trace = traces[0].payload_json or ""
        assert MOTIF in trace and code not in trace
        assert '"sessions_revoquees": 1' in trace


# ---------------------------------------------------------------------------
# S04 — autorisation de ré-enrôlement à usage unique
# ---------------------------------------------------------------------------
def _emettre(db: Session, user: User, *, minutes: int | None = None):
    return issue_authorization(
        db, user, issued_by="user:1", source="test", motif=MOTIF, minutes=minutes
    )


class TestS04Autorisation:
    def test_code_jamais_persiste_en_clair(self, db: Session, ctx: dict):
        cible = _cible(db, ctx, email="s04a@test.ma")
        secret_initial = _activer_mfa(db, cible)
        autorisation = _emettre(db, cible)
        db.expire_all()
        ligne = db.get(UserTotp, cible.id)
        assert autorisation.code not in (ligne.secret_encrypted or "")
        # Le blob ne contient qu'un payload haché, plus aucun secret TOTP.
        contenu = totp_service.decrypt_secret(ligne.secret_encrypted)
        assert autorisation.code.encode() not in contenu
        assert b'"kind":"pending_reenroll"' in contenu
        assert enrollment_secret(db, cible.id) is None
        assert secret_initial not in contenu  # ancien secret effacé

    def test_usage_unique(self, db: Session, ctx: dict):
        cible = _cible(db, ctx, email="s04b@test.ma")
        _activer_mfa(db, cible)
        autorisation = _emettre(db, cible)
        secret = consume_authorization(db, cible, autorisation.code)
        assert enrollment_secret(db, cible.id) == secret
        with pytest.raises(MfaRecoveryError):
            consume_authorization(db, cible, autorisation.code)

    def test_code_errone_refuse_sans_consommer(self, db: Session, ctx: dict):
        cible = _cible(db, ctx, email="s04c@test.ma")
        _activer_mfa(db, cible)
        autorisation = _emettre(db, cible)
        with pytest.raises(MfaRecoveryError):
            consume_authorization(db, cible, "mauvais-code")
        assert pending_authorization(db, cible.id) is not None  # toujours utilisable
        consume_authorization(db, cible, autorisation.code)

    def test_expiration_fail_closed(self, db: Session, ctx: dict):
        cible = _cible(db, ctx, email="s04d@test.ma")
        _activer_mfa(db, cible)
        autorisation = _emettre(db, cible, minutes=0)
        assert pending_authorization(db, cible.id) is None
        assert authorization_expired(db, cible.id) is True
        with pytest.raises(MfaRecoveryError, match="expir"):
            consume_authorization(db, cible, autorisation.code)

    def test_sessions_et_codes_revoques(self, db: Session, ctx: dict):
        cible = _cible(db, ctx, email="s04e@test.ma")
        _activer_mfa(db, cible)
        for indice in range(3):
            db.add(RecoveryCode(user_id=cible.id, code_hash=f"empreinte-{indice}"))
        create_session(db, cible)
        create_session(db, cible)
        db.commit()
        assert len(list_active_sessions(db, cible.id)) == 2
        autorisation = _emettre(db, cible)
        assert autorisation.sessions_revoquees == 2
        assert autorisation.codes_revoques == 3
        assert list_active_sessions(db, cible.id) == []
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == cible.id
        ).count() == 0

    def test_motif_obligatoire(self):
        with pytest.raises(MfaRecoveryError):
            valider_motif("court")
        with pytest.raises(MfaRecoveryError):
            valider_motif(None)
        assert valider_motif("  espaces   multiples  ") == "espaces multiples"
        assert len(valider_motif("x" * 400)) == 200

    def test_verification_totp_acteur(self, db: Session, ctx: dict):
        acteur = _cible(db, ctx, roles=("ADMIN",), email="acteur-totp@test.ma")
        # Administrateur non enrôlé : le mot de passe re-fourni suffit.
        assert verify_actor_totp(db, acteur, None) is True
        secret = _activer_mfa(db, acteur)
        assert verify_actor_totp(db, acteur, "000000") is False
        assert verify_actor_totp(db, acteur, _code_courant(secret)) is True
        db.commit()
        assert verify_actor_totp(db, acteur, _code_courant(secret)) is False  # rejeu


# ---------------------------------------------------------------------------
# S04 (suite) — parcours web bout en bout après réinitialisation
# ---------------------------------------------------------------------------
class TestS04ParcoursWeb:
    def test_reenrolement_complet_apres_reset(self, client, db: Session, ctx):
        cible = _cible(db, ctx, roles=("ADMIN",), email="s04web@test.ma")
        ancien_secret = _activer_mfa(db, cible)
        _connecter(client)
        reponse = _reset(client, cible.id)
        assert reponse.status_code == 200, reponse.text
        code = _code_affiche(reponse.text)

        client.cookies.clear()
        _connecter(client, email=cible.email, password="MotDePasse12345!")
        page = client.get("/mfa/enroler")
        assert page.status_code == 200
        assert "data:image/png;base64," not in page.text  # aucun QR avant autorisation
        assert "hors de ce site" in page.text
        assert client.get("/mfa/qr.png").status_code == 409

        # Confirmation impossible sans autorisation consommée.
        client.post("/mfa/enroler/confirmer", data={"code": "123456"},
                    follow_redirects=False)
        # Code erroné : refusé, autorisation intacte.
        client.post("/mfa/enroler/autoriser", data={"code": "mauvais-code"},
                    follow_redirects=False)
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled is False
        assert pending_authorization(db, cible.id) is not None

        # Code valide : usage unique, un secret neuf devient consultable.
        client.post("/mfa/enroler/autoriser", data={"code": code}, follow_redirects=False)
        db.expire_all()
        assert pending_authorization(db, cible.id) is None
        page = client.get("/mfa/enroler")
        assert page.status_code == 200
        assert "data:image/png;base64," in page.text
        secret = enrollment_secret(db, cible.id)
        assert secret is not None and secret != ancien_secret

        # Rejeu du même code : refusé (plus aucune autorisation en attente).
        client.post("/mfa/enroler/autoriser", data={"code": code}, follow_redirects=False)
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled is False

        # Enrôlement confirmé puis accueil accessible : plus de boucle.
        assert client.post(
            "/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
            follow_redirects=False,
        ).status_code == 303
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled is True
        assert client.get("/", follow_redirects=False).status_code == 200

    def test_autorisation_expiree_fail_closed(self, client, db: Session, ctx):
        cible = _cible(db, ctx, roles=("ADMIN",), email="s04exp@test.ma")
        _emettre(db, cible, minutes=0)  # autorisation déjà échue
        _connecter(client, email=cible.email, password="MotDePasse12345!")
        page = client.get("/mfa/enroler")
        assert page.status_code == 200
        assert "Autorisation expirée" in page.text
        assert "/mfa/enroler/autoriser" not in page.text  # formulaire retiré
        assert "data:image/png;base64," not in page.text
        assert client.get("/mfa/qr.png").status_code == 409
        reponse = client.post("/mfa/enroler/confirmer", data={"code": "123456"},
                              follow_redirects=False)
        assert reponse.status_code == 303
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled is False


# ---------------------------------------------------------------------------
# S03/S04 — outil CLI `tools/reset_admin_mfa.py`
# ---------------------------------------------------------------------------
def _charger_outil():
    specification = importlib.util.spec_from_file_location("outil_reset_mfa", OUTIL)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class TestS05OutilCli:
    MOT_DE_PASSE = "MotDePasse123"

    def _base_demo(self, tmp_path) -> tuple[str, int]:
        """Base SQLite isolée : un compte DEMO autorisé, une session ouverte."""
        url = f"sqlite:///{(tmp_path / 'demo.db').as_posix()}"
        moteur = create_engine(url, future=True)
        Base.metadata.create_all(moteur)
        with Session(moteur) as session:
            seed_module.seed_roles(session)
            utilisateur = seed_module.create_user(
                session, "demo.admin1@lacompta.ma", self.MOT_DE_PASSE,
                full_name="Demo Admin", roles=("ADMIN",),
            )
            session.commit()
            create_session(session, utilisateur)
            return url, utilisateur.id

    def _contrat_demo(self, monkeypatch):
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        monkeypatch.setenv("DEMO_SEED_ENABLED", "false")
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(
            settings, "public_base_url", "https://demo.lacompta.ma"
        )
        monkeypatch.setattr(
            settings, "database_url",
            "postgresql+psycopg://compta_ma_app@db:5432/compta_ma"
        )

    def test_refus_hors_perimetre(self, capsys):
        outil = _charger_outil()
        assert outil.main(["--email", "autre@lacompta.ma", "--motif", MOTIF]) == 2
        assert "hors périmètre" in capsys.readouterr().out

    def test_refus_en_production(self, monkeypatch, capsys):
        outil = _charger_outil()
        monkeypatch.delenv("LACOMPTA_ENV", raising=False)
        monkeypatch.delenv("DEMO_INSTANCE_ID", raising=False)
        monkeypatch.setattr(settings, "environment", "production")
        assert outil.main(["--email", "demo.admin1@lacompta.ma", "--motif", MOTIF]) == 2
        assert "marqueurs DEMO" in capsys.readouterr().out

    def test_refus_motif_trop_court(self, monkeypatch, capsys):
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        assert outil.main(["--email", "demo.admin1@lacompta.ma", "--motif", "trop"]) == 2
        assert "REFUS" in capsys.readouterr().out

    def test_refus_marqueurs_incoherents(self, monkeypatch):
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        base = ["--email", "demo.admin1@lacompta.ma", "--motif", MOTIF]

        for key, value in (
            ("LACOMPTA_ENV", "live"),
            ("DEMO_INSTANCE_ID", "other"),
            ("DEMO_SEED_ENABLED", "true"),
        ):
            with monkeypatch.context() as patch:
                patch.setenv(key, value)
                assert outil.main(base) == 2

    def test_refus_surcharge_url(self, monkeypatch, capsys):
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        assert outil.main([
            "--email", "demo.admin1@lacompta.ma",
            "--motif", MOTIF,
            "--database-url", "sqlite:///forbidden.db"
        ]) == 2
        assert "surcharge DATABASE_URL" in capsys.readouterr().out

    def test_refus_base_non_conforme(self, monkeypatch, capsys):
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        monkeypatch.setattr(
            settings, "database_url",
            "postgresql+psycopg://compta_ma_app@live:5432/compta_ma"
        )
        assert outil.main([
            "--email", "demo.admin1@lacompta.ma", "--motif", MOTIF
        ]) == 2
        assert "PostgreSQL DEMO non conforme" in capsys.readouterr().out

    def test_refus_confirmation_sans_operateur(self, monkeypatch, capsys):
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        assert outil.main([
            "--email", "demo.admin1@lacompta.ma",
            "--motif", MOTIF, "--confirm"
        ]) == 2
        assert "operateur obligatoire" in capsys.readouterr().out

    def test_refus_role_non_admin(self, tmp_path, monkeypatch, capsys):
        url, cible_id = self._base_demo(tmp_path)
        moteur = create_engine(url, future=True)

        with Session(moteur) as session:
            cible = session.get(User, cible_id)
            cible.roles.clear()
            cible.is_superadmin = False
            session.commit()

        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        monkeypatch.setattr(
            outil, "create_engine", lambda *a, **kw: moteur
        )
        assert outil.main([
            "--email", "demo.admin1@lacompta.ma",
            "--motif", MOTIF,
            "--operateur", "adminlacompta", "--confirm"
        ]) == 2
        assert "compte administratif" in capsys.readouterr().out

        with Session(moteur) as session:
            assert session.get(UserTotp, cible_id) is None
            assert len(list_active_sessions(session, cible_id)) == 1

    def test_simulation_puis_confirm(self, tmp_path, monkeypatch, capsys):
        url, cible_id = self._base_demo(tmp_path)
        moteur = create_engine(url, future=True)
        self._contrat_demo(monkeypatch)
        outil = _charger_outil()
        monkeypatch.setattr(
            outil, "create_engine", lambda *a, **kw: moteur
        )
        base = ["--email", "demo.admin1@lacompta.ma", "--motif", MOTIF,
                "--operateur", "adminlacompta"]

        # 1) Simulation : aucune écriture, aucun code affiché.
        assert outil.main(base) == 0
        simulation = capsys.readouterr().out
        assert "Simulation : aucune écriture" in simulation
        with Session(moteur) as session:
            assert session.get(UserTotp, cible_id) is None
            assert pending_authorization(session, cible_id) is None
            assert len(list_active_sessions(session, cible_id)) == 1

        # 2) --confirm : autorisation émise, code affiché une seule fois.
        assert outil.main([*base, "--confirm"]) == 0
        sortie = capsys.readouterr().out
        assert "CODE D'AUTORISATION" in sortie
        trouve = re.search(r"^\s{2}([A-Za-z0-9_-]{24,})$", sortie, re.MULTILINE)
        assert trouve, sortie
        code = trouve.group(1)
        assert sortie.count(code) == 1  # jamais répété

        with Session(moteur) as session:
            blob = session.get(UserTotp, cible_id).secret_encrypted
            assert code not in blob  # seule l'empreinte est stockée
            assert pending_authorization(session, cible_id) is not None
            assert list_active_sessions(session, cible_id) == []
            # Le code imprimé est réellement consommable (une seule fois).
            assert consume_authorization(session, session.get(User, cible_id), code)
            traces = session.execute(
                select(AuditLog).where(AuditLog.action == "MFA_RESET_BY_ADMIN")
            ).scalars().all()
            assert len(traces) == 1
            contenu = traces[0].payload_json or ""
            assert '"source": "cli"' in contenu and MOTIF in contenu
            assert code not in contenu
            assert "cli:adminlacompta" in contenu
            assert '"sessions_revoquees": 1' in contenu
