"""Politique des mots de passe (LAC-IAM-01, NIST SP 800-63B-4 §3.1.1.2).

Règles appliquées aux mots de passe NOUVEAUX ou MODIFIÉS (création de compte,
invitation, réinitialisation, amorçage administratif) :
  - longueur minimale 15 caractères (facteur unique) — minimum NIST pour le facteur unique ;
  - longueur minimale 8 caractères UNIQUEMENT en DEMO lorsque la MFA est
    effectivement obligatoire sur tous les parcours d'accès authentifié
    (`is_demo` et `mfa_required_all`) ;
  - longueur maximale 256 (garde-fou : hachage Argon2 borné) ;
  - aucune règle de composition imposée (compatible gestionnaires et phrases
    de passe, espaces et Unicode acceptés) ;
  - rejet des mots de passe courants ou contextuels par liste locale
    (respectueux de la confidentialité : aucun appel externe, aucun hash
    transmis — contrairement à un contrôle distant) ;
  - rejet des mots de passe contenant l'identifiant de messagerie ;
  - aucun changement périodique arbitraire imposé.

Les hashes EXISTANTS restent vérifiables sans modification (compatibilité
Argon2id) ; leur montée en paramètres est assurée au prochain succès de
connexion (voir `needs_rehash` dans `app/core/security.py`).
"""

from __future__ import annotations

from app.core.config import settings

MAX_PASSWORD_LENGTH = 256

# Longueur minimale par défaut (LIVE) : 15 caractères.
MIN_PASSWORD_LENGTH = 15

# Longueur minimale réduite autorisée uniquement en DEMO avec MFA obligatoire
# sur tous les parcours d'accès authentifié.
MIN_PASSWORD_LENGTH_DEMO_MFA = 8

# Mots de passe courants, contextuels ou historiquement utilisés — TOUS PUBLICS
# (listes usuelles + contexte produit). Aucun secret : committable sans risque.
# Comparaison insensible à la casse, espaces de bordure ignorés.
COMMON_PASSWORDS = frozenset({
    # Historique produit (interdits explicitement, R-03).
    "admin@2026", "admin2026", "admin@compta.ma",
    # Contexte produit et locale.
    "lacompta", "lacompta.ma", "compta", "compta.ma", "comptable",
    "comptabilite", "maroc", "morocco", "casablanca", "rabat", "tva2026",
    "formation", "demo123", "demo2026",
    # Classiques internationaux et francophones.
    "password", "password1", "password123", "passw0rd", "motdepasse",
    "mot-de-passe", "motdepasse123", "123456", "12345678", "123456789",
    "1234567890", "111111", "123123", "654321", "azerty", "azerty123",
    "qwerty", "qwerty123", "abc123", "letmein", "welcome", "welcome123",
    "monkey", "dragon", "master", "jesus", "superman", "princess",
    "admin123", "root123", "test123", "test1234", "changeme", "changez-moi",
    "iloveyou", "jesuis", "bonjour", "soleil", "football", "donald",
})


def _normalize(candidate: str) -> str:
    return (candidate or "").strip().lower()


def minimum_password_length() -> int:
    """Longueur minimale effective selon l'environnement.

    8 caractères uniquement en DEMO lorsque la MFA est effectivement obligatoire
    sur tous les parcours d'accès authentifié (`is_demo` et `mfa_required_all`).
    Sinon 15 caractères (politique LIVE inchangée).
    """
    if settings.is_demo and settings.mfa_required_all:
        return MIN_PASSWORD_LENGTH_DEMO_MFA
    return MIN_PASSWORD_LENGTH


def validate_new_password(
    password: str,
    *,
    email: str | None = None,
    full_name: str | None = None,
    min_length: int | None = None,
) -> list[str]:
    """Valide un mot de passe candidat. Retourne la liste des rejets (vide = accepté)."""
    rejets: list[str] = []
    if not password or not password.strip():
        return ["Le mot de passe ne doit pas être vide."]
    longueur_min = max(minimum_password_length(), min_length or 0)
    if len(password) < longueur_min:
        rejets.append(
            f"Le mot de passe doit contenir au moins {longueur_min} caractères "
            "(les phrases de passe longues sont recommandées)."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        rejets.append(
            f"Le mot de passe doit contenir au plus {MAX_PASSWORD_LENGTH} caractères."
        )
    normalise = _normalize(password)
    if normalise in COMMON_PASSWORDS:
        rejets.append("Ce mot de passe est trop courant : choisissez-en un autre.")
    if email:
        local = _normalize(email).split("@")[0]
        if len(local) >= 4 and local in normalise:
            rejets.append("Le mot de passe ne doit pas contenir votre identifiant.")
        if normalise == _normalize(email):
            rejets.append("Le mot de passe ne doit pas être votre adresse e-mail.")
    if full_name:
        for morceau in _normalize(full_name).replace("-", " ").split():
            if len(morceau) >= 4 and morceau in normalise:
                rejets.append("Le mot de passe ne doit pas contenir votre nom.")
                break
    return rejets
