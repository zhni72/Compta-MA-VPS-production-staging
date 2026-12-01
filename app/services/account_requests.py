"""Cycle de vie des comptes DEMO/LIVE (LAC-IAM-01 §6) : demandes, invitations.

Parcours DEMO (public) : dépôt → vérification e-mail → validation/refus admin →
invitation 24 h → mot de passe → activation (+ expiration 7/30 j). Aucune
activation automatique, aucun rôle administratif par inscription publique.
Parcours LIVE : même socle, entrée publique verrouillée par
`live_signup_enabled` (désactivé par défaut). Transitions contrôlées
(`DEMANDE_TRANSITIONS`), idempotentes où nécessaire, journalisées (audit).

Jetons : 32 octets aléatoires, stockés en empreintes SHA-256, usage unique,
expiration stricte, invalidés à la réémission. Aucun mot de passe par e-mail.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    COMPTE_ACTIF,
    DEMANDE_EMAIL_VERIFIEE,
    DEMANDE_EN_ATTENTE,
    DEMANDE_EXPIREE,
    DEMANDE_INVITATION_EMISE,
    DEMANDE_KIND_FORMATION,
    DEMANDE_KIND_LIVE,
    DEMANDE_KIND_PROSPECT,
    DEMANDE_RECUE,
    DEMANDE_REFUSEE,
    DEMANDE_TRANSITIONS,
    AccountRequest,
    Company,
    Role,
    User,
)

# Rôles attribuables par le parcours public (jamais d'administratif).
PUBLIC_ROLES = ("LECTEUR", "COMPTABLE")
# Rôles administratifs sensibles (réservés à la création ADMIN directe).
PRIVILEGED_GRANT_ROLES = ("ADMIN", "EXPERT_COMPTABLE")


class AccountFlowError(ValueError):
    """Refus métier du parcours (message affichable)."""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_token() -> str:
    """Nouveau jeton opaque URL-sûr (32 octets)."""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    """Empreinte SHA-256 d'un jeton (stockage non exploitable)."""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def duree_validite(kind: str) -> timedelta | None:
    """Durée de vie du compte selon le parcours (choix opérationnels §8)."""
    if kind == DEMANDE_KIND_PROSPECT:
        return timedelta(days=settings.demo_prospect_days)
    if kind == DEMANDE_KIND_FORMATION:
        return timedelta(days=settings.formation_days)
    return None  # LIVE : pas d'expiration automatique


def _transition(demande: AccountRequest, cible: str) -> None:
    autorisees = DEMANDE_TRANSITIONS.get(demande.status, ())
    if cible not in autorisees:
        raise AccountFlowError(f"Transition impossible ({demande.status} → {cible}).")
    demande.status = cible
    demande.updated_at = _now()


def deposer_demande(
    db: Session,
    *,
    kind: str,
    first_name: str,
    last_name: str,
    company_name: str,
    email: str,
    phone: str | None,
    motif: str,
) -> tuple[AccountRequest, str]:
    """Crée une demande + jeton de vérification (24 h). Retourne `(demande, jeton)`."""
    if kind == DEMANDE_KIND_LIVE and not settings.live_signup_enabled:
        raise AccountFlowError("Les demandes de comptes clients sont fermées.")
    if kind not in (DEMANDE_KIND_PROSPECT, DEMANDE_KIND_FORMATION, DEMANDE_KIND_LIVE):
        raise AccountFlowError("Type d'accès inconnu.")
    jeton = new_token()
    demande = AccountRequest(
        kind=kind,
        first_name=first_name.strip()[:80],
        last_name=last_name.strip()[:80],
        company_name=company_name.strip()[:150],
        email=email.strip().lower()[:150],
        phone=(phone or "").strip()[:40] or None,
        motif=motif.strip()[:500],
        consentement=True,
        consentement_at=_now(),
        status=DEMANDE_RECUE,
        email_token_hash=token_hash(jeton),
        email_token_expires_at=_now() + timedelta(hours=settings.invitation_hours),
    )
    db.add(demande)
    db.flush()
    return demande, jeton


def verifier_email(db: Session, token: str) -> AccountRequest:
    """Valide le jeton de vérification (usage unique, 24 h, idempotent)."""
    empreinte = token_hash(token)
    demande = db.execute(
        select(AccountRequest).where(AccountRequest.email_token_hash == empreinte)
    ).scalar_one_or_none()
    if demande is None:
        raise AccountFlowError("Lien de vérification invalide.")
    if demande.status in (DEMANDE_EMAIL_VERIFIEE, DEMANDE_EN_ATTENTE):
        return demande  # rejou du lien : idempotent, sans effet
    if demande.status != DEMANDE_RECUE:
        raise AccountFlowError("Cette demande n'est plus vérifiable.")
    if demande.email_token_expires_at is None or _now() > demande.email_token_expires_at.replace(tzinfo=None):
        _transition(demande, DEMANDE_EXPIREE)
        db.flush()
        raise AccountFlowError("Lien expiré : déposez une nouvelle demande.")
    # Rejou idempotent SANS effet (pré-lectures des messageries) : l'empreinte
    # est conservée, la transition n'a lieu qu'une fois (usage unique d'effet).
    _transition(demande, DEMANDE_EMAIL_VERIFIEE)
    _transition(demande, DEMANDE_EN_ATTENTE)
    db.flush()
    return demande


def valider_demande(
    db: Session, demande: AccountRequest, *, roles: list[str], company_ids: list[int],
    admin_id: int,
) -> str:
    """Approuve une demande : émet l'invitation (24 h). Retourne le jeton clair."""
    for role in roles:
        if role not in PUBLIC_ROLES:
            raise AccountFlowError(
                f"Rôle {role} non attribuable par inscription publique."
            )
        if db.execute(select(Role).where(Role.code == role)).scalar_one_or_none() is None:
            raise AccountFlowError(f"Rôle inconnu : {role}.")
    for cid in company_ids:
        if db.get(Company, cid) is None:
            raise AccountFlowError(f"Dossier inconnu : {cid}.")
    if not roles or not company_ids:
        raise AccountFlowError("Rôles et dossiers obligatoires.")
    jeton = new_token()
    demande.invitation_token_hash = token_hash(jeton)
    demande.invitation_expires_at = _now() + timedelta(hours=settings.invitation_hours)
    demande.assigned_roles = json.dumps(sorted(set(roles)))
    demande.assigned_company_ids = json.dumps(sorted(set(company_ids)))
    demande.decided_by = admin_id
    demande.decided_at = _now()
    demande.motif_refus = None
    _transition(demande, DEMANDE_INVITATION_EMISE)
    db.flush()
    return jeton


def refuser_demande(db: Session, demande: AccountRequest, *, motif: str, admin_id: int) -> None:
    """Refuse une demande (motif obligatoire)."""
    if len(motif.strip()) < 10:
        raise AccountFlowError("Motif de refus obligatoire (10 caractères minimum).")
    demande.decided_by = admin_id
    demande.decided_at = _now()
    demande.motif_refus = motif.strip()[:500]
    demande.invitation_token_hash = None
    _transition(demande, DEMANDE_REFUSEE)
    db.flush()


def accepter_invitation(db: Session, token: str, *, password_hash: str) -> tuple[AccountRequest, User]:
    """Active le compte depuis une invitation valide (usage unique, 24 h)."""
    empreinte = token_hash(token)
    demande = db.execute(
        select(AccountRequest).where(AccountRequest.invitation_token_hash == empreinte)
    ).scalar_one_or_none()
    if demande is None or demande.status != DEMANDE_INVITATION_EMISE:
        raise AccountFlowError("Invitation invalide ou déjà utilisée.")
    if demande.invitation_expires_at is None or _now() > demande.invitation_expires_at.replace(tzinfo=None):
        _transition(demande, DEMANDE_EXPIREE)
        db.flush()
        raise AccountFlowError("Invitation expirée : contactez l'administrateur.")
    if db.execute(select(User).where(User.email == demande.email)).scalar_one_or_none() is not None:
        raise AccountFlowError("Un compte existe déjà pour cette adresse.")
    roles = tuple(json.loads(demande.assigned_roles or "[]"))
    user = User(
        email=demande.email,
        full_name=f"{demande.first_name} {demande.last_name}".strip()[:150] or demande.email,
        password_hash=password_hash,
        is_superadmin=False,
        status=COMPTE_ACTIF,
        email_verified_at=_now(),
    )
    db.add(user)
    db.flush()
    for code in roles:
        role = db.execute(select(Role).where(Role.code == code)).scalar_one_or_none()
        if role is not None and role not in user.roles:
            user.roles.append(role)
    for cid in json.loads(demande.assigned_company_ids or "[]"):
        company = db.get(Company, int(cid))
        if company is not None and company not in user.companies:
            user.companies.append(company)
    validite = duree_validite(demande.kind)
    if validite is not None:
        user.expires_at = _now() + validite
    user.created_via_request_id = demande.id
    demande.invitation_token_hash = None  # usage unique
    demande.created_user_id = user.id
    db.flush()
    return demande, user


def expirer_demandes_obsoletes(db: Session) -> int:
    """Bascule en `expiree` les demandes vérifiables/invitées périmées."""
    now = _now()
    count = 0
    for demande in db.execute(
        select(AccountRequest).where(
            AccountRequest.status.in_((DEMANDE_RECUE, DEMANDE_INVITATION_EMISE))
        )
    ).scalars():
        limite = (
            demande.email_token_expires_at
            if demande.status == DEMANDE_RECUE
            else demande.invitation_expires_at
        )
        if limite is not None and now > limite.replace(tzinfo=None):
            try:
                _transition(demande, DEMANDE_EXPIREE)
                count += 1
            except AccountFlowError:
                continue
    db.commit()
    return count


def expirer_comptes_obsoletes(db: Session) -> list[User]:
    """Bascule en `expire` les comptes actifs périmés (cron/maintenance)."""
    from app.models import COMPTE_EXPIRE

    now = _now()
    expires = list(
        db.execute(
            select(User).where(
                User.status == COMPTE_ACTIF,
                User.expires_at.is_not(None),
                User.expires_at <= now,
            )
        ).scalars()
    )
    for user in expires:
        user.status = COMPTE_EXPIRE
    if expires:
        from app.services.sessions import revoke_all_user_sessions

        for user in expires:
            revoke_all_user_sessions(db, user.id, "account_expired")
    db.commit()
    return expires
