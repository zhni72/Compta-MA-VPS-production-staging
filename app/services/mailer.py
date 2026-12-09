"""Messagerie transactionnelle LACOMPTA (LAC-IAM-01 §7) : SMTP + outbox.

  - SMTP authentifié, TLS obligatoire avec validation effective du certificat
    (`ssl.create_default_context()`), délais bornés, fail-closed si la
    connexion sécurisée est impossible (RFC 5321/6409/8314) ;
  - file transactionnelle persistante (`email_outbox`) : mise en file dans la
    MÊME transaction que l'opération métier (aucune perte silencieuse),
    reprises bornées, anti-doublon (`dedupe_key`), limitation de volume ;
  - simulation par défaut (`MAIL_SIMULATION=true`, dev/test : aucun envoi réel,
    capture consultable) ; DEMO/LIVE : identifiants DISTINCTS par environnement,
    fournis au déploiement (jamais inventés, jamais journalisés) ;
  - expéditeur imposé (`MAIL_FROM`), destinataires validés, liens construits
    depuis `PUBLIC_BASE_URL` approuvée (jamais l'en-tête Host) ;
  - seuls les e-mails du cycle de vie des comptes transitent ici ; les
    transmissions métier fictives DEMO restent interdites (garde-fou e-facture).

Exécution des reprises : `flush_outbox()` est tentée après chaque mise en file
et via `python -m app.services.mailer --flush` (cron recommandé : 1/min).
"""

from __future__ import annotations

import logging
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import OUTBOX_FAILED, OUTBOX_PENDING, OUTBOX_SENT, EmailOutbox

logger = logging.getLogger("lacompta.mail")

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,253}\.[^@\s]{2,}$")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Capture du transport de simulation (tests : aucun envoi réel).
SENT_SIMULATION: list[dict] = []


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def valid_email(address: str | None) -> bool:
    """Validation syntaxique de base (la preuve réelle = e-mail de vérification)."""
    if not address or len(address) > 254:
        return False
    return bool(EMAIL_RE.match(address.strip()))


def public_url(path: str) -> str:
    """URL absolue depuis la base publique approuvée (jamais l'en-tête Host)."""
    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        if settings.mail_simulation:
            base = "http://localhost:8000"
        else:
            raise RuntimeError(
                "PUBLIC_BASE_URL absente : liens e-mail impossibles (fail-closed)."
            )
    chemin = path if path.startswith("/") else f"/{path}"
    return f"{base}{chemin}"


def queue_email(
    db: Session,
    *,
    to_email: str,
    subject: str,
    body_text: str,
    body_html: str | None = None,
    kind: str = "notification",
    dedupe_key: str | None = None,
) -> EmailOutbox | None:
    """Met un e-mail en file (SANS commit : même transaction que l'opération).

    Retourne `None` si la clé anti-doublon existe déjà (idempotence).
    """
    destinataire = (to_email or "").strip().lower()
    if not valid_email(destinataire):
        raise ValueError("Adresse destinataire invalide.")
    if not valid_email(settings.mail_from):
        raise RuntimeError("MAIL_FROM invalide : configuration requise.")
    if dedupe_key:
        existant = db.execute(
            select(EmailOutbox).where(EmailOutbox.dedupe_key == dedupe_key[:100])
        ).scalar_one_or_none()
        if existant is not None:
            return None  # déjà mis en file : idempotence
    ligne = EmailOutbox(
        to_email=destinataire,
        subject=subject[:200],
        body_text=body_text,
        body_html=body_html,
        kind=kind[:40],
        status=OUTBOX_PENDING,
        dedupe_key=dedupe_key[:100] if dedupe_key else None,
    )
    try:
        # SAVEPOINT : un doublon concurrent n'annule que la mise en file,
        # jamais l'opération métier de la transaction englobante.
        with db.begin_nested():
            db.add(ligne)
            db.flush()
    except IntegrityError:
        return None
    return ligne


def _send_smtp(to_email: str, subject: str, body_text: str,
               body_html: str | None) -> None:
    """Envoi SMTP réel : TLS validé, authentifié, délais bornés."""
    host = (settings.smtp_host or "").strip()
    if not host:
        raise RuntimeError("SMTP_HOST absent.")
    # Garde-fou AVANT toute connexion : clair interdit hors boucle locale.
    if not settings.smtp_use_tls and host not in _LOOPBACK_HOSTS and settings.smtp_port != 465:
        raise RuntimeError(
            "Connexion SMTP non chiffrée refusée hors boucle locale (fail-closed)."
        )
    message = EmailMessage()
    message["From"] = settings.mail_from
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(body_text)
    if body_html:
        message.add_alternative(body_html, subtype="html")
    timeout = settings.smtp_timeout_seconds
    if settings.smtp_port == 465:
        # Soumission implicite TLS (RFC 8314).
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, 465, timeout=timeout, context=context) as client:
            client.login(settings.smtp_username, settings.smtp_password)
            client.send_message(message)
        return
    with smtplib.SMTP(host, settings.smtp_port, timeout=timeout) as client:
        client.ehlo()
        if settings.smtp_use_tls:
            # STARTTLS + validation effective du certificat (échec fermé sinon).
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password or "")
        client.send_message(message)


def _volume_atteint(db: Session, now: datetime) -> bool:
    """Limitation de volume : maximum N envois / heure glissante / instance."""
    depuis = now - timedelta(hours=1)
    envoyes = db.execute(
        select(func.count())
        .select_from(EmailOutbox)
        .where(EmailOutbox.status == OUTBOX_SENT, EmailOutbox.sent_at >= depuis)
    ).scalar_one()
    return envoyes >= settings.mail_max_per_hour


def flush_outbox(db: Session, limit: int = 20) -> dict[str, int]:
    """Tente l'envoi des e-mails en attente. Retourne `{sent, failed, pending}`."""
    resultat = {"sent": 0, "failed": 0, "pending": 0}
    for _ in range(max(0, limit)):
        # Serialize selection and send across PostgreSQL workers. Lock released
        # at commit/rollback; SMTP acceptance followed by crash remains at-least-once.
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(46206001)"))
        now = _now()
        if _volume_atteint(db, now):
            db.commit()
            break
        ligne = db.execute(select(EmailOutbox).where(
            EmailOutbox.status == OUTBOX_PENDING,
            (EmailOutbox.next_retry_at.is_(None)) | (EmailOutbox.next_retry_at <= now),
        ).order_by(EmailOutbox.id).limit(1).execution_options(populate_existing=True)).scalar_one_or_none()
        if ligne is None:
            db.commit()
            break
        ligne.attempts += 1
        try:
            if settings.mail_simulation:
                SENT_SIMULATION.append(
                    {"to": ligne.to_email, "subject": ligne.subject,
                     "kind": ligne.kind, "outbox_id": ligne.id}
                )
            else:
                _send_smtp(ligne.to_email, ligne.subject, ligne.body_text, ligne.body_html)
            ligne.status = OUTBOX_SENT
            ligne.sent_at = _now()
            ligne.last_error = None
            db.commit()
            resultat["sent"] += 1
            logger.info("mail.outbox envoyé id=%s kind=%s to=%s", ligne.id, ligne.kind, ligne.to_email)
        except Exception as exc:  # noqa: BLE001 - reprise bornée, erreur tracée sans secret
            erreur = f"{type(exc).__name__}: {str(exc)[:200]}"
            ligne.last_error = erreur
            if ligne.attempts > settings.smtp_max_retries:
                ligne.status = OUTBOX_FAILED
                logger.error("mail.outbox échec définitif id=%s : %s", ligne.id, erreur)
                resultat["failed"] += 1
            else:
                backoff = min(5 * (2 ** (ligne.attempts - 1)), 60)
                ligne.next_retry_at = _now() + timedelta(minutes=backoff)
                logger.warning("mail.outbox nouvel essai id=%s dans %s min", ligne.id, backoff)
            db.commit()
    resultat["pending"] = _compter_attente(db, _now())
    return resultat


def _compter_attente(db: Session, now: datetime) -> int:
    return db.execute(
        select(func.count())
        .select_from(EmailOutbox)
        .where(
            EmailOutbox.status == OUTBOX_PENDING,
            (EmailOutbox.next_retry_at.is_(None)) | (EmailOutbox.next_retry_at <= now),
        )
    ).scalar_one()


def purge_outbox(db: Session, jours: int = 90) -> int:
    """Purge les e-mails traités de plus de `jours` (maintenance)."""
    cutoff = _now() - timedelta(days=jours)
    supprimes = (
        db.query(EmailOutbox)
        .filter(EmailOutbox.status.in_((OUTBOX_SENT, OUTBOX_FAILED)),
                EmailOutbox.created_at < cutoff)
        .delete()
    )
    db.commit()
    return supprimes


def clear_simulation() -> None:
    """Vide la capture de simulation (tests uniquement)."""
    SENT_SIMULATION.clear()


if __name__ == "__main__":  # pragma: no cover - point d'entrée cron
    import argparse

    from app.db.session import SessionLocal

    parser = argparse.ArgumentParser(description="Envoi des e-mails LACOMPTA en attente")
    parser.add_argument("--flush", action="store_true", help="envoyer la file")
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    if args.flush:
        with SessionLocal() as session:
            print(flush_outbox(session, limit=args.limit))
    else:
        parser.error("--flush requis (aucune action par défaut).")
