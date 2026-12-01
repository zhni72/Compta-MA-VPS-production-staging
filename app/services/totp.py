"""MFA TOTP (LAC-IAM-01) : RFC 6238 / RFC 4226, secrets chiffrés, anti-rejeu.

  - Algorithme : TOTP-SHA1, 6 chiffres, pas de 30 s (RFC 6238, profil
    recommandé pour les applications d'authentification standard) ;
  - Implémentation avec la bibliothèque standard seule (`hmac`, `hashlib`,
    `struct`, `base64`, `time`) — aucune dépendance opaque ;
  - Secrets au repos chiffrés (Fernet, clé `MFA_ENCRYPTION_KEY` distincte de
    `SECRET_KEY`, hors dépôt) ; clé absente = refus fail-closed ;
  - Anti-rejeu : compteur temporel strictement croissant par utilisateur
    (`last_counter`), fenêtre d'acceptation ±1 pas (dérive d'horloge) ;
  - QR code : URL `otpauth://` + PNG (usine PIL) compatibles Google/Microsoft
    Authenticator, 1Password, Bitwarden, etc. ;
  - Codes de récupération : 10 codes aléatoires à usage unique, stockés en
    empreintes SHA-256 (jamais en clair).

Références : RFC 6238 (TOTP), RFC 4226 (HOTP), NIST SP 800-63B-4 §5.1.9
(authentificateurs OTP), OWASP MFA Cheat Sheet.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import secrets
import struct
import time
from urllib.parse import quote

ISSUER = "LACOMPTA.MA"
TIME_STEP = 30  # secondes (RFC 6238)
DIGITS = 6
SECRET_BYTES = 20  # 160 bits (RFC 6238, SHA-1)
CLOCK_WINDOW_STEPS = 1  # tolérance ±1 pas
RECOVERY_CODE_COUNT = 10


def generate_secret() -> bytes:
    """Nouveau secret TOTP aléatoire (20 octets)."""
    return secrets.token_bytes(SECRET_BYTES)


def _hotp(secret: bytes, counter: int) -> str:
    """Code HOTP (RFC 4226, troncature dynamique, SHA-1)."""
    message = struct.pack(">Q", counter)
    digest = hmac.new(secret, message, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** DIGITS)).zfill(DIGITS)


def current_counter(now: float | None = None) -> int:
    """Compteur temporel courant (pas de 30 s)."""
    return int((time.time() if now is None else now) // TIME_STEP)


def code_at(secret: bytes, counter: int) -> str:
    """Code attendu pour un compteur donné (vérification, tests)."""
    return _hotp(secret, counter)


def verify_code(secret: bytes, code: str, *, last_counter: int,
                now: float | None = None) -> int | None:
    """Vérifie un code TOTP avec anti-rejeu.

    Retourne le compteur consommé si le code est valide ET strictement plus
    récent que `last_counter`, sinon `None`. L'appelant persiste le compteur
    retourné (rejeu du même pas refusé, même dans la fenêtre).
    """
    candidate = (code or "").strip().replace(" ", "")
    if not candidate.isdigit() or len(candidate) != DIGITS:
        return None
    ref = current_counter(now)
    for step in range(ref - CLOCK_WINDOW_STEPS, ref + CLOCK_WINDOW_STEPS + 1):
        if step <= last_counter:
            continue
        if hmac.compare_digest(_hotp(secret, step), candidate):
            return step
    return None


def otpauth_url(email: str, secret_b32: str, issuer: str = ISSUER) -> str:
    """URL `otpauth://` standard (QR ou saisie manuelle)."""
    label = f"{issuer}:{email}"
    return (
        f"otpauth://totp/{quote(label)}"
        f"?secret={secret_b32}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={TIME_STEP}"
    )


def qr_png_bytes(otpauth: str) -> bytes:
    """QR code PNG de l'URL d'enrôlement (usine PIL, contenu local)."""
    import qrcode

    img = qrcode.make(otpauth, box_size=6, border=2)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


# --- Chiffrement des secrets au repos (Fernet, clé distincte) -----------------
def _fernet():
    """Instance Fernet depuis `MFA_ENCRYPTION_KEY` (refus si absente/invalide)."""
    from cryptography.fernet import Fernet, InvalidToken  # noqa: F401

    from app.core.config import settings

    key = (settings.mfa_encryption_key or "").strip()
    if not key:
        raise RuntimeError(
            "MFA_ENCRYPTION_KEY absente : chiffrement TOTP impossible (fail-closed)."
        )
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise RuntimeError(f"MFA_ENCRYPTION_KEY invalide : {exc}") from exc


def encrypt_secret(secret: bytes) -> str:
    """Chiffre un secret TOTP pour stockage (`str` ASCII)."""
    return _fernet().encrypt(secret).decode("ascii")


def decrypt_secret(blob: str) -> bytes:
    """Déchiffre un secret TOTP stocké. Lève en cas d'altération."""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(blob.encode("ascii"))
    except InvalidToken as exc:
        raise ValueError("Secret TOTP illisible ou altéré.") from exc


# --- Codes de récupération ------------------------------------------------------
def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Nouveaux codes de secours (affichés UNE fois, jamais journalisés)."""
    return [secrets.token_urlsafe(12) for _ in range(count)]


def hash_recovery_code(code: str) -> str:
    """Empreinte SHA-256 hexadécimale d'un code (stockage)."""
    return hashlib.sha256((code or "").strip().encode("utf-8")).hexdigest()
