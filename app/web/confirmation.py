"""Politique de confirmation IAM v1.0 (LAC-DEMO-FINAL-04).

Un seul endroit, cote serveur, decide de la preuve exigee pour chaque action
sensible. Trois niveaux, du moins au plus exigeant :

- ``ordinary``   : la session MFA active et les droits effectifs suffisent ;
- ``confirm``    : preuve fraiche (mot de passe + code TOTP) OU confirmation de
  session liee au ``jti`` courant, bornee a 5 minutes et NON renouvelable sans
  nouvelle preuve ;
- ``reinforced`` : preuve fraiche a chaque operation ; aucun ticket accepte.

La confirmation de session est un cookie signe ``HMAC(SECRET, ...)`` lie au
``jti`` de la session, a l'identite et au perimetre (``scope``). Elle ne
survit ni a la deconnexion, ni a une revocation de session, ni a un changement
de compte, et son echeance ne peut jamais depasser 5 minutes. Aucune table
supplementaire n'est creee : pas de migration de schema.

Les primitives cryptographiques existantes (mot de passe Argon2id, TOTP non
rejoue, limitation de debit) restent la seule source de verite : ce module ne
fait que decider *quelle* preuve est demandee et *quel* message sur est renvoye.
"""
from __future__ import annotations

import calendar
import hashlib
import hmac
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from fastapi import Request, Response
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import decode_token, verify_password
from app.models import User, UserSession
from app.web.deps import (
    CONFIRMATION_COOKIE,
    SESSION_COOKIE,
    NotAuthorized,
    WorkspaceConfirmationRequired,
)

COOKIE = CONFIRMATION_COOKIE
TTL_SECONDS = 300  # 5 minutes : jamais renouvelable automatiquement.

# Niveaux de preuve.
ORDINARY = "ordinary"
CONFIRM = "confirm"
REINFORCED = "reinforced"

# Modes de preuve.
PROOF_NONE = "none"
PROOF_PASSWORD = "password"
PROOF_PASSWORD_TOTP = "password_totp"

# Perimetres : une confirmation de session ne vaut que pour son perimetre.
SCOPE_COMPTES = "comptes"
SCOPE_MFA = "mfa"
SCOPE_ESPACES = "espaces"
SCOPE_FORMATION = "formation"

MESSAGE_PREUVE_MANQUANTE = (
    "Confirmez votre identité avec votre mot de passe et un code TOTP pour cette opération sensible."
)
MESSAGE_PREUVE_REFUSEE = (
    "Confirmation refusée : vérifiez votre mot de passe et utilisez un nouveau code TOTP. "
    "Réessayez ultérieurement si le nombre de tentatives est dépassé."
)


@dataclass(frozen=True)
class Action:
    """Definition d'une action sensible : niveau, preuve, perimetre, libelle.

    ``password_only_without_factor`` : degradation documentee pour l'acteur qui
    n'a pas de second facteur actif (le mot de passe re-fourni reste la seule
    preuve disponible). Vrai uniquement pour la reinitialisation MFA administree.
    """

    level: str
    proof: str
    scope: str
    label: str
    hint: str = ""
    password_only_without_factor: bool = False


def _a(level, proof, scope, label, hint="", password_only_without_factor=False):
    return Action(
        level=level, proof=proof, scope=scope, label=label, hint=hint,
        password_only_without_factor=password_only_without_factor,
    )


# ---------------------------------------------------------------------------
# Matrice de reference : une ligne par action, lue par les routes ET les ecrans.
# ---------------------------------------------------------------------------
POLICY: dict[str, Action] = {
    # Cycle de vie des comptes (ADMIN plateforme) : niveau "confirm".
    "compte.confirmation_session": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES,
        "Confirmation de session administrateur",
        "Ouvre une fenêtre de 5 minutes pour les opérations de niveau confirmation.",
    ),
    "compte.modifier_profil": _a(ORDINARY, PROOF_PASSWORD_TOTP, SCOPE_COMPTES,
        "Modifier le nom affiché", "Session MFA active requise."),
    "compte.reinitialiser_mot_de_passe": _a(CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES,
        "Envoyer un lien de récupération", "Mot de passe choisi par le titulaire."),
    "compte.suspendre": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Suspendre le compte",
        "La suspension ferme toutes les sessions du compte.",
    ),
    "compte.activer": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Réactiver le compte",
        "Seul un compte suspendu, non expiré et éligible peut être réactivé ici.",
    ),
    "compte.expirer": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Expirer le compte",
        "L’échéance est portée à maintenant ; le statut devient expiré.",
    ),
    "compte.prolonger": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Prolonger l’échéance",
        "Réservé aux comptes actifs disposant d’une échéance future.",
    ),
    "compte.echeance": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Définir une échéance",
        "Date UTC dans les 365 prochains jours ; le statut reste inchangé.",
    ),
    "compte.revoquer_sessions": _a(
        CONFIRM, PROOF_PASSWORD_TOTP, SCOPE_COMPTES, "Révoquer toutes les sessions",
        "Ferme immédiatement les sessions actives du compte cible.",
    ),
    "compte.creer_admin": _a(
        CONFIRM, PROOF_PASSWORD, SCOPE_COMPTES, "Attribution du rôle ADMIN",
        "Confirmation par le mot de passe de l’administrateur.",
    ),
    # Reinitialisation MFA : preuve fraiche a chaque fois.
    "compte.reinitialiser_mfa": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_MFA, "Réinitialiser la MFA",
        "Révocation du second facteur, des codes de secours et des sessions.",
        password_only_without_factor=True,
    ),
    # Espaces professionnels : preuve fraiche a chaque fois.
    "espace.roles_privilegies": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES,
        "Habilitation privilégiée (ADMIN / EXPERT_COMPTABLE)",
    ),
    "espace.membre_organisation": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES,
        "Association ou suspension d’un membre d’organisation",
    ),
    "espace.invitation_privilegiee": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES,
        "Invitation professionnelle privilégiée",
    ),
    "espace.archiver_dossier": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES, "Archivage d’un dossier",
    ),
    "espace.archiver_organisation": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES, "Archivage d’une organisation",
    ),
    "espace.operation_sensible": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_ESPACES, "Opération sensible sur un espace",
    ),
    # Formation : la confirmation est portee par TrainingAdminGrant (jti, 5 min).
    "formation.acces_formateur": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_FORMATION, "Attribution d’un accès formateur",
    ),
    "formation.archiver": _a(
        REINFORCED, PROOF_PASSWORD_TOTP, SCOPE_FORMATION, "Archivage d’une formation",
    ),
}

# Actions ordinaires : la session MFA active et les droits effectifs suffisent.
ORDINARY_ACTIONS: tuple[str, ...] = (
    "compte.consulter",
    "compte.creer_ordinaire",
    "compte.echeance_ordinaire",
    "espace.consulter",
    "espace.creer",
    "espace.invitation_ordinaire",
    "formation.consulter",
    "formation.creer_espace",
    "formation.affecter_stagiaire",
    "formation.publier_devoir",
)


def policy(action: str) -> Action:
    """Definition d'une action sensible (cle non declaree = refus prudent).

    Les actions listees dans ``ORDINARY_ACTIONS`` sont declarees sans preuve
    supplementaire ; toute autre cle absente de ``POLICY`` est refusee.
    """
    try:
        definition = POLICY[action]
        # DEMO: do not extend a routine account ticket to a privilege grant.
        if settings.is_demo and action == "compte.creer_admin":
            return replace(definition, level=REINFORCED, proof=PROOF_PASSWORD_TOTP,
                           hint="Mot de passe et nouveau code TOTP requis.")
        if settings.is_demo and action == "compte.reinitialiser_mfa":
            return replace(definition, password_only_without_factor=False)
        return definition
    except KeyError:
        pass
    if action in ORDINARY_ACTIONS:
        return Action(
            level=ORDINARY, proof=PROOF_NONE, scope="",
            label="Action ordinaire (session MFA active et droits effectifs)",
        )
    raise NotAuthorized()


def label(action: str) -> str:
    return policy(action).label


def level(action: str) -> str:
    return policy(action).level


# ---------------------------------------------------------------------------
# Confirmation de session : cookie signe, lie au jti + identite + perimetre.
# ---------------------------------------------------------------------------
def _epoch(moment: datetime) -> int:
    if moment.tzinfo is None:
        return calendar.timegm(moment.timetuple())
    return int(moment.timestamp())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _signature(jti: str, user_id: int, expiry: int, scope: str) -> str:
    message = f"confirm:{jti}:{user_id}:{expiry}:{scope}".encode("utf-8")
    key = (settings.secret_key or "").encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _session_row(db: Session, request: Request) -> UserSession | None:
    """Session serveur courante, non revoquee, MFA validee, non expiree."""
    raw = request.cookies.get(SESSION_COOKIE) or ""
    if not raw:
        return None
    try:
        payload = decode_token(raw)
        jti = str(payload["jti"])
    except Exception:
        return None
    row = db.get(UserSession, jti, populate_existing=True)
    if row is None or row.revoked_at is not None or not row.mfa_passed:
        return None
    if row.absolute_expires_at is not None and row.absolute_expires_at <= _utcnow():
        return None
    if settings.is_demo:
        from app.services.sessions import validate_session, SessionRefused
        try:
            _, row = validate_session(db, payload, touch_activity=False)
        except SessionRefused:
            return None
    return row


def active_until(
    request: Request | None, db: Session, user: User, scope: str = SCOPE_COMPTES
) -> datetime | None:
    """Echeance de la confirmation de session en cours, sinon ``None``.

    La signature couvre ``jti``, identite, echeance et perimetre : un cookie
    copie sur une autre session, un autre compte ou un autre perimetre ne vaut
    rien. L'echeance est plafonnee a 5 minutes et jamais prolongee.
    """
    if request is None or user is None:
        return None
    raw = request.cookies.get(COOKIE) or ""
    parts = raw.split(".")
    if len(parts) != 3:
        return None
    stamp, stored_scope, signature = parts
    if stored_scope != scope:
        return None
    try:
        expiry_epoch = int(stamp)
    except ValueError:
        return None
    row = _session_row(db, request)
    if row is None or str(row.user_id) != str(user.id):
        return None
    expected = _signature(str(row.jti), user.id, expiry_epoch, stored_scope)
    if not hmac.compare_digest(signature, expected):
        return None
    now = _utcnow()
    expiry = datetime.fromtimestamp(expiry_epoch, timezone.utc).replace(tzinfo=None)
    if expiry <= now or expiry > now + timedelta(seconds=TTL_SECONDS):
        return None
    return expiry


def issue(
    response: Response,
    request: Request,
    db: Session,
    user: User,
    scope: str = SCOPE_COMPTES,
) -> datetime | None:
    """Pose une confirmation de session de 5 minutes pour le perimetre donne."""
    row = _session_row(db, request)
    if row is None or str(row.user_id) != str(user.id):
        raise NotAuthorized()
    expiry = _utcnow() + timedelta(seconds=TTL_SECONDS)
    if row.absolute_expires_at is not None and row.absolute_expires_at < expiry:
        expiry = row.absolute_expires_at
    expiry_epoch = _epoch(expiry)
    token = "{}.{}.{}".format(
        expiry_epoch,
        scope,
        _signature(str(row.jti), user.id, expiry_epoch, scope),
    )
    response.set_cookie(
        COOKIE,
        token,
        max_age=TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=not settings.debug,
    )
    return expiry


def clear(response: Response) -> None:
    """Efface la confirmation de session (deconnexion, changement de compte)."""
    response.delete_cookie(COOKIE)


# ---------------------------------------------------------------------------
# Point d'entree unique : quelle preuve pour quelle action ?
# ---------------------------------------------------------------------------
def _missing(password_only: bool) -> str:
    if password_only:
        return "Confirmation requise : saisissez le mot de passe de l’administrateur."
    return MESSAGE_PREUVE_MANQUANTE


def _refused(password_only: bool) -> str:
    if password_only:
        return "Confirmation refusée : le mot de passe de l’administrateur n’a pas été reconnu."
    return MESSAGE_PREUVE_REFUSEE


def facteur_actif(db: Session, user: User) -> bool:
    """Vrai si l'acteur dispose d'un second facteur TOTP actif (enrôlé)."""
    from app.models import UserTotp

    ligne = db.get(UserTotp, user.id, populate_existing=True)
    return bool(ligne is not None and ligne.enabled)


def _verify(db: Session, user: User, action_definition: Action, password: str, code: str) -> None:
    from app.web.workspaces import _reauth

    if action_definition.proof == PROOF_PASSWORD:
        if not verify_password(password or "", user.password_hash):
            raise NotAuthorized()
        return
    _reauth(db, user, password or "", code or "")


def require_confirmation(
    db: Session,
    request: Request | None,
    user: User,
    action: str,
    password: str = "",
    code: str = "",
) -> str:
    """Applique la politique pour ``action`` et renvoie le niveau satisfait.

    - ``ordinary``   : rien a prouver, la session MFA active suffit ;
    - ``confirm``    : ticket de session valide pour le perimetre, sinon preuve
      fraiche (mot de passe + code TOTP) ;
    - ``reinforced`` : preuve fraiche a chaque operation.

    Toute absence ou invalidite de preuve leve ``WorkspaceConfirmationRequired``
    (sous-classe de ``NotAuthorized``) : la route appelante n'execute rien.
    """
    definition = policy(action)
    if settings.is_demo and action.startswith("compte."):
        row = _session_row(db, request) if request is not None else None
        if row is None or row.user_id != user.id or not facteur_actif(db, user):
            raise NotAuthorized()
    if definition.level == ORDINARY:
        return ORDINARY
    if definition.level == CONFIRM and active_until(request, db, user, definition.scope) is not None:
        return CONFIRM
    # Degradation documentee : acteur sans second facteur actif -> mot de passe seul.
    mot_de_passe_seul = definition.proof == PROOF_PASSWORD or (
        definition.password_only_without_factor and not facteur_actif(db, user)
    )
    if not (password or "") or (not mot_de_passe_seul and not (code or "")):
        raise WorkspaceConfirmationRequired(_missing(mot_de_passe_seul))
    try:
        if mot_de_passe_seul and definition.proof != PROOF_PASSWORD:
            if not verify_password(password or "", user.password_hash):
                raise NotAuthorized()
        else:
            _verify(db, user, definition, password, code)
    except NotAuthorized as exc:
        raise WorkspaceConfirmationRequired(_refused(mot_de_passe_seul)) from exc
    return "proof"

