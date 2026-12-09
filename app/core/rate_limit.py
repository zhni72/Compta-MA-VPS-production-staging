"""Limitation des tentatives (LAC-IAM-01) : persistante et atomique (PostgreSQL).

Remplace le registre mémoire LAC-DEMO-06 (R-04) : compteurs en base
(`rate_counters`), cohérents entre workers et survivant au redémarrage.
Fenêtres fixes par clé, purge des lignes périmées, aucune dégradation
silencieuse (panne base = refus fail-closed, la connexion exigeant la base).

Politiques :
  - connexion : 5 échecs / 15 min / compte, 20 tentatives / 15 min / IP ;
  - vérification TOTP : 10 essais / 15 min / compte ;
  - demandes d'accès : 10 demandes / heure / IP (anti-abus, sans CAPTCHA).

Références : OWASP ASVS 5.0 §2.2, Authentication Cheat Sheet.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import RateCounter

LOGIN_ACCOUNT_LIMIT = 5
LOGIN_IP_LIMIT = 20
LOGIN_WINDOW_SECONDS = 15 * 60
TOTP_ACCOUNT_LIMIT = 10
TOTP_WINDOW_SECONDS = 15 * 60
REQUEST_IP_LIMIT = 10
REQUEST_WINDOW_SECONDS = 60 * 60
# Purge sûre : aucune fenêtre configurée ne dépasse 24 h.
PURGE_AFTER_SECONDS = 24 * 60 * 60
MAX_KEY_LENGTH = 200


def _now() -> datetime:
    """Horodatage UTC naïf (cohérent avec le socle applicatif)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _purge(db: Session, now: datetime) -> None:
    """Supprime les compteurs périmés depuis plus de 24 h (anti-saturation)."""
    cutoff = now - timedelta(seconds=PURGE_AFTER_SECONDS)
    db.query(RateCounter).filter(RateCounter.window_start < cutoff).delete()
    db.commit()


def _elapsed(row: RateCounter, now: datetime) -> float:
    return (now - (row.window_start or now)).total_seconds()


def check_and_record(db: Session, key: str, limit: int,
                     window: int = LOGIN_WINDOW_SECONDS) -> tuple[bool, int]:
    """Enregistre une tentative. Retourne `(autorisé, retry_after_secondes)`."""
    key = (key or "unknown")[:MAX_KEY_LENGTH]
    now = _now()
    _purge(db, now)
    requete = select(RateCounter).where(RateCounter.key == key)
    if db.get_bind().dialect.name == "postgresql":
        requete = requete.with_for_update().execution_options(populate_existing=True)
    row = db.execute(requete).scalar_one_or_none()
    if row is None:
        try:
            db.add(RateCounter(key=key, window_start=now, count=1))
            db.commit()
            return True, 0
        except IntegrityError:
            db.rollback()  # concurrent : relire puis incrémenter ci-dessous
            row = db.execute(requete).scalar_one_or_none()
            if row is None:  # panne inattendue : refus prudent (fail-closed)
                return False, window
    if _elapsed(row, now) >= window:
        row.window_start = now
        row.count = 1
        db.commit()
        return True, 0
    if row.count >= limit:
        return False, max(int(window - _elapsed(row, now)) + 1, 1)
    row.count += 1
    db.commit()
    return True, 0


def is_blocked(db: Session, key: str, limit: int,
               window: int = LOGIN_WINDOW_SECONDS) -> tuple[bool, int]:
    """Indique si `key` est bloquée, sans enregistrer de tentative (lecture)."""
    key = (key or "unknown")[:MAX_KEY_LENGTH]
    now = _now()
    row = db.get(RateCounter, key)
    if row is None or _elapsed(row, now) >= window:
        return False, 0
    if row.count >= limit:
        return True, max(int(window - _elapsed(row, now)) + 1, 1)
    return False, 0


def record_failure(db: Session, key: str, limit: int,
                   window: int = LOGIN_WINDOW_SECONDS) -> tuple[bool, int]:
    """Enregistre un échec (même mécanisme que les tentatives)."""
    return check_and_record(db, key, limit, window)


def reset_key(db: Session, key: str) -> None:
    """Remet à zéro le compteur d'une clé (succès d'authentification)."""
    db.query(RateCounter).filter(
        RateCounter.key == (key or "unknown")[:MAX_KEY_LENGTH]
    ).delete()
    db.commit()


def clear_all(db: Session) -> None:
    """Vide les compteurs (tests et maintenance uniquement)."""
    db.query(RateCounter).delete()
    db.commit()


def purge_expired(db: Session) -> int:
    """Purge explicite (cron/maintenance). Retourne le nombre supprimé."""
    now = _now()
    cutoff = now - timedelta(seconds=PURGE_AFTER_SECONDS)
    deleted = db.query(RateCounter).filter(RateCounter.window_start < cutoff).delete()
    db.commit()
    return deleted


def login_account_key(email: str) -> str:
    """Clé de limitation par compte (e-mail normalisé, fail-closed)."""
    return f"login:account:{(email or '').strip().lower()}"


def login_ip_key(ip: str) -> str:
    """Clé de limitation par adresse IP."""
    return f"login:ip:{(ip or 'unknown').strip()}"


def totp_account_key(user_id: int) -> str:
    """Clé de limitation des essais TOTP par compte."""
    return f"totp:account:{user_id}"


def request_ip_key(ip: str) -> str:
    """Clé anti-abus des demandes d'accès par IP."""
    return f"request:ip:{(ip or 'unknown').strip()}"


# --- Adresses IP clientes derrière le reverse proxy ---------------------------
_TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def get_client_ip(request) -> str:  # noqa: ANN001 - Request FastAPI (anti-import circulaire)
    """Adresse IP cliente fiable (anti-spoofing des en-têtes proxy)."""
    direct = ""
    try:
        if request.client is not None:
            direct = request.client.host or ""
    except Exception:  # noqa: BLE001 - TestClient ou transport atypique
        direct = ""
    if direct not in _TRUSTED_PROXY_HOSTS:
        return direct or "unknown"
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        first = forwarded.split(",")[0].strip().strip('"').strip("'")
        if first and first.lower() != "unknown":
            return first[:64]
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip and real_ip.lower() != "unknown":
        return real_ip[:64]
    return direct or "unknown"
