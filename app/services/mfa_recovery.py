"""Réinitialisation administrative de la MFA (LAC-IAM-02, §S03/S04).

Problème traité
---------------
Supprimer la ligne `user_totp` d'un compte (réinitialisation « sauvage ») le
place dans un état **sans issue** : la session est fermée, aucun second facteur
n'est enrôlé, et surtout **aucune preuve** ne permet de distinguer « premier
enrôlement légitime » de « enrôlement effectué par un tiers après réinitialisation
non autorisée ». La MFA devient alors un simple mot de passe.

Principe retenu (ré-enrôlement autorisé)
----------------------------------------
La réinitialisation ne supprime plus rien *sans trace* : elle installe, dans la
même transaction, un **état d'attente** dans `user_totp` :

  - `enabled = False` (aucun second facteur actif) ;
  - `secret_encrypted` contient un **payload JSON chiffré** (Fernet, clé
    `MFA_ENCRYPTION_KEY`) décrivant une autorisation à usage unique :
    empreinte SHA-256 du code, émetteur, source (`web`/`api`/`cli`), motif,
    date d'expiration (`MFA_REENROLL_MINUTES`, 60 min par défaut) ;
  - codes de secours supprimés, sessions révoquées (aucune session héritée) ;
  - le **code d'autorisation en clair n'est jamais stocké ni envoyé par e-mail** :
    il est affiché une seule fois à l'administrateur, qui le transmet hors bande
    (téléphone, remise en main propre, canal du support).

Sans ce code, la page d'enrôlement refuse d'afficher un QR : impossible de
ré-enrôler un nom d'utilisateur sans la validation de l'administrateur. Le
compte n'est jamais verrouillé pour autant (pas de secret perdu en base) : un
nouveau secret n'est créé qu'après consommation de l'autorisation.

Atomicité
---------
`consume_authorization` remplace le payload par le nouveau secret via un
`UPDATE ... WHERE secret_encrypted = <ancien blob>` : la première requête gagne,
toutes les suivantes sont refusées (usage strictement unique, y compris en cas
de concurrence multi-workers).

Aucune migration de schéma n'est nécessaire : le payload utilise la colonne
`user_totp.secret_encrypted` (Text) déjà existante, et la distinction
secret/payload se fait sur le contenu (JSON versionné).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import RecoveryCode, User, UserTotp
from app.services import totp as totp_service
from app.services.sessions import revoke_all_user_sessions

#: Marqueur de payload (versionné) : un blob JSON de ce type n'est PAS un secret.
KIND = "pending_reenroll"
PAYLOAD_VERSION = 1
#: Entropie du code d'autorisation (192 bits, urlsafe base64).
AUTHORIZATION_BYTES = 24
#: Longueur minimale du motif (traçabilité de l'opération).
MOTIF_MIN = 10
MOTIF_MAX = 200


class MfaRecoveryError(Exception):
    """Réinitialisation / ré-enrôlement refusé (message sûr, affichable)."""


@dataclass(frozen=True)
class ReenrollmentAuthorization:
    """Autorisation de ré-enrôlement émise (le code n'est jamais persisté)."""

    code: str
    expires_at: datetime
    motif: str
    codes_revoques: int
    sessions_revoquees: int

    @property
    def expires_in_seconds(self) -> int:
        return max(0, int((self.expires_at - _now()).total_seconds()))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _empreinte_code(code: str) -> str:
    """Empreinte SHA-256 du code d'autorisation (stockage seul)."""
    return hashlib.sha256((code or "").strip().encode("utf-8")).hexdigest()


def valider_motif(motif: str | None) -> str:
    """Motif obligatoire (traçabilité) : longueur bornée, texte conservé tel quel."""
    texte = " ".join((motif or "").split())
    if len(texte) < MOTIF_MIN:
        raise MfaRecoveryError(
            f"Motif obligatoire ({MOTIF_MIN} caractères minimum) : "
            "il est journalisé avec l'opération."
        )
    return texte[:MOTIF_MAX]


def _encoder_payload(payload: dict) -> str:
    """Payload JSON -> blob chiffré (Fernet, clé MFA dédiée)."""
    brut = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return totp_service.encrypt_secret(brut.encode("utf-8"))


def _decoder_payload(blob: str) -> dict | None:
    """Blob chiffré -> payload, uniquement s'il s'agit bien d'un JSON objet.

    Retourne `None` si le contenu est un secret TOTP brut (cas normal) ou un
    payload illisible : l'appelant décide alors du repli (fail-closed).
    """
    try:
        brut = totp_service.decrypt_secret(blob)
    except (ValueError, RuntimeError):
        return None
    try:
        data = json.loads(brut.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _lire_attente(db: Session, user_id: int) -> tuple[UserTotp, dict] | None:
    """Ligne `user_totp` + payload d'autorisation, si une attente est en cours."""
    ligne = db.get(UserTotp, user_id)
    if ligne is None or ligne.enabled:
        return None
    payload = _decoder_payload(ligne.secret_encrypted)
    if not payload or payload.get("kind") != KIND:
        return None
    return ligne, payload


def _expiration(payload: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(payload.get("expires_at")))
    except (TypeError, ValueError):
        return None


def issue_authorization(
    db: Session,
    user: User,
    *,
    issued_by: str,
    source: str,
    motif: str | None = None,
    minutes: int | None = None,
    commit: bool = True,
) -> ReenrollmentAuthorization:
    """Réinitialise la MFA et émet une autorisation de ré-enrôlement à usage unique.

    Transaction unique : secret TOTP retiré, codes de secours supprimés,
    sessions révoquées, état d'attente installé. Le code retourné est le seul
    exemplaire en clair (jamais journalisé, jamais envoyé par e-mail).
    """
    duree = settings.mfa_reenroll_minutes if minutes is None else int(minutes)
    expire_le = _now() + timedelta(minutes=duree)
    code = secrets.token_urlsafe(AUTHORIZATION_BYTES)
    payload = {
        "v": PAYLOAD_VERSION,
        "kind": KIND,
        "code_hash": _empreinte_code(code),
        "issued_at": _now().isoformat(timespec="seconds"),
        "expires_at": expire_le.isoformat(timespec="seconds"),
        "issued_by": str(issued_by)[:120],
        "source": str(source)[:32],
        "motif": (motif or "")[:MOTIF_MAX],
    }
    blob = _encoder_payload(payload)
    ligne = db.get(UserTotp, user.id)
    if ligne is None:
        db.add(
            UserTotp(
                user_id=user.id,
                secret_encrypted=blob,
                enabled=False,
                enrolled_at=_now(),
                confirmed_at=None,
                last_counter=-1,
            )
        )
    else:
        # Remplacement intégral : l'ancien secret TOTP n'existe plus en base.
        ligne.secret_encrypted = blob
        ligne.enabled = False
        ligne.confirmed_at = None
        ligne.enrolled_at = _now()
        ligne.last_counter = -1
    codes = db.query(RecoveryCode).filter(RecoveryCode.user_id == user.id).delete()
    revoquees = revoke_all_user_sessions(
        db, user.id, "mfa_reset_by_admin", commit=False
    )
    if commit:
        db.commit()
    return ReenrollmentAuthorization(
        code=code,
        expires_at=expire_le,
        motif=payload["motif"],
        codes_revoques=int(codes or 0),
        sessions_revoquees=int(revoquees),
    )


def pending_authorization(db: Session, user_id: int) -> dict | None:
    """Autorisation de ré-enrôlement encore valide (jamais le code en clair)."""
    attente = _lire_attente(db, user_id)
    if attente is None:
        return None
    _, payload = attente
    expire_le = _expiration(payload)
    if expire_le is None or _now() >= expire_le:
        return None
    return {
        "expires_at": expire_le,
        "expires_in_seconds": max(0, int((expire_le - _now()).total_seconds())),
        "issued_by": str(payload.get("issued_by") or ""),
        "source": str(payload.get("source") or ""),
        "motif": str(payload.get("motif") or ""),
    }


def authorization_expired(db: Session, user_id: int) -> bool:
    """Vrai si une autorisation existe mais n'est plus valable."""
    attente = _lire_attente(db, user_id)
    if attente is None:
        return False
    _, payload = attente
    expire_le = _expiration(payload)
    return expire_le is None or _now() >= expire_le


def enrollment_secret(db: Session, user_id: int) -> bytes | None:
    """Secret TOTP d'enrôlement en cours (`None` si absent ou attente en cours).

    Un payload d'autorisation n'est PAS un secret : le confondre produirait un
    QR code inutilisable (défaut évité ici).
    """
    ligne = db.get(UserTotp, user_id)
    if ligne is None or ligne.enabled:
        return None
    if _decoder_payload(ligne.secret_encrypted) is not None:
        return None
    try:
        return totp_service.decrypt_secret(ligne.secret_encrypted)
    except (ValueError, RuntimeError):
        return None


def consume_authorization(db: Session, user: User, code: str) -> bytes:
    """Consomme l'autorisation (usage unique) et installe un nouveau secret TOTP.

    Retourne le secret en clair (à afficher une seule fois dans le QR code).
    Lève `MfaRecoveryError` si l'autorisation est absente, expirée ou invalide.
    """
    attente = _lire_attente(db, user.id)
    if attente is None:
        raise MfaRecoveryError(
            "Aucune autorisation de ré-enrôlement en attente : "
            "contactez votre administrateur."
        )
    ligne, payload = attente
    expire_le = _expiration(payload)
    if expire_le is None or _now() >= expire_le:
        raise MfaRecoveryError(
            "Autorisation expirée : demandez une nouvelle réinitialisation."
        )
    if not hmac.compare_digest(
        str(payload.get("code_hash") or ""), _empreinte_code(code)
    ):
        raise MfaRecoveryError("Code d'autorisation invalide.")
    secret = totp_service.generate_secret()
    ancien = ligne.secret_encrypted
    # Garde d'unicité concurrente : seul le premier UPDATE voit encore l'ancien
    # payload ; toute autre tentative (autre worker, double clic) est refusée.
    modifiees = (
        db.query(UserTotp)
        .filter(UserTotp.user_id == user.id, UserTotp.secret_encrypted == ancien)
        .update(
            {
                "secret_encrypted": totp_service.encrypt_secret(secret),
                "enabled": False,
                "confirmed_at": None,
                "enrolled_at": _now(),
                "last_counter": -1,
            },
            synchronize_session=False,
        )
    )
    if modifiees != 1:
        db.rollback()
        raise MfaRecoveryError(
            "Autorisation déjà utilisée : reconnectez-vous pour vous ré-enrôler."
        )
    db.commit()
    db.expire_all()
    return secret


def verify_actor_totp(db: Session, actor: User, code: str | None) -> bool:
    """Ré-authentification TOTP de l'administrateur (si son second facteur est actif).

    Retourne `True` quand aucune vérification n'est requise (administrateur non
    enrôlé : le mot de passe re-fourni reste la seule preuve disponible) ou
    quand le code présenté est valide et non rejoué. Le compteur anti-rejeu est
    mis à jour ; l'appelant valide la transaction.
    """
    ligne = db.get(UserTotp, actor.id)
    if ligne is None or not ligne.enabled:
        return True
    try:
        secret = totp_service.decrypt_secret(ligne.secret_encrypted)
    except (ValueError, RuntimeError):
        return False
    consomme = totp_service.verify_code(
        secret, code or "", last_counter=ligne.last_counter
    )
    if consomme is None:
        return False
    ligne.last_counter = consomme
    return True


def retire_legacy_recovery_codes(db: Session) -> int:
    """Purge des anciennes empreintes après qualification du nouveau parcours.

    Le déploiement vérifie l'instance DEMO et le périmètre des administrateurs.
    L'appelant contrôle la transaction ; aucune session ni facteur TOTP changé.
    """
    from app.core.audit import log_action

    count = int(db.query(RecoveryCode).delete(synchronize_session=False) or 0)
    if count:
        log_action(db, action="MFA_LEGACY_CODES_RETIRED", entity="RecoveryCode",
                   payload={"codes_revoques": count, "source": "deployment"})
    return count
