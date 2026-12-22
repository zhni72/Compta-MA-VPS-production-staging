"""Socle de l'interface web (Jinja2) : session par cookie, filtres, aides.

L'interface graphique s'appuie sur les MEMES services que l'API
(`app/services`) : aucune logique metier n'est dupliquee, seule la presentation
change. Le style vise les standards des logiciels de gestion (Sage, Ciel) :
bandeau, navigation laterale, fil d'Ariane, tableaux denses, format francais.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path
from typing import Any
from types import SimpleNamespace

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core.access_policy import WEB_ACTION_ROLES
from app.core.workspace_policy import accessible_company_ids, can_access, effective_roles, is_platform_admin
from app.core.config import settings
from app.core.security import decode_token, decode_token_unverified
from app.db.session import get_db
from app.models import Company, User
from app.services.sessions import (
    MfaRequired,
    MustEnrollMfa,
    SessionRefused,
    revoke_session,
    validate_session,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_COOKIE = "compta_session"
COMPANY_COOKIE = "compta_company"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Filtres d'affichage (format marocain : espace pour les milliers, virgule)
# ---------------------------------------------------------------------------
def format_money(value: Any, currency: str = "DH") -> str:
    """1234567.5 -> '1 234 567,50 DH'."""
    if value is None:
        return f"0,00 {currency}"
    montant = Decimal(str(value))
    rendu = f"{montant:,.2f}".replace(",", " ").replace(".", ",")
    return f"{rendu} {currency}"


def format_amount(value: Any) -> str:
    """Montant sans devise (tableaux)."""
    if value is None:
        return "0,00"
    return f"{Decimal(str(value)):,.2f}".replace(",", " ").replace(".", ",")


def format_date(value: Any) -> str:
    """18/09/2026."""
    if not value:
        return ""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    return str(value)


def format_quantity(value: Any) -> str:
    if value is None:
        return "0"
    texte = f"{Decimal(str(value)):,.3f}".rstrip("0").rstrip(".")
    return texte.replace(",", " ").replace(".", ",") or "0"


def format_casablanca(value):
    if value is None:
        return "—"
    utc = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return utc.astimezone(ZoneInfo("Africa/Casablanca")).strftime("%d/%m/%Y %H:%M %Z")


templates.env.filters["casablanca_datetime"] = format_casablanca
templates.env.filters["money"] = format_money
templates.env.filters["amount"] = format_amount
templates.env.filters["date_fr"] = format_date
templates.env.filters["qte"] = format_quantity


# ---------------------------------------------------------------------------
# Libelles des statuts (interface 100 % francaise)
# ---------------------------------------------------------------------------
STATUS_LABELS = {
    "draft": "Brouillon",
    "validated": "Validée",
    "partially_paid": "Partiellement réglée",
    "paid": "Réglée",
    "cancelled": "Annulée",
    "open": "Ouvert",
    "closed": "Clôturé",
    "locked": "Verrouillé",
}
STATUS_BADGES = {
    "draft": "badge-grey",
    "validated": "badge-blue",
    "partially_paid": "badge-orange",
    "paid": "badge-green",
    "cancelled": "badge-red",
    "open": "badge-green",
    "closed": "badge-orange",
    "locked": "badge-red",
}
ROLE_LABELS_WEB = {
    "ADMIN": "Administrateur",
    "EXPERT_COMPTABLE": "Expert-comptable",
    "COMPTABLE": "Comptable",
    "CAISSIER": "Caissier",
    "COMMERCIAL": "Commercial",
    "LECTEUR": "Lecteur / Auditeur",
}
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
templates.env.globals["STATUS_BADGES"] = STATUS_BADGES
templates.env.globals["ROLE_LABELS_WEB"] = ROLE_LABELS_WEB


# ---------------------------------------------------------------------------
# Authentification web (cookie HttpOnly contenant le jeton JWT)
# ---------------------------------------------------------------------------
class NotAuthenticated(Exception):
    """Levee lorsqu'aucune session web valide n'est presente."""


class NotAuthorized(Exception):
    """Levee lorsqu'un utilisateur n'a pas le role requis."""


class NoAccessibleCompany(NotAuthorized):
    """No accounting dossier is currently accessible to the authenticated user."""


class DossierSelectionDenied(NotAuthorized):
    """The requested dossier is outside the current authorization scope."""


class WorkspaceConfirmationRequired(NotAuthorized):
    """Safe message for missing or failed proof on a sensitive workspace action."""


class TrainingConfirmationRequired(NotAuthorized):
    """An elevated pedagogical action needs recent confirmation."""


class MustEnroll(Exception):
    """Levee lorsqu'un privilégié doit enrôler son second facteur (MFA)."""


MFA_PENDING_COOKIE = "compta_mfa_pending"
MFA_PENDING_MAX_AGE = 5 * 60  # 5 minutes (jeton d'attente MFA)

# LAC-DEMO-FINAL-04 : confirmation de session signée (5 min max, liée au jti).
# Nom déclaré ici pour que la déconnexion et la connexion puissent l'effacer
# sans importer `app.web.confirmation` (qui dépend de ce module).
CONFIRMATION_COOKIE = "compta_confirmation"


def login_user(response: HTMLResponse, token: str) -> None:
    """Ouvre la session web (cookie HttpOnly, SameSite=Lax).

    LAC-IAM-01 : le jeton provient d'une session adossée (`create_session`).
    LAC-DEMO-FINAL-04 : une confirmation de session ne survit pas à une
    nouvelle connexion (donc jamais à un changement de compte).
    """
    response.delete_cookie(CONFIRMATION_COOKIE)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=not settings.debug,
        max_age=settings.access_token_expire_minutes * 60,
    )


def set_mfa_pending_cookie(response: HTMLResponse, token: str) -> None:
    """Pose le cookie d'attente MFA (5 min, HttpOnly, jamais une session)."""
    response.set_cookie(
        MFA_PENDING_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=not settings.debug,
        max_age=MFA_PENDING_MAX_AGE,
    )


def clear_mfa_pending_cookie(response: HTMLResponse) -> None:
    response.delete_cookie(MFA_PENDING_COOKIE)


def logout_user(response: HTMLResponse, db: Session, token: str | None = None) -> None:
    """Ferme la session web : cookie supprimé + session révoquée en base."""
    if token:
        payload = decode_token_unverified(token)  # signature verified, even for expired JWT
        if payload and payload.get("jti"):
            revoke_session(db, str(payload["jti"]), "logout")
    response.delete_cookie(SESSION_COOKIE)
    response.delete_cookie(COMPANY_COOKIE)
    response.delete_cookie(CONFIRMATION_COOKIE)
    from app.web.read_period import COOKIE as READ_PERIOD_COOKIE
    response.delete_cookie(READ_PERIOD_COOKIE)


def get_web_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Utilisateur connecte (session adossée) ; sinon redirection /connexion."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise NotAuthenticated()
    try:
        payload = decode_token(token)
    except Exception as exc:  # jeton invalide ou expire
        raise NotAuthenticated() from exc
    try:
        user, _ = validate_session(db, payload)
    except MustEnrollMfa as exc:
        raise MustEnroll() from exc
    except SessionRefused as exc:
        raise NotAuthenticated() from exc
    request.state.verified_identity = SimpleNamespace(id=user.id, full_name=user.full_name)
    return user


def etat_session_web(request: Request, db: Session) -> str:
    """État réel de la session portée par le cookie `compta_session`.

    LAC-IAM-02 §S01 : **la présence du cookie ne vaut pas authentification**.
    Valeurs retournées :

    - ``"ok"`` : session adossée valide, second facteur validé (ou non exigé) ;
    - ``"enroll"`` : session valide mais enrôlement MFA obligatoire ;
    - ``"mfa"`` : session valide mais second facteur non validé ;
    - ``"none"`` : cookie absent, illisible, expiré, révoqué ou compte bloqué.

    Utilisé par `/connexion` pour éviter la boucle 303
    `/connexion` → `/` → `/connexion` qui survenait quand un cookie résiduel
    (session de transition `mfa_passed=False` après enrôlement) était pris pour
    une authentification valide.
    """
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return "none"
    try:
        payload = decode_token(token)
    except Exception:  # noqa: BLE001 - jeton illisible/expiré = pas de session
        return "none"
    try:
        validate_session(db, payload)
    except MustEnrollMfa:
        return "enroll"
    except MfaRequired:
        return "mfa"
    except SessionRefused:
        return "none"
    except Exception:  # noqa: BLE001 - repli : aucune confiance dans le cookie
        return "none"
    return "ok"


def get_enrollment_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Utilisateur authentifié autorisé à (ré)enrôler son second facteur.

    Identique à `get_web_user` mais sans la redirection d'enrôlement (évite
    la boucle) : tous les autres contrôles (révocation, expirations, compte,
    inactivité) restent exigés. Utilisé aussi pour le dossier courant, dont
    la résolution ne dépend pas de l'enrôlement.
    """
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise NotAuthenticated()
    try:
        payload = decode_token(token)
    except Exception as exc:
        raise NotAuthenticated() from exc
    try:
        user, _ = validate_session(db, payload)
        request.state.verified_identity = SimpleNamespace(id=user.id, full_name=user.full_name)
    except MustEnrollMfa:
        try:
            user_id = int((payload or {}).get("sub", 0))
        except (TypeError, ValueError) as exc:
            raise NotAuthenticated() from exc
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            raise NotAuthenticated()
    except SessionRefused as exc:
        raise NotAuthenticated() from exc
    return user


def get_web_company(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_enrollment_user),
) -> Company | None:
    """Dossier actif, vérifié contre les affectations à chaque requête."""
    assigned = accessible_company_ids(db, user.id)
    cookie = request.cookies.get(COMPANY_COOKIE)
    if cookie and cookie.isascii() and cookie.isdigit() and len(cookie) <= 10:
        wanted = int(cookie)
        if wanted in assigned:
            return db.get(Company, wanted)
    if cookie:
        if not assigned:
            raise NoAccessibleCompany()
        raise DossierSelectionDenied()
    if assigned:
        return db.get(Company, min(assigned))
    if is_platform_admin(db, user.id):
        return None
    raise NoAccessibleCompany()


def get_personal_company(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_web_user),
) -> Company | None:
    """Optional display context ONLY for identity pages; never grants dossier access."""
    try:
        return get_web_company(request, db, user)
    except NotAuthorized:
        return None


def safe_internal_destination(value: str | None) -> str:
    from urllib.parse import unquote
    target = value or "/"
    decoded = unquote(target)
    if (not target.startswith("/") or decoded.startswith("//")
            or "\\" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded)):
        return "/"
    return target


def docs_enabled() -> bool:
    """Documentation OpenAPI active uniquement hors exposition publique.

    Désactivée en ``production`` et sur DEMO (``is_demo``) : /docs, /redoc et
    /openapi.json retournent 404. Conservée en développement / test.
    """
    return settings.environment != "production" and not settings.is_demo


def csrf_token_for_jti(jti: str) -> str:
    """Jeton CSRF signé lié à une session (`HMAC(SECRET, 'csrf:<jti>')`).

    Mécanisme signé équivalent au jeton synchroniseur (OWASP CSRF Prevention
    Cheat Sheet) : lié à la session, imprévisible, vérifiable sans état.
    """
    return hmac.new(
        settings.secret_key.encode(), f"csrf:{jti}".encode(), hashlib.sha256
    ).hexdigest()


def csrf_token_for_request(request: Request) -> str:
    """Jeton CSRF attendu pour la requête (session, sinon attente MFA)."""
    for cookie in (SESSION_COOKIE, MFA_PENDING_COOKIE):
        token = request.cookies.get(cookie)
        if not token:
            continue
        payload = decode_token_unverified(token)
        jti = (payload or {}).get("jti")
        if jti:
            return csrf_token_for_jti(str(jti))
    return ""


def csrf_token_public(jeton: str) -> str:
    """Preuve CSRF d'un formulaire public SANS session (IAM-R06).

    `HMAC(SECRET_KEY, 'csrf:public:<empreinte du jeton>')` : imprévisible sans
    le secret serveur, lié au lien reçu par le destinataire (donc à la victime
    potentielle) et jamais réutilisable pour un autre lien. Complète le
    contrôle `Origin`/`Referer` déjà appliqué aux POST publics : un tiers ne
    peut pas faire confirmer une adresse à l'insu du destinataire (OWASP CSRF
    Prevention Cheat Sheet, parcours sans cookie).
    """
    empreinte = hashlib.sha256((jeton or "").encode("utf-8")).hexdigest()
    return hmac.new(
        settings.secret_key.encode(), f"csrf:public:{empreinte}".encode(), hashlib.sha256
    ).hexdigest()


def csrf_public_valide(jeton: str, soumis: str) -> bool:
    """Vérifie la preuve CSRF publique d'un formulaire porté par un jeton."""
    if not jeton or not (soumis or "").strip():
        return False
    return hmac.compare_digest(soumis.strip(), csrf_token_public(jeton))


async def valid_csrf(request: Request) -> bool:
    """Vérifie la preuve CSRF (champ `csrf_token` ou en-tête `X-CSRF-Token`).

    Lecture sur le corps brut MIS EN CACHE (`request.body()`) : contrairement
    à `request.form()`, elle ne consomme pas le flux pour les handlers aval
    (constaté sur Starlette 1.7 : `form()` en middleware vide le formulaire).
    """
    import re
    from urllib.parse import parse_qsl

    expected = csrf_token_for_request(request)
    if not expected:
        return False
    header = (request.headers.get("x-csrf-token") or "").strip()
    if header:
        return hmac.compare_digest(header, expected)
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        body = await request.body()
    except Exception:  # noqa: BLE001 - corps illisible : refus prudent
        return False
    submitted = ""
    if "multipart" in content_type:
        # Partie `csrf_token` d'un corps multipart (valeur hexadécimale) :
        # extraction ciblée sans parser complet (le handler aval parse à son tour).
        match = re.search(rb'name="csrf_token"\r\n\r\n([0-9a-fA-F]{1,128})\r\n', body)
        if match:
            submitted = match.group(1).decode("ascii", errors="ignore")
    elif "form" in content_type or not content_type:
        try:
            fields = parse_qsl(body.decode("utf-8", errors="ignore"), keep_blank_values=True)
        except Exception:  # noqa: BLE001 - corps non décodable : refus
            return False
        for nom, valeur in fields:
            if nom == "csrf_token":
                submitted = valeur.strip()
                break
    else:
        return False
    if not submitted:
        return False
    return hmac.compare_digest(submitted, expected)


def is_safe_origin(request: Request) -> bool:
    """Contrôle Origin/Referer pour les POST web (anti-CSRF, OWASP).

    - ``Origin`` présent : son hôte doit égaler l'hôte requis ;
    - sinon ``Referer`` présent : son hôte doit égaler l'hôte requis ;
    - ni l'un ni l'autre (client non navigateur, curl, tests) : accepté,
      la protection repose alors sur SameSite=Lax + session HttpOnly.
    """
    from urllib.parse import urlparse

    host = (request.headers.get("host") or "").split(",")[0].strip().lower()
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        try:
            if (urlparse(origin).netloc or "").lower() != host:
                return False
        except Exception:  # noqa: BLE001 - en-tête mal formé : refus prudent
            return False
        return True
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        try:
            if (urlparse(referer).netloc or "").lower() != host:
                return False
        except Exception:  # noqa: BLE001 - en-tête mal formé : refus prudent
            return False
    return True


def require_role(user: User, *codes: str) -> None:
    """Legacy appel sans dossier: réservé à l'administration plateforme."""
    db = object_session(user)
    if db is None or codes != ('ADMIN',) or not is_platform_admin(db, user.id):
        raise NotAuthorized()


WEB_WRITE_ROLES = ("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE", "CAISSIER", "COMMERCIAL")


def ensure_can_write(user: User, company: Company | None) -> None:
    db = object_session(user)
    if db is None or company is None or not can_access(db, user.id, company.id, *WEB_WRITE_ROLES):
        raise NotAuthorized()


def exiger_ecriture(user: User = Depends(get_web_user), company: Company | None = Depends(get_web_company)) -> None:
    ensure_can_write(user, company)


def exiger_action(action: str):
    if action == 'admin':
        def platform_dependency(user: User = Depends(get_web_user), db: Session = Depends(get_db)) -> None:
            if not is_platform_admin(db, user.id):
                raise NotAuthorized()
        return platform_dependency
    def dependency(user: User = Depends(get_web_user), company: Company | None = Depends(get_web_company), db: Session = Depends(get_db)) -> None:
        if company is None or not can_access(db, user.id, company.id, *WEB_ACTION_ROLES.get(action, ())):
            raise NotAuthorized()
    return dependency


def _template_action(user, action, company):
    db = object_session(user) if user is not None else None
    if db is None:
        return False
    if action == 'admin':
        return is_platform_admin(db, user.id)
    return company is not None and can_access(db, user.id, company.id, *WEB_ACTION_ROLES.get(action, ()))


templates.env.globals['can_web_action'] = lambda user, action: False


def render(
    request: Request,
    template: str,
    *,
    user: User | None = None,
    company: Company | None = None,
    title: str = "",
    active: str = "",
    **context: Any,
) -> HTMLResponse:
    """Rend un gabarit avec le contexte commun (utilisateur, dossier, messages)."""
    from app.core.password_policy import minimum_password_length
    from app.web.notifications import read_notice
    notice, notice_level = read_notice(request)
    message = context.pop("msg", None)
    level = context.pop("level", None) or ("success" if message else notice_level)
    message = message or notice
    if level not in {"success", "info", "warning", "error"}:
        level = "info"
    from app.services.workspace_admin import managed_organizations
    from app.models import FiscalYear
    from app.services.training import active_delegation, visible_spaces
    db = object_session(user) if isinstance(user, User) else None
    authenticated = bool(db is not None and context.get("personal_menu_available", True))
    platform = bool(authenticated and is_platform_admin(db, user.id))
    managed = managed_organizations(db, user.id) if authenticated else []
    workspace_admin = bool(platform or managed)
    roles = effective_roles(db, user.id, company.id) if authenticated and company is not None else ()
    dossiers = []
    fiscal_years = []
    if authenticated:
        dossiers = list(db.scalars(select(Company).where(Company.id.in_(accessible_company_ids(db, user.id))).order_by(Company.name)))
        if roles:
            fiscal_years = list(db.scalars(select(FiscalYear.year).where(FiscalYear.company_id == company.id).order_by(FiscalYear.year.desc())))
    from app.web.read_period import preferred_year
    workspace_preference = preferred_year(request, db, company, fiscal_years) if fiscal_years else None
    # LAC-DEMO-FINAL-06 : une habilitation pédagogique active ouvre l'espace formateur
    # même avant la première formation (le brouillon n'est pas encore « visible »).
    formation_available = bool(authenticated and settings.is_demo and (
        platform or visible_spaces(db, user.id) or active_delegation(db, user.id) is not None))
    organization_label = None
    organization_logo = None
    company_logo = None
    company_logo_edit = False
    if authenticated:
        from app.models.workspace import Organization, OrganizationLogo, CompanyLogo
        org = db.get(Organization, company.organization_id) if roles else (managed[0] if len(managed) == 1 else None)
        if org is not None and org.kind in ('enterprise', 'cabinet'):
            organization_label = org.name
            if db.scalar(select(OrganizationLogo.organization_id).where(OrganizationLogo.organization_id == org.id)) is not None:
                organization_logo = f'/branding/organization/{org.id}.png'
        if roles and org is not None and org.kind in ('enterprise', 'cabinet'):
            if db.scalar(select(CompanyLogo.company_id).where(CompanyLogo.company_id == company.id)) is not None:
                company_logo = f'/branding/company/{company.id}.png'
            company_logo_edit = bool((settings.is_demo or settings.environment == 'test') and (platform or can_access(db, user.id, company.id, 'ADMIN', 'EXPERT_COMPTABLE')))
    # Error handler may run after dependency teardown. Display only the verified name,
    # never infer roles or access to a dossier from a cookie or an error target.
    if user is None and template == "erreur.html":
        user = getattr(request.state, "verified_identity", None)
    from app.services.identity_display import identity_display
    identity_view = identity_display(db, user) if authenticated else None
    return templates.TemplateResponse(
        request,
        template,
        {
            "app_name": settings.app_name,
            "is_demo": settings.is_demo,
            "docs_enabled": docs_enabled(),
            "csrf_token": csrf_token_for_request(request),
            "live_signup_enabled": settings.live_signup_enabled,
            "mfa_required_all": settings.mfa_required_all,
            "password_min_length": minimum_password_length(),
            "devise": settings.currency,
            "user": user,
            "workspace_admin": workspace_admin,
            "workspace_platform_admin": platform,
            "workspace_role_codes": roles,
            "identity_view": identity_view,
            "workspace_org_manager": bool(managed and not platform),
            "workspace_dossiers": dossiers,
            "workspace_years": fiscal_years,
            "workspace_preference": workspace_preference,
            "workspace_read_year": getattr(request.state, "read_year", None),
            "organization_label": organization_label,
            "organization_logo": organization_logo,
            "company_logo": company_logo,
            "company_logo_edit": company_logo_edit,
            "workspace_formation_available": formation_available,
            "workspace_accounting_available": bool(roles),
            "can_web_action": lambda u, action: authenticated and _template_action(u, action, company),
            "company": company,
            "title": title,
            "active": active,
            "msg": message,
            "level": level,
            **context,
        },
    )