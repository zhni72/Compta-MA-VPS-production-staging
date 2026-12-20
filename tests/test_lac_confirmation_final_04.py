"""LAC-DEMO-FINAL-04 — politique de confirmation IAM v1.0 (une seule source serveur).

Preuves couvertes :

- la matrice unique ``POLICY`` (``ordinary`` / ``confirm`` / ``reinforced``) et
  le refus prudent d'une clé d'action inconnue ;
- le ticket de confirmation de session : émission prouvée (mot de passe + TOTP),
  durée de 5 minutes, lié au ``jti``, à l'identité et au périmètre, jamais
  prolongé, effacé à la déconnexion, invalide après révocation de session ;
- une opération « renforcée » n'accepte aucun ticket, même valide ;
- aucun contournement de la MFA : la dégradation « mot de passe seul » reste
  limitée à ``compte.reinitialiser_mfa`` pour un acteur sans second facteur.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import unquote_plus

import pytest
from sqlalchemy.orm import Session
from starlette.requests import Request
from starlette.responses import Response

from app.db import seed as seed_module
from app.models import User, UserTotp
from app.services import totp as totp_service
from app.services.sessions import create_session, revoke_all_user_sessions
from app.web import confirmation
from app.web.deps import (
    CONFIRMATION_COOKIE,
    SESSION_COOKIE,
    NotAuthorized,
    WorkspaceConfirmationRequired,
)

pytestmark = pytest.mark.usefixtures("ctx")

UTC = timezone.utc
MOT_DE_PASSE = "MotDePasse123"
MOT_DE_PASSE_CIBLE = "MotDePasse12345!"


def _naif(moment: datetime) -> datetime:
    return moment.replace(tzinfo=None)


def _activer_mfa(db: Session, user: User) -> bytes:
    secret = totp_service.generate_secret()
    db.add(UserTotp(
        user_id=user.id, secret_encrypted=totp_service.encrypt_secret(secret),
        enabled=True, enrolled_at=_naif(datetime.now(UTC)),
        confirmed_at=_naif(datetime.now(UTC)), last_counter=-1,
    ))
    db.commit()
    return secret


def _code(secret: bytes, offset: int = 0) -> str:
    return totp_service.code_at(secret, totp_service.current_counter() + offset)


def _requete(**cookies: str) -> Request:
    entete = "; ".join(f"{nom}={valeur}" for nom, valeur in cookies.items() if valeur)
    return Request({
        "type": "http", "method": "GET", "path": "/", "root_path": "",
        "http_version": "1.1", "scheme": "http", "query_string": b"",
        "headers": [(b"cookie", entete.encode("utf-8"))],
        "server": ("test", 80),
    })


def _cible(db: Session, ctx: dict) -> User:
    cible = seed_module.create_user(
        db, "cible4@test.ma", MOT_DE_PASSE_CIBLE, full_name="Cible Quatre",
        roles=("COMPTABLE",), company=ctx["company"],
    )
    db.commit()
    return cible


def _ticket(db: Session, user: User, scope: str = confirmation.SCOPE_COMPTES):
    """Émet un ticket comme le ferait la route, sans passer par HTTP.

    Renvoie ``(jeton_session, valeur_cookie, echeance)``.
    """
    jeton = create_session(db, user, mfa_passed=True)
    requete = _requete(**{SESSION_COOKIE: jeton})
    reponse = Response()
    echeance = confirmation.issue(reponse, requete, db, user, scope)
    entete = reponse.headers["set-cookie"]
    valeur = entete.split(";")[0].split("=", 1)[1]
    return jeton, valeur, echeance.replace(microsecond=0)


def _session_pleine(client, db: Session, user: User) -> bytes:
    """Session MFA active + second facteur enrôlé pour l'acteur admin."""
    secret = _activer_mfa(db, user)
    client.cookies.set(SESSION_COOKIE, create_session(db, user, mfa_passed=True))
    return secret


def _jti(jeton: str) -> str:
    from app.core.security import decode_token
    return str(decode_token(jeton)["jti"])


# ---------------------------------------------------------------------------
# Matrice unique : niveaux, périmètres, refus prudent
# ---------------------------------------------------------------------------
class TestMatrice:
    def test_niveaux_et_perimetres(self):
        niveaux = {action.level for action in confirmation.POLICY.values()}
        assert niveaux == {confirmation.CONFIRM, confirmation.REINFORCED}
        perimetres = {action.scope for action in confirmation.POLICY.values()}
        assert perimetres <= {
            confirmation.SCOPE_COMPTES, confirmation.SCOPE_MFA,
            confirmation.SCOPE_ESPACES, confirmation.SCOPE_FORMATION,
        }
        for action, definition in confirmation.POLICY.items():
            assert definition.label, action
            assert definition.proof in {
                confirmation.PROOF_PASSWORD, confirmation.PROOF_PASSWORD_TOTP,
            }, action

    def test_actions_cles(self):
        assert confirmation.level("compte.suspendre") == confirmation.CONFIRM
        assert confirmation.level("compte.creer_admin") == confirmation.CONFIRM
        assert confirmation.level("compte.reinitialiser_mfa") == confirmation.REINFORCED
        assert confirmation.level("espace.operation_sensible") == confirmation.REINFORCED
        assert confirmation.level("formation.acces_formateur") == confirmation.REINFORCED
        assert "compte.consulter" in confirmation.ORDINARY_ACTIONS

    def test_cle_inconnue_refusee(self, db: Session, ctx: dict):
        with pytest.raises(NotAuthorized):
            confirmation.policy("compte.inexistante")
        with pytest.raises(NotAuthorized):
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.inexistante", MOT_DE_PASSE, "000000"
            )

    def test_ordinaire_sans_preuve(self, db: Session, ctx: dict):
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.consulter"
        ) == confirmation.ORDINARY


# ---------------------------------------------------------------------------
# Preuve fraîche : absente, erronée, acceptée, dégradation documentée
# ---------------------------------------------------------------------------
class TestPreuve:
    def test_confirm_sans_preuve_refusee(self, db: Session, ctx: dict):
        with pytest.raises(WorkspaceConfirmationRequired) as exc:
            confirmation.require_confirmation(db, None, ctx["user"], "compte.suspendre")
        assert str(exc.value) == confirmation.MESSAGE_PREUVE_MANQUANTE

    def test_confirm_preuve_incomplete_refusee(self, db: Session, ctx: dict):
        _activer_mfa(db, ctx["user"])
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.suspendre", MOT_DE_PASSE, ""
            )

    def test_confirm_mauvaise_preuve_refusee(self, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        with pytest.raises(WorkspaceConfirmationRequired) as exc:
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.suspendre", "MauvaisMotDePasse!", _code(secret)
            )
        assert str(exc.value) == confirmation.MESSAGE_PREUVE_REFUSEE

    def test_confirm_preuve_fraiche_acceptee(self, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.suspendre", MOT_DE_PASSE, _code(secret)
        ) == "proof"

    def test_code_totp_non_rejouable(self, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        code = _code(secret)
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.suspendre", MOT_DE_PASSE, code
        ) == "proof"
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.suspendre", MOT_DE_PASSE, code
            )

    def test_creation_admin_mot_de_passe_seul(self, db: Session, ctx: dict):
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.creer_admin", MOT_DE_PASSE
        ) == "proof"
        with pytest.raises(WorkspaceConfirmationRequired) as exc:
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.creer_admin", "MauvaisMotDePasse!"
            )
        assert "mot de passe de l’administrateur" in str(exc.value)

    def test_reinitialisation_mfa_degrade_sans_facteur(self, db: Session, ctx: dict):
        assert confirmation.facteur_actif(db, ctx["user"]) is False
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.reinitialiser_mfa", MOT_DE_PASSE
        ) == "proof"

    def test_reinitialisation_mfa_exige_totp_si_facteur(self, db: Session, ctx: dict):
        secret = _activer_mfa(db, ctx["user"])
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(
                db, None, ctx["user"], "compte.reinitialiser_mfa", MOT_DE_PASSE, ""
            )
        assert confirmation.require_confirmation(
            db, None, ctx["user"], "compte.reinitialiser_mfa", MOT_DE_PASSE, _code(secret)
        ) == "proof"


# ---------------------------------------------------------------------------
# Le ticket n'ouvre jamais une opération renforcée
# ---------------------------------------------------------------------------
class TestRenforce:
    def test_operation_renforcee_refuse_un_ticket_valide(self, db: Session, ctx: dict):
        jeton, valeur, echeance = _ticket(db, ctx["user"], confirmation.SCOPE_ESPACES)
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        # Le ticket est bien valide pour son périmètre…
        assert confirmation.active_until(requete, db, ctx["user"], "espaces") == echeance
        # …et pourtant l'opération renforcée exige une preuve fraîche.
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(
                db, requete, ctx["user"], "espace.operation_sensible"
            )

    def test_reinitialisation_mfa_refuse_un_ticket_valide(self, db: Session, ctx: dict):
        _activer_mfa(db, ctx["user"])
        jeton, valeur, _ = _ticket(db, ctx["user"], confirmation.SCOPE_MFA)
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "mfa") is not None
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(
                db, requete, ctx["user"], "compte.reinitialiser_mfa"
            )


# ---------------------------------------------------------------------------
# Ticket de confirmation de session : portée, durée, révocation
# ---------------------------------------------------------------------------
class TestTicket:
    def test_ticket_accepte_pour_son_perimetre(self, db: Session, ctx: dict):
        jeton, valeur, echeance = _ticket(db, ctx["user"])
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") == echeance
        assert confirmation.require_confirmation(
            db, requete, ctx["user"], "compte.suspendre"
        ) == confirmation.CONFIRM

    def test_ticket_borne_a_cinq_minutes(self, db: Session, ctx: dict):
        _, _, echeance = _ticket(db, ctx["user"])
        maintenant = confirmation._utcnow()
        assert echeance <= maintenant + timedelta(seconds=confirmation.TTL_SECONDS)
        assert echeance > maintenant + timedelta(seconds=confirmation.TTL_SECONDS - 5)

    def test_ticket_hors_perimetre_ignore(self, db: Session, ctx: dict):
        jeton, valeur, _ = _ticket(db, ctx["user"], confirmation.SCOPE_COMPTES)
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "mfa") is None

    def test_ticket_d_une_autre_identite_ignore(self, db: Session, ctx: dict):
        cible = _cible(db, ctx)
        jeton, valeur, _ = _ticket(db, ctx["user"])
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, cible, "comptes") is None

    def test_ticket_d_une_autre_session_ignore(self, db: Session, ctx: dict):
        _, valeur, _ = _ticket(db, ctx["user"])
        autre_jeton = create_session(db, ctx["user"], mfa_passed=True)
        requete = _requete(**{SESSION_COOKIE: autre_jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is None

    def test_ticket_non_prolonge_par_falsification(self, db: Session, ctx: dict):
        jeton, valeur, _ = _ticket(db, ctx["user"])
        stamp, perimetre, signature = valeur.split(".")
        prolonge = f"{int(stamp) + 600}.{perimetre}.{signature}"
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: prolonge})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is None

    def test_ticket_expire_ignore(self, db: Session, ctx: dict):
        jeton, _, _ = _ticket(db, ctx["user"])
        expire = confirmation._epoch(confirmation._utcnow() - timedelta(seconds=5))
        perime = "{}.{}.{}".format(
            expire, "comptes",
            confirmation._signature(_jti(jeton), ctx["user"].id, expire, "comptes"),
        )
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: perime})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is None

    def test_ticket_invalide_apres_revocation(self, db: Session, ctx: dict):
        jeton, valeur, _ = _ticket(db, ctx["user"])
        requete = _requete(**{SESSION_COOKIE: jeton, CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is not None
        revoke_all_user_sessions(db, ctx["user"].id, "recette")
        db.commit()
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is None

    def test_ticket_sans_session_refuse(self, db: Session, ctx: dict):
        _, valeur, _ = _ticket(db, ctx["user"])
        requete = _requete(**{CONFIRMATION_COOKIE: valeur})
        assert confirmation.active_until(requete, db, ctx["user"], "comptes") is None


# ---------------------------------------------------------------------------
# Parcours web : émission, non-renouvellement, déconnexion
# ---------------------------------------------------------------------------
class TestParcoursWeb:
    def test_emission_puis_operation_sans_ressaisie(self, client, db: Session, ctx: dict):
        cible = _cible(db, ctx)
        secret = _session_pleine(client, db, ctx["user"])
        reponse = client.post(
            "/parametres/confirmation",
            data={"reconfirm_password": MOT_DE_PASSE, "reconfirm_code": _code(secret)},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
        assert CONFIRMATION_COOKIE in client.cookies

        # L'opération de niveau « confirm » passe avec le seul ticket.
        reponse = client.post(
            f"/parametres/utilisateurs/{cible.id}/suspendre", data={}, follow_redirects=False
        )
        assert reponse.status_code == 303, reponse.text
        db.refresh(cible)
        assert cible.status == "suspendu"

    def test_operation_sans_preuve_refusee(self, client, db: Session, ctx: dict):
        cible = _cible(db, ctx)
        _session_pleine(client, db, ctx["user"])
        reponse = client.post(
            f"/parametres/utilisateurs/{cible.id}/suspendre", data={}, follow_redirects=False
        )
        assert reponse.status_code == 403, reponse.text
        assert confirmation.MESSAGE_PREUVE_MANQUANTE in reponse.text
        db.refresh(cible)
        assert cible.status != "suspendu"

    def test_confirmation_non_prolongee(self, client, db: Session, ctx: dict):
        secret = _session_pleine(client, db, ctx["user"])
        client.post(
            "/parametres/confirmation",
            data={"reconfirm_password": MOT_DE_PASSE, "reconfirm_code": _code(secret)},
            follow_redirects=False,
        )
        avant = client.cookies.get(CONFIRMATION_COOKIE)
        assert avant
        reponse = client.post(
            "/parametres/confirmation",
            data={"reconfirm_password": MOT_DE_PASSE, "reconfirm_code": _code(secret)},
            follow_redirects=False,
        )
        assert reponse.status_code == 303
        assert "déjà active" in unquote_plus(reponse.headers["location"])
        assert client.cookies.get(CONFIRMATION_COOKIE) == avant

    def test_emission_refusee_sans_preuve(self, client, db: Session, ctx: dict):
        _session_pleine(client, db, ctx["user"])
        reponse = client.post("/parametres/confirmation", data={}, follow_redirects=False)
        assert reponse.status_code == 403, reponse.text
        assert CONFIRMATION_COOKIE not in client.cookies

    def test_deconnexion_efface_le_ticket(self, client, db: Session, ctx: dict):
        secret = _session_pleine(client, db, ctx["user"])
        client.post(
            "/parametres/confirmation",
            data={"reconfirm_password": MOT_DE_PASSE, "reconfirm_code": _code(secret)},
            follow_redirects=False,
        )
        assert CONFIRMATION_COOKIE in client.cookies
        reponse = client.post("/deconnexion", data={}, follow_redirects=False)
        assert reponse.status_code == 303
        assert CONFIRMATION_COOKIE not in client.cookies

    def test_connexion_efface_un_ticket_orphelin(self, client, db: Session, ctx: dict):
        cible = _cible(db, ctx)
        client.cookies.set(CONFIRMATION_COOKIE, "0.comptes.signature-orpheline", domain="testserver.local")
        reponse = client.post(
            "/connexion",
            data={"email": cible.email, "password": MOT_DE_PASSE_CIBLE, "next": "/"},
            follow_redirects=False,
        )
        assert reponse.status_code == 303, reponse.text
        assert CONFIRMATION_COOKIE not in client.cookies


# FINAL-04-R1: production DEMO markers in isolated DB only. No legacy assertions altered.
class TestDemoPolicyR1:
    @pytest.fixture(autouse=True)
    def strict_demo(self, monkeypatch):
        from app.core.config import settings
        monkeypatch.setenv("LACOMPTA_ENV", "demo")
        monkeypatch.setenv("DEMO_INSTANCE_ID", "lacompta-demo")
        monkeypatch.setattr(settings, "mfa_required_all", True)

    def test_admin_grant_rejects_account_ticket_requires_fresh_totp(self, db, ctx):
        user = ctx["user"]
        secret = _activer_mfa(db, user)
        token, ticket, _ = _ticket(db, user)
        req = _requete(**{SESSION_COOKIE: token, CONFIRMATION_COOKIE: ticket})
        assert confirmation.level("compte.creer_admin") == confirmation.REINFORCED
        with pytest.raises(WorkspaceConfirmationRequired):
            confirmation.require_confirmation(db, req, user, "compte.creer_admin", MOT_DE_PASSE)
        assert confirmation.require_confirmation(db, req, user, "compte.creer_admin", MOT_DE_PASSE, _code(secret)) == "proof"

    def test_reset_refuses_actor_without_factor(self, db, ctx):
        user = ctx["user"]
        token = create_session(db, user, mfa_passed=True)
        req = _requete(**{SESSION_COOKIE: token})
        with pytest.raises(NotAuthorized):
            confirmation.require_confirmation(db, req, user, "compte.reinitialiser_mfa", MOT_DE_PASSE)

    def test_ticket_idle_session_refused(self, db, ctx):
        from app.models import UserSession
        from app.core.config import settings
        user = ctx["user"]
        _activer_mfa(db, user)
        token, ticket, _ = _ticket(db, user)
        row = db.get(UserSession, _jti(token))
        row.last_seen_at = confirmation._utcnow() - timedelta(minutes=settings.privileged_idle_minutes+1)
        db.commit()
        req = _requete(**{SESSION_COOKIE: token, CONFIRMATION_COOKIE: ticket})
        assert confirmation.active_until(req, db, user) is None

    def test_ordinary_deadline_uses_session_no_second_prompt(self, client, db, ctx):
        from datetime import date
        cible = _cible(db, ctx)
        _session_pleine(client, db, ctx["user"])
        echeance = date.today() + timedelta(days=10)
        r = client.post(f"/parametres/utilisateurs/{cible.id}/echeance",
                        data={"echeance":echeance.isoformat()}, follow_redirects=False)
        assert r.status_code == 303, r.text
        db.refresh(cible)
        assert cible.expires_at and cible.expires_at.date() == echeance

    def test_deadline_ordinary_requires_active_demo_session(self, db, ctx):
        with pytest.raises(NotAuthorized):
            confirmation.require_confirmation(db, None, ctx["user"], "compte.echeance_ordinaire")
