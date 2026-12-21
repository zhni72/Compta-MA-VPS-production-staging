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

from sqlalchemy import select, text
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
# Parcours prospect DEMO : LECTURE SEULE (IAM-R03), sans exception.
PROSPECT_ROLES = ("LECTEUR",)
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


def _avec_verrou(requete, db: Session):
    """Ajoute `FOR UPDATE` hors SQLite (verrouillage de ligne atomique).

    PostgreSQL : la seconde transaction attend la première puis relit la ligne
    mise à jour (READ COMMITTED) — un jeton ne peut donc produire qu'un seul
    effet. SQLite n'expose pas `FOR UPDATE` (verrou d'écriture global) : la
    clause y est omise plutôt que de faire échouer la requête.
    """
    if db.get_bind().dialect.name == "sqlite":
        return requete
    return requete.with_for_update().execution_options(populate_existing=True)


def _verifier_parcours(kind: str) -> None:
    if kind == DEMANDE_KIND_FORMATION and not settings.public_formation_enabled:
        raise AccountFlowError("Ce parcours de formation est ferme.")
    if kind == DEMANDE_KIND_LIVE and not settings.live_signup_enabled:
        raise AccountFlowError("Les demandes de comptes clients sont fermees.")
    if kind not in (DEMANDE_KIND_PROSPECT, DEMANDE_KIND_FORMATION, DEMANDE_KIND_LIVE):
        raise AccountFlowError("Type d'acces inconnu.")


def _verifier_dossiers(db: Session, ids: list[int]) -> None:
    autorises = settings.public_company_allowlist
    if not ids or (autorises is not None and not set(ids).issubset(autorises)):
        raise AccountFlowError("Dossiers non autorises pour le parcours public.")
    from app.models.workspace import Organization
    from app.models.training import TrainingSpace
    for cid in ids:
        if db.scalar(select(TrainingSpace.id).where(TrainingSpace.company_id == cid)) is not None:
            raise AccountFlowError("Dossier pédagogique non attribuable par le parcours public.")
        company = db.get(Company, cid)
        if company is None or not company.is_active:
            raise AccountFlowError("Dossier inconnu ou inactif.")
        org = db.get(Organization, company.organization_id)
        if org is None or not org.is_active:
            raise AccountFlowError("Organisation inactive ou inconnue.")
        if org.kind != "legacy":
            raise AccountFlowError("Dossier professionnel réservé aux invitations privées.")


def _verrouiller_demande(db: Session, demande: AccountRequest) -> AccountRequest:
    ligne = db.execute(_avec_verrou(select(AccountRequest).where(
        AccountRequest.id == demande.id), db)).scalar_one_or_none()
    if ligne is None:
        raise AccountFlowError("Demande introuvable.")
    return ligne


def _verrou_email(db: Session, email: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:email, 46206))"),
                   {"email": email})


def _compte_existant(db: Session, email: str) -> bool:
    return db.execute(select(User.id).where(User.email == email)).first() is not None


def _autre_demande_active(db: Session, demande: AccountRequest, *, invitation_seule=False) -> bool:
    """Les demandes non vérifiées ne bloquent jamais la preuve de possession."""
    from sqlalchemy import and_, or_
    invitation = and_(AccountRequest.status == DEMANDE_INVITATION_EMISE,
                      AccountRequest.invitation_token_hash.is_not(None),
                      AccountRequest.invitation_expires_at >= _now())
    condition = invitation if invitation_seule else or_(
        invitation, AccountRequest.status.in_((DEMANDE_EMAIL_VERIFIEE, DEMANDE_EN_ATTENTE)))
    return db.execute(select(AccountRequest.id).where(
        AccountRequest.id != demande.id, AccountRequest.email == demande.email,
        AccountRequest.kind == demande.kind, condition,
    ).limit(1)).first() is not None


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
    _verifier_parcours(kind)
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


def demande_par_jeton_verification(
    db: Session, token: str, *, verrou: bool = False
) -> AccountRequest | None:
    """Demande portant ce jeton de vérification — LECTURE SEULE (IAM-R06).

    Aucune transition, aucune écriture : utilisée aussi bien par le POST de
    confirmation que par l'affichage du lien, dont les pré-lectures des
    messageries ne doivent produire aucun effet.
    """
    if not token:
        return None
    requete = select(AccountRequest).where(
        AccountRequest.email_token_hash == token_hash(token)
    )
    if verrou:
        requete = _avec_verrou(requete, db)
    return db.execute(requete).scalar_one_or_none()


def etat_verification(demande: AccountRequest | None) -> str:
    """État du lien SANS mutation : `a_confirmer`, `deja_verifiee`, `expire`,
    `indisponible` ou `invalide` (IAM-R06)."""
    if demande is None:
        return "invalide"
    if demande.status in (DEMANDE_EMAIL_VERIFIEE, DEMANDE_EN_ATTENTE):
        return "deja_verifiee"
    if demande.status != DEMANDE_RECUE:
        return "indisponible"
    limite = demande.email_token_expires_at
    if limite is None or _now() > limite.replace(tzinfo=None):
        return "expire"
    return "a_confirmer"


def verifier_email_avec_effet(db: Session, token: str) -> tuple[AccountRequest, bool]:
    """Valide le jeton de vérification (usage unique, 24 h, idempotent).

    Retourne `(demande, effectue)`. `effectue=False` signale un REJEU du lien :
    aucun nouvel effet, donc aucune notification à émettre. La ligne est
    verrouillée (`FOR UPDATE` hors SQLite) : deux confirmations concurrentes
    produisent exactement un effet.
    """
    demande = demande_par_jeton_verification(db, token, verrou=True)
    if demande is None:
        raise AccountFlowError("Lien de vérification invalide.")
    if demande.status in (DEMANDE_EMAIL_VERIFIEE, DEMANDE_EN_ATTENTE):
        return demande, False  # rejeu du lien : idempotent, sans effet
    if demande.status != DEMANDE_RECUE:
        raise AccountFlowError("Cette demande n'est plus vérifiable.")
    if demande.email_token_expires_at is None or _now() > demande.email_token_expires_at.replace(tzinfo=None):
        _transition(demande, DEMANDE_EXPIREE)
        db.flush()
        raise AccountFlowError("Lien expiré : déposez une nouvelle demande.")
    _verrou_email(db, demande.email)
    if _compte_existant(db, demande.email) or _autre_demande_active(db, demande):
        _transition(demande, DEMANDE_EXPIREE)
        demande.motif_refus = "Demande redondante : compte ou demande vérifiée déjà existants."
        demande.email_token_hash = None
        db.flush()
        return demande, False
    # Rejeu idempotent SANS effet (pré-lectures des messageries) : l'empreinte
    # est conservée, la transition n'a lieu qu'une fois (usage unique d'effet).
    _transition(demande, DEMANDE_EMAIL_VERIFIEE)
    _transition(demande, DEMANDE_EN_ATTENTE)
    db.flush()
    return demande, True


def verifier_email(db: Session, token: str) -> AccountRequest:
    """Contrat historique : valide le jeton et retourne la demande."""
    return verifier_email_avec_effet(db, token)[0]


def valider_demande(
    db: Session, demande: AccountRequest, *, roles: list[str], company_ids: list[int],
    admin_id: int,
) -> str:
    """Approuve une demande : émet l'invitation (24 h). Retourne le jeton clair."""
    demande = _verrouiller_demande(db, demande)
    _verifier_parcours(demande.kind)
    if demande.status != DEMANDE_EN_ATTENTE:
        raise AccountFlowError("Demande non disponible pour approbation.")
    if not roles or not company_ids:
        raise AccountFlowError("Rôles et dossiers obligatoires.")
    # IAM-R03 : le parcours prospect DEMO est en LECTURE SEULE. Un formulaire
    # manipulé (COMPTABLE, ADMIN, EXPERT_COMPTABLE…) est REFUSÉ, jamais corrigé
    # silencieusement : l'habilitation appliquée est exactement celle validée ici.
    if demande.kind == DEMANDE_KIND_PROSPECT:
        hors_lecture = sorted(set(roles) - set(PROSPECT_ROLES))
        if hors_lecture:
            raise AccountFlowError(
                "Parcours prospect DEMO en lecture seule : rôle(s) refusé(s) "
                + ", ".join(hors_lecture) + " (seul LECTEUR est autorisé)."
            )
        if "LECTEUR" not in roles:
            raise AccountFlowError(
                "Parcours prospect DEMO : le rôle LECTEUR est obligatoire."
            )
    for role in roles:
        if role not in PUBLIC_ROLES:
            raise AccountFlowError(
                f"Rôle {role} non attribuable par inscription publique."
            )
        if db.execute(select(Role).where(Role.code == role)).scalar_one_or_none() is None:
            raise AccountFlowError(f"Rôle inconnu : {role}.")
    _verifier_dossiers(db, company_ids)
    _verrou_email(db, demande.email)
    if _compte_existant(db, demande.email) or _autre_demande_active(db, demande, invitation_seule=True):
        raise AccountFlowError("Un compte ou une invitation active existe déjà pour cette adresse.")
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
    demande = _verrouiller_demande(db, demande)
    if demande.status != DEMANDE_EN_ATTENTE:
        raise AccountFlowError("Demande non disponible pour refus.")
    if len(motif.strip()) < 10:
        raise AccountFlowError("Motif de refus obligatoire (10 caractères minimum).")
    demande.decided_by = admin_id
    demande.decided_at = _now()
    demande.motif_refus = motif.strip()[:500]
    demande.invitation_token_hash = None
    _transition(demande, DEMANDE_REFUSEE)
    db.flush()


def accepter_invitation(db: Session, token: str, *, password_hash: str) -> tuple[AccountRequest, User]:
    """Active le compte depuis une invitation valide (usage unique, 24 h).

    IAM-R04 : la ligne est verrouillée avant contrôle puis son empreinte est
    effacée, si bien qu'une seconde activation (double clic, rejeu, course)
    échoue avec « invitation invalide ou déjà utilisée » au lieu de créer deux
    comptes. IAM-R05 : l'appelant émet la confirmation d'activation dans la
    même transaction.
    """
    empreinte = token_hash(token)
    # Ordre commun à la révocation de délégation : délégation puis demande.
    # La première lecture n'accorde aucun droit et le jeton est revérifié
    # après acquisition des verrous. Les invitations historiques restent inchangées.
    if settings.is_demo or settings.environment == 'test':
        from app.models.training import TrainingInvitation, TrainingTrainerDelegation
        delegation_id = db.scalar(select(TrainingInvitation.issued_by_delegation_id).join(
            AccountRequest, AccountRequest.id == TrainingInvitation.request_id).where(
            AccountRequest.invitation_token_hash == empreinte))
        if delegation_id is not None:
            db.execute(_avec_verrou(select(TrainingTrainerDelegation.id).where(
                TrainingTrainerDelegation.id == delegation_id), db)).scalar_one_or_none()
    demande = db.execute(
        _avec_verrou(
            select(AccountRequest).where(AccountRequest.invitation_token_hash == empreinte),
            db,
        )
    ).scalar_one_or_none()
    if demande is None or demande.status != DEMANDE_INVITATION_EMISE:
        raise AccountFlowError("Invitation invalide ou déjà utilisée.")
    if demande.invitation_expires_at is None or _now() > demande.invitation_expires_at.replace(tzinfo=None):
        _transition(demande, DEMANDE_EXPIREE)
        db.flush()
        raise AccountFlowError("Invitation expirée : contactez l'administrateur.")
    from app.models.training import TrainingInvitation
    training_invitation = db.get(TrainingInvitation, demande.id)
    if training_invitation is not None:
        from app.services import training
        try:
            return training.accept_invitation(db, demande, training_invitation, password_hash)
        except training.TrainingDenied as exc:
            raise AccountFlowError("Invitation pédagogique invalide ou périmée.") from exc
    from app.models.workspace import ProfessionalInvitation
    professional = db.get(ProfessionalInvitation, demande.id)
    if professional is not None:
        from app.services import professional as pro
        try:
            return pro.accept_invitation(db, demande, professional, password_hash)
        except pro.WorkspaceDenied as exc:
            raise AccountFlowError("Invitation professionnelle invalide ou périmée.") from exc
    _verifier_parcours(demande.kind)
    company_ids = [int(cid) for cid in json.loads(demande.assigned_company_ids or "[]")]
    _verifier_dossiers(db, company_ids)
    _verrou_email(db, demande.email)
    if _compte_existant(db, demande.email):
        raise AccountFlowError("Un compte existe déjà pour cette adresse.")
    # IAM-R03 / IAM-R04 : l'habilitation re-jouée est re-filtrée sur la liste
    # publique (défense en profondeur si `assigned_roles` a été altéré) et le
    # parcours prospect est ramené à LECTEUR, sans exception.
    bruts = json.loads(demande.assigned_roles or "[]")
    if demande.kind == DEMANDE_KIND_PROSPECT:
        roles = list(PROSPECT_ROLES)
    else:
        roles = [code for code in bruts if code in PUBLIC_ROLES]
    if not roles:
        raise AccountFlowError(
            "Habilitation de la demande invalide : contactez l'administrateur."
        )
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
    for cid in company_ids:
        company = db.get(Company, int(cid))
        if company is not None and company not in user.companies:
            user.companies.append(company)
    from app.core.workspace_policy import grant_company_roles
    for cid in company_ids:
        grant_company_roles(db, user.id, cid, roles)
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
        _avec_verrou(select(AccountRequest).where(
            AccountRequest.status.in_((DEMANDE_RECUE, DEMANDE_INVITATION_EMISE)),
            AccountRequest.created_user_id.is_(None),
        ).order_by(AccountRequest.id), db)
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
