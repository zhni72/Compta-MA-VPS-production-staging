"""Contenus des notifications LACOMPTA (français, texte + HTML, CSS inline).

Huit notifications autorisées (§7B) : vérification d'e-mail, confirmation de
demande, invitation/activation, refus, réinitialisation, changement sensible,
expiration/renouvellement, alertes de sécurité. Aucun mot de passe transmis.
Liens construits depuis `PUBLIC_BASE_URL` approuvée (`mailer.public_url`).
"""

from __future__ import annotations

from app.services.mailer import public_url

_STYLE = (
    "font-family:Arial,Helvetica,sans-serif;color:#1a1a1a;max-width:560px;"
    "margin:0 auto;padding:16px;line-height:1.5"
)
_BOUTON = (
    "display:inline-block;background:#1b3a5c;color:#ffffff;text-decoration:none;"
    "padding:10px 18px;border-radius:4px;margin:12px 0"
)
_PIED = (
    "<hr><p style='font-size:12px;color:#666'>LACOMPTA — comptabilité marocaine "
    "(CGNC). Message automatique, merci de ne pas répondre. Environnement de "
    "formation : données fictives, sans valeur comptable ni fiscale.</p>"
)
_PIED_TEXTE = (
    "\n\n--\nLACOMPTA — comptabilité marocaine (CGNC). "
    "Message automatique, merci de ne pas répondre."
)


def _html(titre: str, corps: str) -> str:
    return f"<div style='{_STYLE}'><h2>{titre}</h2>{corps}{_PIED}</div>"


def verification_email(prenom: str, token: str) -> tuple[str, str, str]:
    """Vérification d'adresse (demande d'accès)."""
    lien = public_url(f"/verifier-email?token={token}")
    objet = "LACOMPTA — Vérifiez votre adresse e-mail"
    texte = (
        f"Bonjour {prenom},\n\nMerci de confirmer votre adresse e-mail pour votre "
        f"demande d'accès LACOMPTA (lien valable 24 heures) :\n{lien}\n\n"
        f"Si vous n'êtes pas à l'origine de cette demande, ignorez ce message."
        f"{_PIED_TEXTE}"
    )
    html = _html("Vérifiez votre adresse e-mail",
                 f"<p>Bonjour {prenom},</p><p>Merci de confirmer votre adresse pour "
                 f"votre demande d'accès (lien valable 24 heures)&nbsp;:</p>"
                 f"<p><a style='{_BOUTON}' href='{lien}'>Vérifier mon e-mail</a></p>"
                 f"<p>Si vous n'êtes pas à l'origine de cette demande, ignorez ce message.</p>")
    return objet, texte, html


def demande_confirmee(prenom: str) -> tuple[str, str, str]:
    """Accusé de réception après vérification (en attente de validation)."""
    objet = "LACOMPTA — Demande d'accès bien reçue"
    texte = (
        f"Bonjour {prenom},\n\nVotre adresse est vérifiée et votre demande d'accès "
        f"est transmise à l'administrateur pour validation. Vous recevrez une "
        f"invitation par e-mail en cas d'approbation.{_PIED_TEXTE}"
    )
    html = _html("Demande bien reçue",
                 f"<p>Bonjour {prenom},</p><p>Votre adresse est vérifiée et votre "
                 f"demande est transmise à l'administrateur. Vous recevrez une "
                 f"invitation en cas d'approbation.</p>")
    return objet, texte, html


def invitation(prenom: str, token: str, role_label: str) -> tuple[str, str, str]:
    """Invitation sécurisée (définition du mot de passe, 24 h)."""
    lien = public_url(f"/invitation?token={token}")
    objet = "LACOMPTA — Votre invitation d'accès"
    texte = (
        f"Bonjour {prenom},\n\nVotre demande d'accès LACOMPTA est approuvée "
        f"(profil : {role_label}). Définissez votre mot de passe (15 caractères "
        f"minimum) via ce lien valable 24 heures :\n{lien}{_PIED_TEXTE}"
    )
    html = _html("Votre invitation d'accès",
                 f"<p>Bonjour {prenom},</p><p>Votre demande est approuvée "
                 f"(profil : {role_label}). Définissez votre mot de passe (15 caractères "
                 f"minimum)&nbsp;:</p><p><a style='{_BOUTON}' href='{lien}'>Activer mon compte</a></p>")
    return objet, texte, html


def demande_refusee(prenom: str, motif: str) -> tuple[str, str, str]:
    """Notification de refus motivé."""
    objet = "LACOMPTA — Suite de votre demande d'accès"
    texte = (
        f"Bonjour {prenom},\n\nVotre demande d'accès LACOMPTA n'a pas pu aboutir. "
        f"Motif : {motif}\n\nVous pouvez déposer une nouvelle demande si votre "
        f"situation évolue.{_PIED_TEXTE}"
    )
    html = _html("Suite de votre demande",
                 f"<p>Bonjour {prenom},</p><p>Votre demande n'a pas pu aboutir. "
                 f"Motif : {motif}</p><p>Vous pouvez déposer une nouvelle demande si "
                 f"votre situation évolue.</p>")
    return objet, texte, html


def reinitialisation(prenom: str, token: str) -> tuple[str, str, str]:
    """Lien de réinitialisation (30 minutes, usage unique)."""
    lien = public_url(f"/reinitialiser?token={token}")
    objet = "LACOMPTA — Réinitialisation de votre mot de passe"
    texte = (
        f"Bonjour {prenom},\n\nUne réinitialisation a été demandée pour votre compte "
        f"(lien valable 30 minutes, usage unique) :\n{lien}\n\nSi vous n'êtes pas à "
        f"l'origine de cette demande, ignorez ce message et prévenez votre "
        f"administrateur.{_PIED_TEXTE}"
    )
    html = _html("Réinitialisation du mot de passe",
                 f"<p>Bonjour {prenom},</p><p>Une réinitialisation a été demandée "
                 f"(lien valable 30 minutes, usage unique)&nbsp;:</p>"
                 f"<p><a style='{_BOUTON}' href='{lien}'>Choisir un nouveau mot de passe</a></p>"
                 f"<p>Si vous n'êtes pas à l'origine de cette demande, ignorez ce "
                 f"message et prévenez votre administrateur.</p>")
    return objet, texte, html


def changement_sensible(prenom: str, detail: str) -> tuple[str, str, str]:
    """Notification après changement sensible (mot de passe, MFA, suspension…)."""
    objet = "LACOMPTA — Sécurité de votre compte"
    texte = (
        f"Bonjour {prenom},\n\n{detail}\n\nSi vous n'êtes pas à l'origine de ce "
        f"changement, contactez immédiatement votre administrateur.{_PIED_TEXTE}"
    )
    html = _html("Sécurité de votre compte",
                 f"<p>Bonjour {prenom},</p><p>{detail}</p><p>Si vous n'êtes pas à "
                 f"l'origine de ce changement, contactez immédiatement votre "
                 f"administrateur.</p>")
    return objet, texte, html


def expiration(prenom: str, date_fin: str) -> tuple[str, str, str]:
    """Expiration ou renouvellement du compte."""
    objet = "LACOMPTA — Expiration de votre accès"
    texte = (
        f"Bonjour {prenom},\n\nVotre accès LACOMPTA expire le {date_fin}. Contactez "
        f"votre administrateur pour un renouvellement.{_PIED_TEXTE}"
    )
    html = _html("Expiration de votre accès",
                 f"<p>Bonjour {prenom},</p><p>Votre accès expire le {date_fin}. "
                 f"Contactez votre administrateur pour un renouvellement.</p>")
    return objet, texte, html


def alerte_securite(prenom: str, detail: str) -> tuple[str, str, str]:
    """Alerte de sécurité (tentatives répétées, révocation, réinitialisation MFA…)."""
    objet = "LACOMPTA — Alerte de sécurité"
    texte = (
        f"Bonjour {prenom},\n\n{detail}\n\nSi vous ne reconnaissez pas cette "
        f"activité, changez votre mot de passe et prévenez votre administrateur."
        f"{_PIED_TEXTE}"
    )
    html = _html("Alerte de sécurité",
                 f"<p>Bonjour {prenom},</p><p>{detail}</p><p>Si vous ne reconnaissez "
                 f"pas cette activité, changez votre mot de passe et prévenez votre "
                 f"administrateur.</p>")
    return objet, texte, html
