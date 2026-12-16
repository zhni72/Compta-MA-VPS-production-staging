"""Recette LAC-IAM-01 — identités, accès et finalisation PUBLIC LIVE.

Couvre les apports du lot : TOTP (RFC 6238), politique NIST, sessions
persistantes, CSRF synchroniseur, cycle de vie des comptes, outbox SMTP.
Ne rejoue pas les suites historiques inchangées (régressions ciblées §6).
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.password_policy import validate_new_password
from app.core.security import decode_token, hash_password
from app.db import seed as seed_module
from app.models import (
    COMPTE_ACTIF,
    COMPTE_SUSPENDU,
    DEMANDE_EN_ATTENTE,
    DEMANDE_INVITATION_EMISE,
    DEMANDE_KIND_FORMATION,
    DEMANDE_KIND_LIVE,
    DEMANDE_KIND_PROSPECT,
    OUTBOX_PENDING,
    OUTBOX_SENT,
    AccountRequest,
    AuditLog,
    EmailOutbox,
    RateCounter,
    RecoveryCode,
    User,
    UserSession,
    UserTotp,
)
from app.services import account_requests as parcours
from app.services import mail_content, mailer, totp as totp_service
from app.services.account_requests import AccountFlowError
from app.services.mfa_recovery import pending_authorization
from app.services.sessions import (
    AccountBlocked,
    MfaRequired,
    MustEnrollMfa,
    SessionExpired,
    SessionIdleTimeout,
    SessionRevoked,
    check_account_usable,
    create_mfa_pending_token,
    create_session,
    is_privileged,
    list_active_sessions,
    mfa_enrolled,
    purge_expired_sessions,
    revoke_all_user_sessions,
    revoke_session,
    validate_mfa_pending,
    validate_session,
)

pytestmark = pytest.mark.usefixtures("ctx")

UTC = timezone.utc


def _naif(moment: datetime) -> datetime:
    return moment.replace(tzinfo=None)


def _connecter(client, email="admin@test.ma", password="MotDePasse123"):
    reponse = client.post(
        "/connexion", data={"email": email, "password": password, "next": "/"},
        follow_redirects=False,
    )
    assert reponse.status_code == 303, reponse.text
    return reponse


def _activer_mfa(db: Session, user: User, secret: bytes | None = None) -> bytes:
    """Enrôle la MFA directement en base (miroir du parcours web confirmé)."""
    secret = secret or totp_service.generate_secret()
    db.add(UserTotp(
        user_id=user.id, secret_encrypted=totp_service.encrypt_secret(secret),
        enabled=True, enrolled_at=_naif(datetime.now(UTC)),
        confirmed_at=_naif(datetime.now(UTC)), last_counter=-1,
    ))
    db.commit()
    return secret


def _code_courant(secret: bytes) -> str:
    return totp_service.code_at(secret, totp_service.current_counter())


# ---------------------------------------------------------------------------
# TOTP RFC 6238 (vecteurs officiels SHA-1, tronqués à 6 chiffres)
# ---------------------------------------------------------------------------
class TestTotp:
    SECRET_RFC = b"12345678901234567890"

    def test_vecteurs_rfc6238(self):
        # Annexe B RFC 6238 (8 chiffres) : 94287082 / 07081804 / 89005924.
        assert totp_service.code_at(self.SECRET_RFC, 59 // 30) == "287082"
        assert totp_service.code_at(self.SECRET_RFC, 1111111109 // 30) == "081804"
        assert totp_service.code_at(self.SECRET_RFC, 1234567890 // 30) == "005924"

    def test_fenetre_et_format(self):
        secret = totp_service.generate_secret()
        assert totp_service.verify_code(secret, _code_courant(secret), last_counter=-1) is not None
        assert totp_service.verify_code(secret, "abcdef", last_counter=-1) is None
        assert totp_service.verify_code(secret, "12345", last_counter=-1) is None

    def test_anti_rejeu(self):
        secret = totp_service.generate_secret()
        conso = totp_service.verify_code(secret, _code_courant(secret), last_counter=-1)
        assert conso is not None
        assert totp_service.verify_code(secret, _code_courant(secret), last_counter=conso) is None

    def test_chiffrement_clé_distincte(self, monkeypatch):
        secret = totp_service.generate_secret()
        blob = totp_service.encrypt_secret(secret)
        assert blob != base64.b32encode(secret).decode()
        assert totp_service.decrypt_secret(blob) == secret
        monkeypatch.setattr(settings, "mfa_encryption_key", None, raising=False)
        with pytest.raises(RuntimeError):
            totp_service.encrypt_secret(secret)

    def test_qr_et_otpauth(self):
        secret = totp_service.generate_secret()
        b32 = base64.b32encode(secret).decode()
        url = totp_service.otpauth_url("s.admin@lacompta.ma", b32)
        assert url.startswith("otpauth://totp/") and "secret=" in url
        png = totp_service.qr_png_bytes(url)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"

    def test_codes_secours_hashes(self):
        codes = totp_service.generate_recovery_codes()
        assert len(set(codes)) == 10
        empreintes = {totp_service.hash_recovery_code(c) for c in codes}
        assert len(empreintes) == 10 and all(len(e) == 64 for e in empreintes)


# ---------------------------------------------------------------------------
# Politique NIST + suppression du défaut d'amorçage (R-03)
# ---------------------------------------------------------------------------
class TestPolitiqueNist:
    def test_15_minimum_phrase_ok(self):
        assert validate_new_password("phrase correcte batterie agrafe") == []

    def test_court_refuse(self):
        assert validate_new_password("Huit1234") != []

    def test_courant_refuse(self):
        assert validate_new_password("Admin@2026-mot-de-passe") == []  # long mais pas en liste
        assert validate_new_password("azerty") != []

    def test_identifiant_refuse(self):
        assert validate_new_password("s.admin-phrase-secrete-longue", email="s.admin@x.ma") != []
        assert validate_new_password("phrase totalement independante ici", email="s.admin@x.ma") == []

    def test_sans_composition_imposee(self):
        assert validate_new_password("minuscules uniquement ici ok") == []
        assert validate_new_password("   ") != []

    def test_amorcage_exige_secret_explicite(self, db: Session):
        with pytest.raises(ValueError, match="requis"):
            seed_module.bootstrap(db, admin_password=None)
        with pytest.raises(ValueError, match="refusé"):
            seed_module.bootstrap(db, admin_password="court")


# ---------------------------------------------------------------------------
# Sessions adossées (R-04/R-05)
# ---------------------------------------------------------------------------
class TestSessions:
    def test_creation_validation_ok(self, db: Session, ctx: dict):
        jeton = create_session(db, ctx["user"], ip="203.0.113.9")
        user, ligne = validate_session(db, decode_token(jeton))
        assert user.id == ctx["user"].id and ligne.ip == "203.0.113.9"

    def test_jeton_sans_ligne_refuse(self, db: Session, ctx: dict):
        from app.core.security import create_access_token

        jeton = create_access_token(ctx["user"].id)  # hors create_session
        with pytest.raises(SessionExpired):
            validate_session(db, decode_token(jeton))

    def test_revocation_effective(self, db: Session, ctx: dict):
        jeton = create_session(db, ctx["user"])
        jti = decode_token(jeton)["jti"]
        assert revoke_session(db, jti, "test") is True
        assert revoke_session(db, jti, "test") is False
        with pytest.raises(SessionRevoked):
            validate_session(db, decode_token(jeton))

    def test_expiration_absolue(self, db: Session, ctx: dict):
        jeton = create_session(db, ctx["user"], absolute_minutes=60)
        ligne = db.get(UserSession, decode_token(jeton)["jti"])
        ligne.absolute_expires_at = _naif(datetime.now(UTC)) - timedelta(seconds=1)
        db.commit()
        with pytest.raises(SessionExpired):
            validate_session(db, decode_token(jeton))

    def test_inactivite_privilegie(self, db: Session, ctx: dict):
        assert is_privileged(ctx["user"])  # superadmin de test
        jeton = create_session(db, ctx["user"])
        ligne = db.get(UserSession, decode_token(jeton)["jti"])
        ligne.last_seen_at = _naif(datetime.now(UTC)) - timedelta(minutes=16)
        db.commit()
        with pytest.raises(SessionIdleTimeout):
            validate_session(db, decode_token(jeton))

    def test_standard_sans_inactivite_distincte(self, db: Session, ctx: dict):
        user = seed_module.create_user(
            db, "std@test.ma", "MotDePasse12345!", full_name="Std",
            roles=("LECTEUR",), company=ctx["company"],
        )
        db.commit()
        assert not is_privileged(user)
        jeton = create_session(db, user, absolute_minutes=120)
        ligne = db.get(UserSession, decode_token(jeton)["jti"])
        ligne.last_seen_at = _naif(datetime.now(UTC)) - timedelta(minutes=60)
        db.commit()
        valide, _ = validate_session(db, decode_token(jeton))
        assert valide.id == user.id

    def test_comptes_bloques(self, db: Session, ctx: dict):
        user = seed_module.create_user(
            db, "bloq@test.ma", "MotDePasse12345!", full_name="Bloq",
            roles=("COMPTABLE",), company=ctx["company"],
        )
        db.commit()
        jeton = create_session(db, user)
        payload = decode_token(jeton)
        validate_session(db, payload)
        user.status = COMPTE_SUSPENDU
        db.commit()
        with pytest.raises(AccountBlocked):
            validate_session(db, payload)
        user.status = COMPTE_ACTIF
        user.expires_at = _naif(datetime.now(UTC)) - timedelta(days=1)
        db.commit()
        with pytest.raises(AccountBlocked):
            validate_session(db, payload)

    def test_mfa_exigee_si_enrolee(self, db: Session, ctx: dict, monkeypatch):
        monkeypatch.setattr(settings, "mfa_required_privileged", True, raising=False)
        _activer_mfa(db, ctx["user"])
        jeton = create_session(db, ctx["user"])  # mfa_passed=False
        with pytest.raises(MfaRequired):
            validate_session(db, decode_token(jeton))
        jeton_ok = create_session(db, ctx["user"], mfa_passed=True)
        # Privilégié enrôlé + session MFA : plus de MustEnroll.
        valide, _ = validate_session(db, decode_token(jeton_ok))
        assert valide.id == ctx["user"].id

    def test_transition_sans_verrouillage(self, db: Session, ctx: dict, monkeypatch):
        monkeypatch.setattr(settings, "mfa_required_privileged", True, raising=False)
        jeton = create_session(db, ctx["user"])  # privilégié non enrôlé
        with pytest.raises(MustEnrollMfa):
            validate_session(db, decode_token(jeton))

    def test_jeton_attente_mfa(self, db: Session, ctx: dict):
        attente = create_mfa_pending_token(ctx["user"])
        assert validate_mfa_pending(attente) == ctx["user"].id
        # Un jeton d'attente n'ouvre aucun accès métier.
        with pytest.raises(MfaRequired):
            validate_session(db, decode_token(attente))

    def test_revocation_globale_liste_purge(self, db: Session, ctx: dict):
        a = create_session(db, ctx["user"])
        b = create_session(db, ctx["user"])
        assert len(list_active_sessions(db, ctx["user"].id)) == 2
        jti_a = decode_token(a)["jti"]
        assert revoke_all_user_sessions(db, ctx["user"].id, "test", except_jti=jti_a) == 1
        assert len(list_active_sessions(db, ctx["user"].id)) == 1
        ligne = db.get(UserSession, jti_a)
        ligne.absolute_expires_at = _naif(datetime.now(UTC)) - timedelta(seconds=1)
        db.commit()
        assert purge_expired_sessions(db) == 1
        assert list_active_sessions(db, ctx["user"].id) == []
        with pytest.raises(SessionExpired):
            validate_session(db, decode_token(a))


# ---------------------------------------------------------------------------
# Parcours MFA web (enrôlement → vérification → récupération → reset)
# ---------------------------------------------------------------------------
class TestMfaWeb:
    def test_enrolement_qr_confirmation(self, client, db: Session, ctx: dict):
        _connecter(client)
        page = client.get("/mfa/enroler")
        assert page.status_code == 200 and "data:image/png;base64," in page.text
        enrolement = db.get(UserTotp, ctx["user"].id)
        assert enrolement is not None and not enrolement.enabled
        secret = totp_service.decrypt_secret(enrolement.secret_encrypted)
        reponse = client.post(
            "/mfa/enroler/confirmer", data={"code": _code_courant(secret)},
            follow_redirects=False,
        )
        # LAC-IAM-02 §S01 : la session de transition est remplacée par une
        # session `mfa_passed=True` (303 vers l'accueil, plus de boucle 303).
        assert reponse.status_code == 303, reponse.text
        assert reponse.headers["location"].startswith("/")
        db.expire_all()
        enrolement = db.get(UserTotp, ctx["user"].id)
        assert enrolement.enabled and enrolement.last_counter >= 0
        # LAC-IAM-02 §S02 : codes de secours optionnels — aucun n'est créé ici.
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == ctx["user"].id
        ).count() == 0
        assert client.get("/").status_code == 200  # session utilisable

    def test_enrolement_code_invalide(self, client, db: Session, ctx: dict):
        _connecter(client)
        client.get("/mfa/enroler")
        reponse = client.post("/mfa/enroler/confirmer", data={"code": "000000"},
                              follow_redirects=False)
        assert reponse.status_code == 303  # retour avec message d'erreur
        assert not db.get(UserTotp, ctx["user"].id).enabled

    def test_connexion_mfa_bout_en_bout(self, client, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        reponse = client.post(
            "/connexion", data={"email": "admin@test.ma", "password": "MotDePasse123",
                                "next": "/"}, follow_redirects=False,
        )
        assert reponse.status_code == 303 and "/mfa/verifier" in reponse.headers["location"]
        # Pas de session avant le second facteur.
        assert client.cookies.get("compta_session") is None
        assert client.get("/", follow_redirects=False).status_code == 303
        reponse = client.post(
            "/mfa/verifier", data={"code": _code_courant(secret), "next": "/"},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
        assert client.cookies.get("compta_session") is not None
        assert client.get("/").status_code == 200

    def test_rejeu_code_refuse(self, client, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        code = _code_courant(secret)
        client.post("/connexion", data={"email": "admin@test.ma",
                                        "password": "MotDePasse123", "next": "/"})
        assert client.post("/mfa/verifier", data={"code": code, "next": "/"},
                           follow_redirects=False).status_code == 303
        # Nouvelle attente, même pas temporel : rejeu refusé.
        client.cookies.clear()
        client.post("/connexion", data={"email": "admin@test.ma",
                                        "password": "MotDePasse123", "next": "/"})
        reponse = client.post("/mfa/verifier", data={"code": code, "next": "/"})
        assert reponse.status_code == 200 and "invalide" in reponse.text.lower()


    def test_transition_redirige_enrolement(self, client, db: Session, ctx: dict, monkeypatch):
        monkeypatch.setattr(settings, "mfa_required_privileged", True, raising=False)
        _connecter(client)  # superadmin non enrôlé
        reponse = client.get("/", follow_redirects=False)
        assert reponse.status_code == 303
        assert "/mfa/enroler" in reponse.headers["location"]
        assert client.get("/mfa/enroler").status_code == 200  # pas de boucle

    def test_desactivation_reauth(self, client, db: Session, ctx: dict):
        _connecter(client)  # session pleine AVANT enrôlement (sinon MFA requise)
        _activer_mfa(db, ctx["user"])
        reponse = client.post("/mfa/desactiver", data={"password": "MauvaisMotDePasse!"},
                              follow_redirects=False)
        assert reponse.status_code == 303
        assert db.get(UserTotp, ctx["user"].id).enabled  # refusé
        reponse = client.post("/mfa/desactiver", data={"password": "MotDePasse123"},
                              follow_redirects=False)
        assert reponse.status_code == 303
        assert db.get(UserTotp, ctx["user"].id) is None  # supprimé

    def test_sessions_liste_revoquer(self, client, db: Session, ctx: dict):
        _connecter(client)
        autre = create_session(db, ctx["user"], ip="198.51.100.7")
        assert "198.51.100.7" in client.get("/sessions").text
        jti = decode_token(autre)["jti"]
        reponse = client.post(f"/sessions/{jti}/revoquer", follow_redirects=False)
        assert reponse.status_code == 303
        assert len(list_active_sessions(db, ctx["user"].id)) == 1


# ---------------------------------------------------------------------------
# MFA via API (sans contournement)
# ---------------------------------------------------------------------------
class TestMfaApi:
    def test_login_mfa_puis_verify(self, client, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        reponse = client.post("/api/auth/token",
                              data={"username": "admin@test.ma", "password": "MotDePasse123"})
        assert reponse.status_code == 200
        corps = reponse.json()
        assert corps["mfa_required"] is True and corps["access_token"] == ""
        # Le jeton d'attente n'ouvre rien.
        faux = client.get("/api/companies",
                          headers={"Authorization": f"Bearer {corps['mfa_token']}"})
        assert faux.status_code == 401
        reponse = client.post("/api/auth/mfa/verify",
                              json={"mfa_token": corps["mfa_token"],
                                    "code": _code_courant(secret)})
        assert reponse.status_code == 200, reponse.text
        jeton = reponse.json()["access_token"]
        assert client.get("/api/companies",
                          headers={"Authorization": f"Bearer {jeton}"}).status_code == 200

    def test_verify_limite(self, client, db: Session, ctx: dict):
        _activer_mfa(db, ctx["user"])
        mfa = client.post("/api/auth/token",
                          data={"username": "admin@test.ma", "password": "MotDePasse123"}
                          ).json()["mfa_token"]
        for _ in range(10):
            assert client.post("/api/auth/mfa/verify",
                               json={"mfa_token": mfa, "code": "000000"}
                               ).status_code == 401
        assert client.post("/api/auth/mfa/verify",
                           json={"mfa_token": mfa, "code": "000000"}
                           ).status_code == 429

    def test_reset_admin_audite(self, client, db: Session, ctx: dict, auth_headers):
        cible = seed_module.create_user(
            db, "cible@test.ma", "MotDePasse12345!", full_name="Cible",
            roles=("COMPTABLE",), company=ctx["company"],
        )
        db.commit()
        _activer_mfa(db, cible)
        create_session(db, cible)
        reponse = client.post(
            f"/api/auth/users/{cible.id}/mfa/reset", headers=auth_headers,
            json={"motif": "Telephone perdu : controle du support"},
        )
        # LAC-IAM-02 §S03/S04 : la réponse porte l'autorisation à usage unique
        # (le code n'est ni journalisé, ni envoyé par e-mail, ni rejouable).
        assert reponse.status_code == 200, reponse.text
        corps = reponse.json()
        assert corps["user_id"] == cible.id
        assert corps["authorization_code"] and len(corps["authorization_code"]) >= 20
        assert corps["expires_at"]
        assert corps["sessions_revoquees"] == 1
        db.expire_all()
        assert list_active_sessions(db, cible.id) == []
        enrolement = db.get(UserTotp, cible.id)
        assert enrolement is not None and enrolement.enabled is False
        assert pending_authorization(db, cible.id) is not None
        journal = db.execute(
            select(AuditLog).where(
                AuditLog.entity_id == str(cible.id),
                AuditLog.action == "MFA_RESET_BY_ADMIN",
            )
        ).scalars().all()
        trace = journal[0].payload_json or ""
        assert journal and "Telephone perdu" in trace
        # Le code d'autorisation n'est jamais journalisé en clair.
        assert corps["authorization_code"] not in trace


# ---------------------------------------------------------------------------
# CSRF synchroniseur (R-07)
# ---------------------------------------------------------------------------
class TestCsrf:
    def test_post_sans_preuve_refuse(self, client, db: Session, ctx: dict):
        from app.models import ThirdParty
        _connecter(client)
        before = db.query(ThirdParty).count()
        reponse = client.request(
            "POST", "/tiers/nouveau",
            data={"code": "CLT-X", "name": "X", "kind": "client"},
            follow_redirects=False,
        )
        assert reponse.status_code == 403
        assert "CSRF" in reponse.text
        db.expire_all()
        assert db.query(ThirdParty).count() == before

    def test_post_preuve_fausse_refusee(self, client, db: Session, ctx: dict):
        _connecter(client)
        reponse = client.post(
            "/tiers/nouveau",
            data={"code": "CLT-X", "name": "X", "kind": "client",
                  "csrf_token": "0" * 64},
            follow_redirects=False,
        )
        assert reponse.status_code == 403

    def test_post_entete_ok(self, client, db: Session, ctx: dict):
        from app.core.security import decode_token_unverified
        from app.web.deps import SESSION_COOKIE, csrf_token_for_jti

        _connecter(client)
        payload = decode_token_unverified(client.cookies.get(SESSION_COOKIE))
        preuve = csrf_token_for_jti(payload["jti"])
        reponse = client.request(
            "POST", "/tiers/nouveau",
            data={"code": "CLT-H", "name": "H", "kind": "client"},
            headers={"X-CSRF-Token": preuve}, follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text

    def test_deconnexion_get_supprimee(self, client, db: Session, ctx: dict):
        _connecter(client)
        assert client.get("/deconnexion", follow_redirects=False).status_code == 405

    def test_tous_formulaires_post_proteges(self):
        from pathlib import Path

        modeles = Path("app/web/templates")
        oublis: list[str] = []
        for gabarit in sorted(modeles.glob("*.html")):
            lignes = gabarit.read_text(encoding="utf-8").splitlines()
            for i, ligne in enumerate(lignes):
                if "<form" in ligne and 'method="post"' in ligne:
                    # Fin de la balise d'ouverture (possiblement multiligne).
                    j = i
                    while j < len(lignes) and ">" not in lignes[j]:
                        j += 1
                    corps = "\n".join(lignes[i:j + 2])
                    # ... ou champ dans les lignes suivantes avant </form>.
                    k = j + 1
                    while k < len(lignes) and "</form>" not in lignes[k] and k < j + 6:
                        corps += "\n" + lignes[k]
                        k += 1
                    if 'name="csrf_token"' not in corps:
                        oublis.append(f"{gabarit.name}:{i + 1}")
        assert oublis == [], f"formulaires sans CSRF : {oublis}"


# ---------------------------------------------------------------------------
# Limitation persistante (R-04) : compteurs en base, partagés entre workers
# ---------------------------------------------------------------------------
class TestRatePersistant:
    def test_compteurs_en_base(self, client, db: Session, ctx: dict):
        for _ in range(3):
            client.post("/connexion", data={"email": "quiconque@test.ma",
                                            "password": "xxx", "next": "/"})
        lignes = db.query(RateCounter).all()
        cles = {l.key for l in lignes}
        assert "login:account:quiconque@test.ma" in cles
        assert any(c.startswith("login:ip:") for c in cles)

    def test_blocage_relu_depuis_la_base(self, client, db: Session, ctx: dict):
        # 5 échecs via HTTP puis relecture directe en base : le blocage est
        # persisté (partagé entre workers, survit au redémarrage).
        from app.core.rate_limit import LOGIN_ACCOUNT_LIMIT, is_blocked

        for _ in range(5):
            client.post("/connexion", data={"email": "partage@test.ma",
                                            "password": "xxx", "next": "/"})
        bloque, _ = is_blocked(db, "login:account:partage@test.ma", LOGIN_ACCOUNT_LIMIT)
        assert bloque is True
        db.expire_all()  # relecture fraîche : toujours bloqué
        bloque, _ = is_blocked(db, "login:account:partage@test.ma", LOGIN_ACCOUNT_LIMIT)
        assert bloque is True


DEMANDE_FORM = {
    "kind": DEMANDE_KIND_PROSPECT,
    "first_name": "Sara", "last_name": "Prospect",
    "company_name": "Cabinet Test SARL",
    "email": "sara.prospect@example.ma", "phone": "+212600000001",
    "motif_cle": "decouverte", "motif_detail": "Évaluation",
    "consentement": "on", "site_web": "",
}


# ---------------------------------------------------------------------------
# Cycle de vie DEMO : demande → vérification → validation → invitation → reset
# ---------------------------------------------------------------------------
class TestCycleDeVie:
    def test_depot_honeypot_silencieux(self, client):
        reponse = client.post("/demande-acces",
                              data={**DEMANDE_FORM, "site_web": "bot"})
        assert reponse.status_code == 200  # même page, aucune demande créée

    def test_parcours_complet_prospect(self, client, db: Session, ctx: dict, monkeypatch):
        from app.core.config import settings as formation_settings
        monkeypatch.setattr(formation_settings, "public_formation_enabled", True)
        mailer.clear_simulation()
        assert client.get("/demande-acces").status_code == 200
        reponse = client.post("/demande-acces", data=dict(DEMANDE_FORM))
        assert reponse.status_code == 200 and "vérification" in reponse.text
        demande = db.execute(
            select(AccountRequest).where(
                AccountRequest.email == "sara.prospect@example.ma")
        ).scalar_one()
        assert demande.status == "recue"
        assert mailer.SENT_SIMULATION  # e-mail de vérification mis en file + chassé
        # Jeton rejoué depuis le service (seule l'empreinte est stockée).
        _, jeton_verif = parcours.deposer_demande(
            db, kind=DEMANDE_KIND_FORMATION, first_name="B", last_name="B",
            company_name="C", email="b@example.ma", phone=None, motif="x")
        db.commit()
        verifiee = parcours.verifier_email(db, jeton_verif)
        assert verifiee.status == DEMANDE_EN_ATTENTE
        # Idempotence du rejou.
        assert parcours.verifier_email(db, jeton_verif).id == verifiee.id
        # Jeton inconnu refusé.
        with pytest.raises(AccountFlowError):
            parcours.verifier_email(db, "jeton-inconnu")

    def test_validation_invitation_activation(self, client, db: Session, ctx: dict):
        _connecter(client)
        demande, jeton_verif = parcours.deposer_demande(
            db, kind=DEMANDE_KIND_PROSPECT, first_name="Sara", last_name="P",
            company_name="Cab", email="sara.p@example.ma", phone=None, motif="x")
        db.commit()
        parcours.verifier_email(db, jeton_verif)
        db.commit()
        # Rôle administratif refusé par le parcours public.
        with pytest.raises(AccountFlowError):
            parcours.valider_demande(db, demande, roles=["ADMIN"],
                                     company_ids=[ctx["company"].id],
                                     admin_id=ctx["user"].id)
        jeton_invit = parcours.valider_demande(
            db, demande, roles=["LECTEUR"], company_ids=[ctx["company"].id],
            admin_id=ctx["user"].id)
        db.commit()
        assert demande.status == DEMANDE_INVITATION_EMISE
        assert client.get(f"/invitation?token={jeton_invit}").status_code == 200
        reponse = client.post(
            "/invitation",
            data={"token": jeton_invit, "password": "phrase de passe formation longue",
                  "password_confirm": "phrase de passe formation longue",
                  "site_web": ""},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
        user = db.execute(
            select(User).where(User.email == "sara.p@example.ma")).scalar_one()
        assert user.created_via_request_id == demande.id
        assert user.email_verified_at is not None
        assert user.expires_at is not None  # prospect : 7 jours
        assert user.company_ids == {ctx["company"].id}
        # Invitation à usage unique.
        assert client.get(f"/invitation?token={jeton_invit}").status_code == 400
        reponse = client.post(
            "/invitation",
            data={"token": jeton_invit, "password": "autre phrase de passe longue ici",
                  "password_confirm": "autre phrase de passe longue ici",
                  "site_web": ""},
        )
        assert reponse.status_code == 400
        # Le compte activé se connecte.
        client.cookies.clear()
        reponse = client.post(
            "/connexion", data={"email": "sara.p@example.ma",
                                "password": "phrase de passe formation longue",
                                "next": "/"}, follow_redirects=False)
        assert reponse.status_code == 303

    def test_refus_motive_notifie(self, client, db: Session, ctx: dict):
        mailer.clear_simulation()
        _connecter(client)
        demande, jeton = parcours.deposer_demande(
            db, kind=DEMANDE_KIND_PROSPECT, first_name="R", last_name="R",
            company_name="C", email="r@example.ma", phone=None, motif="x")
        db.commit()
        parcours.verifier_email(db, jeton)
        db.commit()
        reponse = client.post(f"/admin/demandes/{demande.id}/refuser",
                              data={"motif": "Dossier incomplet, merci de préciser."},
                              follow_redirects=False)
        assert reponse.status_code == 303
        db.refresh(demande)
        assert demande.status == "refusee"
        assert any(e["kind"] == "refus" for e in mailer.SENT_SIMULATION)

    def test_admin_demandes_reserve(self, client, db: Session, ctx: dict):
        seed_module.create_user(
            db, "lec@test.ma", "MotDePasse12345!", full_name="Lec",
            roles=("LECTEUR",), company=ctx["company"])
        db.commit()
        client.post("/connexion", data={"email": "lec@test.ma",
                                        "password": "MotDePasse12345!", "next": "/"})
        assert client.get("/admin/demandes").status_code == 403

    def test_live_ferme_par_defaut(self, client, db: Session):
        reponse = client.post("/demande-acces",
                              data={**DEMANDE_FORM, "kind": DEMANDE_KIND_LIVE})
        assert reponse.status_code == 404
        with pytest.raises(AccountFlowError):
            parcours.deposer_demande(
                db, kind=DEMANDE_KIND_LIVE, first_name="L", last_name="L",
                company_name="C", email="l@example.ma", phone=None, motif="x")

    def test_live_ouvert_par_drapeau(self, db: Session, monkeypatch):
        monkeypatch.setattr(settings, "live_signup_enabled", True, raising=False)
        demande, _ = parcours.deposer_demande(
            db, kind=DEMANDE_KIND_LIVE, first_name="L", last_name="L",
            company_name="C", email="live@example.ma", phone=None, motif="x")
        assert demande.kind == DEMANDE_KIND_LIVE

    def test_reset_bout_en_bout(self, client, db: Session, ctx: dict):
        from app.models import PasswordResetToken

        mailer.clear_simulation()
        # Adresse inconnue : même réponse (non-énumération).
        reponse = client.post("/mot-de-passe-oublie",
                              data={"email": "inconnu@example.ma", "site_web": ""})
        assert reponse.status_code == 200 and "messagerie" in reponse.text
        assert mailer.SENT_SIMULATION == []
        reponse = client.post("/mot-de-passe-oublie",
                              data={"email": "admin@test.ma", "site_web": ""})
        assert reponse.status_code == 200
        assert any(e["kind"] == "reset" for e in mailer.SENT_SIMULATION)
        ligne = db.execute(
            select(PasswordResetToken).where(
                PasswordResetToken.user_id == ctx["user"].id)
        ).scalar_one()
        assert len(ligne.token_hash) == 64  # seule l'empreinte est stockée
        # Jeton rejoué via service jumeau pour le POST (même construction).
        jeton = parcours.new_token()
        ligne.token_hash = parcours.token_hash(jeton)
        db.commit()
        assert client.get(f"/reinitialiser?token={jeton}").status_code == 200
        _connecter(client)  # session ouverte avant reset
        reponse = client.post(
            "/reinitialiser",
            data={"token": jeton, "password": "nouvelle phrase de passe reset 2026!",
                  "password_confirm": "nouvelle phrase de passe reset 2026!",
                  "site_web": ""},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
        # Sessions révoquées, nouveau mot de passe exigé.
        assert client.get("/", follow_redirects=False).status_code == 303
        client.cookies.clear()
        reponse = client.post(
            "/connexion", data={"email": "admin@test.ma",
                                "password": "nouvelle phrase de passe reset 2026!",
                                "next": "/"}, follow_redirects=False)
        assert reponse.status_code == 303
        # Rejou du lien : refusé.
        assert client.get(f"/reinitialiser?token={jeton}").status_code == 400
        reponse = client.post(
            "/reinitialiser",
            data={"token": jeton, "password": "une autre phrase de passe ici!",
                  "password_confirm": "une autre phrase de passe ici!",
                  "site_web": ""})
        assert reponse.status_code == 400


# ---------------------------------------------------------------------------
# Outbox SMTP (simulation : aucun envoi réel)
# ---------------------------------------------------------------------------
class TestOutbox:
    def test_queue_flush_simulation(self, db: Session):
        mailer.clear_simulation()
        ligne = mailer.queue_email(
            db, to_email="dest@example.ma", subject="Sujet",
            body_text="Bonjour", kind="verification", dedupe_key=" Cle unique 1 ".strip())
        db.commit()
        assert ligne is not None and ligne.status == OUTBOX_PENDING
        # Idempotence anti-doublon.
        assert mailer.queue_email(
            db, to_email="dest@example.ma", subject="Sujet", body_text="x",
            dedupe_key="Cle unique 1") is None
        resultat = mailer.flush_outbox(db)
        assert resultat["sent"] == 1
        assert len(mailer.SENT_SIMULATION) == 1
        db.refresh(ligne)
        assert ligne.status == OUTBOX_SENT and ligne.sent_at is not None

    def test_destinataire_invalide_refuse(self, db: Session):
        with pytest.raises(ValueError):
            mailer.queue_email(db, to_email="pas-un-email", subject="x", body_text="y")

    def test_url_publique_fail_closed(self, monkeypatch):
        monkeypatch.setattr(settings, "mail_simulation", False, raising=False)
        monkeypatch.setattr(settings, "public_base_url", None, raising=False)
        with pytest.raises(RuntimeError):
            mailer.public_url("/x")
        monkeypatch.setattr(settings, "public_base_url", "https://demo.lacompta.ma/",
                             raising=False)
        assert mailer.public_url("verifier-email?token=a") == \
            "https://demo.lacompta.ma/verifier-email?token=a"

    def test_smtp_clair_refuse_hors_boucle(self, monkeypatch):
        monkeypatch.setattr(settings, "mail_simulation", False, raising=False)
        monkeypatch.setattr(settings, "smtp_host", "smtp.lacompta.ma", raising=False)
        monkeypatch.setattr(settings, "smtp_use_tls", False, raising=False)
        monkeypatch.setattr(settings, "smtp_port", 587, raising=False)
        with pytest.raises(RuntimeError, match="fail-closed"):
            mailer._send_smtp("a@b.ma", "s", "t", None)  # aucun réseau touché

    def test_contenus_sans_mot_de_passe(self):
        for objet, texte, html in (
            mail_content.verification_email("S", "tok"),
            mail_content.demande_confirmee("S"),
            mail_content.invitation("S", "tok", "Lecteur"),
            mail_content.demande_refusee("S", "motif explicatif"),
            mail_content.reinitialisation("S", "tok"),
            mail_content.changement_sensible("S", "détail"),
            mail_content.expiration("S", "01/01/2027"),
            mail_content.alerte_securite("S", "détail"),
        ):
            assert objet and texte and html
            assert "LACOMPTA" in objet
            assert "mot de passe :" not in texte.lower().replace("votre mot de passe", "")

    def test_volume_plafonne(self, db: Session, monkeypatch):
        mailer.clear_simulation()
        monkeypatch.setattr(settings, "mail_max_per_hour", 1, raising=False)
        mailer.queue_email(db, to_email="d0@example.ma", subject="s", body_text="t")
        db.commit()
        assert mailer.flush_outbox(db)["sent"] == 1
        mailer.queue_email(db, to_email="d1@example.ma", subject="s", body_text="t")
        db.commit()
        resultat = mailer.flush_outbox(db)  # quota horaire atteint : différé
        assert resultat["sent"] == 0 and resultat["pending"] == 1


# ---------------------------------------------------------------------------
# Administration des comptes (§6C)
# ---------------------------------------------------------------------------
class TestAdminComptes:
    def _cible(self, db: Session, ctx: dict) -> User:
        cible = seed_module.create_user(
            db, "cible2@test.ma", "MotDePasse12345!", full_name="Cible",
            roles=("COMPTABLE",), company=ctx["company"])
        db.commit()
        return cible

    def _session_cycle(self, client, db, ctx):
        from app.web.deps import SESSION_COOKIE
        secret = _activer_mfa(db, ctx["user"])
        client.cookies.set(SESSION_COOKIE, create_session(db, ctx["user"], mfa_passed=True))
        return secret

    @staticmethod
    def _preuve_cycle(secret, offset=0):
        return {"reauth_password": "MotDePasse123", "reauth_code": totp_service.code_at(secret, totp_service.current_counter() + offset)}

    def test_suspendre_activer(self, client, db: Session, ctx: dict, monkeypatch):
        cible = self._cible(db, ctx)
        create_session(db, cible)
        secret = self._session_cycle(client, db, ctx)
        # Freeze TOTP clock for a deterministic pair of distinct valid counters.
        import time
        horloge = time.time()
        monkeypatch.setattr(totp_service, "time", type("Clock", (), {"time": staticmethod(lambda: horloge)}))
        reponse = client.post(f"/parametres/utilisateurs/{cible.id}/suspendre",
                              data=self._preuve_cycle(secret, -1), follow_redirects=False)
        assert reponse.status_code == 303
        db.refresh(cible)
        assert cible.status == "suspendu"
        assert list_active_sessions(db, cible.id) == []
        # Connexion refusée.
        reponse = client.post(
            "/connexion", data={"email": "cible2@test.ma",
                                "password": "MotDePasse12345!", "next": "/"},
            follow_redirects=False)
        assert reponse.status_code == 200  # page login + message, pas de session
        reponse = client.post(f"/parametres/utilisateurs/{cible.id}/activer",
                              data=self._preuve_cycle(secret), follow_redirects=False)
        assert reponse.status_code == 303
        db.refresh(cible)
        assert cible.status == COMPTE_ACTIF

    def test_prolonger(self, client, db: Session, ctx: dict):
        cible = self._cible(db, ctx)
        secret = self._session_cycle(client, db, ctx)
        # New contract: prolongation applies only to a finite, future deadline.
        initial = _naif(datetime.now(UTC)) + timedelta(days=10)
        cible.expires_at = initial
        db.commit()
        reponse = client.post(f"/parametres/utilisateurs/{cible.id}/prolonger",
                              data={**self._preuve_cycle(secret), "jours": "45"}, follow_redirects=False)
        assert reponse.status_code == 303
        db.refresh(cible)
        assert cible.expires_at == initial + timedelta(days=45) and cible.status == COMPTE_ACTIF

    def test_revoquer_sessions(self, client, db: Session, ctx: dict):
        cible = self._cible(db, ctx)
        create_session(db, cible)
        create_session(db, cible)
        secret = self._session_cycle(client, db, ctx)
        reponse = client.post(f"/parametres/utilisateurs/{cible.id}/revoquer-sessions",
                              data=self._preuve_cycle(secret), follow_redirects=False)
        assert reponse.status_code == 303
        assert list_active_sessions(db, cible.id) == []

    def test_reset_mfa_reauth(self, client, db: Session, ctx: dict):
        cible = self._cible(db, ctx)
        _activer_mfa(db, cible)
        db.add(RecoveryCode(user_id=cible.id, code_hash="empreinte-de-test"))
        create_session(db, cible)
        db.commit()
        _connecter(client)
        url = f"/parametres/utilisateurs/{cible.id}/reinitialiser-mfa"
        motif = "Telephone perdu, identite verifiee par le support"
        # Mot de passe erroné : refusé, second facteur intact.
        reponse = client.post(
            url, data={"reauth_password": "MauvaisMotDePasse!", "motif": motif},
            follow_redirects=False,
        )
        assert reponse.status_code == 303
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled
        # Motif absent / trop court : refusé (traçabilité exigée).
        reponse = client.post(
            url, data={"reauth_password": "MotDePasse123", "motif": "court"},
            follow_redirects=False,
        )
        assert reponse.status_code == 303
        db.expire_all()
        assert db.get(UserTotp, cible.id).enabled
        # Succès : autorisation de ré-enrôlement affichée une seule fois.
        reponse = client.post(
            url, data={"reauth_password": "MotDePasse123", "motif": motif},
            follow_redirects=False,
        )
        assert reponse.status_code == 200, reponse.text
        assert "hors bande" in reponse.text and motif in reponse.text
        assert "no-store" in reponse.headers["cache-control"]
        db.expire_all()
        enrolement = db.get(UserTotp, cible.id)
        assert enrolement is not None and enrolement.enabled is False
        assert pending_authorization(db, cible.id) is not None
        assert list_active_sessions(db, cible.id) == []
        assert db.query(RecoveryCode).filter(
            RecoveryCode.user_id == cible.id
        ).count() == 0

    def test_attribution_admin_reauth(self, client, db: Session, ctx: dict):
        _connecter(client)
        reponse = client.post(
            "/parametres/utilisateurs",
            data={"email": "a2@test.ma", "full_name": "A2",
                  "password": "phrase de passe administrateur longue",
                  "roles": "ADMIN", "reauth_password": ""},
            follow_redirects=False)
        assert reponse.status_code == 303
        assert db.execute(select(User).where(User.email == "a2@test.ma")
                          ).scalar_one_or_none() is None  # refusé
        reponse = client.post(
            "/parametres/utilisateurs",
            data={"email": "a2@test.ma", "full_name": "A2",
                  "password": "phrase de passe administrateur longue",
                  "roles": "ADMIN", "reauth_password": "MotDePasse123"},
            follow_redirects=False)
        assert reponse.status_code == 303
        assert db.execute(select(User).where(User.email == "a2@test.ma")
                          ).scalar_one_or_none() is not None

    def test_action_sur_soi_refusee(self, client, db: Session, ctx: dict):
        secret = self._session_cycle(client, db, ctx)
        reponse = client.post(f"/parametres/utilisateurs/{ctx['user'].id}/suspendre",
                              data=self._preuve_cycle(secret), follow_redirects=False)
        assert reponse.status_code == 303
        db.refresh(ctx["user"])
        assert (ctx["user"].status or COMPTE_ACTIF) == COMPTE_ACTIF


# ---------------------------------------------------------------------------
# Isolation stricte des organisations en exposition (E)
# ---------------------------------------------------------------------------
class TestIsolationExposition:
    def test_sans_affectation_refuse_en_demo(self, client, db: Session, ctx: dict,
                                             monkeypatch):
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        assert settings.is_demo is True
        # Utilisateur ordinaire SANS affectation (créé via API, sans dossier).
        _connecter(client)
        reponse = client.post(
            "/api/auth/users",
            json={"email": "sansaffect@test.ma",
                  "password": "phrase de passe dossier isole ici",
                  "full_name": "Sans", "roles": ["COMPTABLE"]},
            headers={"Authorization": f"Bearer {self._jeton(client)}"})
        assert reponse.status_code == 201, reponse.text
        client.cookies.clear()
        client.post("/connexion", data={"email": "sansaffect@test.ma",
                                        "password": "phrase de passe dossier isole ici",
                                        "next": "/"})
        # WORKSPACE-04 : l’identité reste accessible sans aucun accès métier.
        page = client.get("/", follow_redirects=False)
        assert page.status_code == 200
        assert "Mon espace" in page.text
        assert "Aucun dossier comptable accessible" in page.text
        assert 'id="personal-menu"' in page.text
        assert 'href="/etats/balance"' not in page.text
        assert ctx["company"].name not in page.text
        for path in ("/tiers", "/etats/balance", "/parametres/espaces"):
            assert client.get(path, follow_redirects=False).status_code == 403
        jeton = self._jeton(client, "sansaffect@test.ma",
                            "phrase de passe dossier isole ici")
        reponse = client.get("/api/invoices",
                             headers={"Authorization": f"Bearer {jeton}"})
        assert reponse.status_code == 403
        assert client.get("/api/companies",
                          headers={"Authorization": f"Bearer {jeton}"}).json() == []

    def test_repli_dev_interdit_sans_affectation(self, client, db: Session, ctx: dict):
        # WORKSPACE : refus sans affectation, même en développement.
        _connecter(client)
        jeton = self._jeton(client)
        reponse = client.post(
            "/api/auth/users",
            json={"email": "legacy@test.ma", "password": "phrase de passe historique ici",
                  "full_name": "Legacy", "roles": ["COMPTABLE"]},
            headers={"Authorization": f"Bearer {jeton}"})
        assert reponse.status_code == 201
        jeton2 = self._jeton(client, "legacy@test.ma", "phrase de passe historique ici")
        assert client.get("/api/invoices",
                          headers={"Authorization": f"Bearer {jeton2}"}).status_code == 403

    @staticmethod
    def _jeton(client, email="admin@test.ma", password="MotDePasse123") -> str:
        reponse = client.post("/api/auth/token",
                              data={"username": email, "password": password})
        assert reponse.status_code == 200, reponse.text
        return reponse.json()["access_token"]


# ---------------------------------------------------------------------------
# Migration IAM : cycle complet sur copie isolée (upgrade/downgrade/upgrade)
# ---------------------------------------------------------------------------
class TestMigrationIam:
    # Revision portant le schema IAM : cible **explicite** des upgrades, afin que
    # ce test reste valable quand des migrations posterieures s'ajoutent a `head`
    # (un `downgrade -1` depuis `head` ne revient plus forcement sur l'IAM).
    REVISION_IAM = "e4f1a2b3c5d6"

    def test_cycle_upgrade_downgrade(self, tmp_path, monkeypatch):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, inspect, text

        # env.py relit l'URL depuis `settings` : la rediriger vers la copie
        # isolée (ne JAMAIS viser la base dev locale).
        cible = tmp_path / "mig_iam.db"
        url_tmp = f"sqlite:///{cible.as_posix()}"
        monkeypatch.setattr(settings, "database_url", url_tmp, raising=False)
        monkeypatch.setattr(settings, "migration_database_url", None, raising=False)
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url_tmp)
        command.upgrade(cfg, self.REVISION_IAM)
        noms = set(inspect(create_engine(f"sqlite:///{cible.as_posix()}")).get_table_names())
        for table in ("user_sessions", "user_totp", "recovery_codes",
                      "password_reset_tokens", "rate_counters", "account_requests",
                      "email_outbox"):
            assert table in noms, table
        colonnes = {c["name"] for c in inspect(
            create_engine(f"sqlite:///{cible.as_posix()}")).get_columns("users")}
        assert {"status", "expires_at", "email_verified_at",
                "created_via_request_id", "password_changed_at"} <= colonnes
        # Donnée témoin préservée par le rollback.
        moteur = create_engine(f"sqlite:///{cible.as_posix()}")
        with moteur.begin() as cx:
            cx.execute(text("INSERT INTO users (email, full_name, password_hash, "
                            "is_active, is_superadmin, status) VALUES "
                            "('t@t.ma', 'T', 'x', 1, 0, 'actif')"))
        command.downgrade(cfg, "-1")
        noms2 = set(inspect(create_engine(f"sqlite:///{cible.as_posix()}")).get_table_names())
        assert "user_sessions" not in noms2
        with moteur.begin() as cx:
            assert cx.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1
        command.upgrade(cfg, self.REVISION_IAM)
        noms3 = set(inspect(create_engine(f"sqlite:///{cible.as_posix()}")).get_table_names())
        assert "user_sessions" in noms3
