"""Application FastAPI Compta MA - comptabilite marocaine (CGNC / CGI).

Deux interfaces sur la meme application :

1. **Interface graphique** (francais, Jinja2) : http://127.0.0.1:8000/
   Tableau de bord, factures, ecritures, etats comptables, TVA, parametres.
2. **API REST** (JSON) : http://127.0.0.1:8000/docs - pour les integrations.

Lancement :
    python -m app.db.seed --create-tables
    uvicorn app.main:app --reload
"""

from __future__ import annotations

from urllib.parse import quote
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError
from jwt import PyJWTError

from app.core.security import decode_token
from app.db.session import session_scope
from app.services.sessions import SessionRefused, validate_session

from app.api.routers import (
    accounts,
    assets,
    audit,
    auth,
    companies,
    entries,
    fiscal,
    greffe,
    invoices,
    liasse,
    parties,
    payroll,
    reports,
    stocks,
    vat,
)
from app.core.config import settings
from app.web import routes as web
from app.web import ecrans_lecture as web_lecture
from app.web import mfa as web_mfa
from app.web import demandes as web_demandes
from app.web import workspaces as web_workspaces
from app.web import training as web_training
from app.web import branding as web_branding
from app.web import lms as web_lms
from app.web.deps import (
    MFA_PENDING_COOKIE,
    SESSION_COOKIE,
    STATIC_DIR,
    MustEnroll,
    NotAuthenticated,
    NotAuthorized,
    NoAccessibleCompany,
    DossierSelectionDenied,
    TrainingConfirmationRequired,
    WorkspaceConfirmationRequired,
    docs_enabled,
    is_safe_origin,
    render,
    valid_csrf,
)

DESCRIPTION = """
Application de comptabilite marocaine (CGNC / PCGE) inspiree des logiciels de type Sage.

**Interface graphique** (en francais) : `/` - tableau de bord, clients et fournisseurs,
factures de vente et d'achat, reglements, saisie des ecritures, plan comptable,
balance generale, grand livre, CPC, bilan, declaration de TVA, parametres de la
societe et des exercices.

**API REST** documentee ici : authentification JWT, societes, comptes, tiers,
factures, ecritures, TVA et etats comptables, pour les integrations et les tests.
Elle est montee **sous le prefixe `/api`** (`/api/auth/token`, `/api/invoices`...)
afin de ne jamais entrer en collision avec les ecrans de l'interface.

**Multi-utilisateurs** : utilisateurs, roles (RBAC), exercices clotures ou
verrouilles et piste d'audit sont en place ; le passage de SQLite (mono-poste) a
PostgreSQL (serveur) se fait par la seule variable `DATABASE_URL`.
"""

# Documentation OpenAPI désactivée en exposition publique (LAC-DEMO-06, §D) :
# /docs, /redoc et /openapi.json n'existent pas en production ni sur DEMO.
_DOCS_OFF = not docs_enabled()

app = FastAPI(
    title=settings.app_name,
    version="0.2.0",
    description=DESCRIPTION,
    docs_url=None if _DOCS_OFF else "/docs",
    redoc_url=None if _DOCS_OFF else "/redoc",
    openapi_url=None if _DOCS_OFF else "/openapi.json",
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- En-têtes de sécurité + garde docs + anti-CSRF Origin (LAC-DEMO-06) --------
_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)
_DOC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Formulaires PUBLICS porteurs de leur propre preuve CSRF liée au lien e-mail
# (`csrf_token_public`, HMAC du jeton reçu) : le contrôle de session ne s'y
# applique pas, sinon un utilisateur déjà connecté qui clique le lien de
# vérification présenterait deux preuves incompatibles dans le même champ
# `csrf_token` (403 systématique). La route vérifie sa preuve avant tout effet.
_CSRF_SANS_SESSION = frozenset({"/verifier-email"})


@app.middleware("http")
async def _securite_publique(request: Request, call_next):
    """Garde dynamique exposition publique (docs + CSRF Origin + en-têtes)."""
    path = request.url.path or "/"
    # 1) Documentation technique : 404 hors dev/test (défense en profondeur,
    #    dynamique pour rester testable ; la désactivation statique ci-dessus
    #    s'applique aussi au démarrage en production / DEMO).
    if path in _DOC_PATHS or path.startswith("/docs/"):
        if not docs_enabled():
            return HTMLResponse("Not Found", status_code=404)
    # 2) Anti-CSRF sur la surface web non-API (les clients API portent un
    #    Bearer explicite et ne sont pas concernés) : Origin/Referer en défense
    #    complémentaire + jeton signé lié à la session dès qu'un cookie
    #    d'authentification ambiante est présent (formulaires publics sans
    #    session : contrôle Origin uniquement, sans preuve exigible).
    if request.method in _UNSAFE_METHODS and not path.startswith("/api/"):
        if not is_safe_origin(request):
            return await _early_error_403(request, "Origine de la requête refusée. Revenez à votre session et réessayez.")
        if request.cookies.get(SESSION_COOKIE) or request.cookies.get(MFA_PENDING_COOKIE):
            if path not in _CSRF_SANS_SESSION and not await valid_csrf(request):
                return await _early_error_403(request, "La preuve de sécurité du formulaire (CSRF) est manquante ou expirée. Actualisez la page.")
    response = await call_next(request)
    # 3) En-têtes de sécurité (OWASP Secure Headers ; HSTS posé par Nginx en HTTPS).
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault("Content-Security-Policy", _CSP)
    return response


@app.exception_handler(NotAuthenticated)
async def _rediriger_vers_connexion(
    request: Request, exc: NotAuthenticated
) -> RedirectResponse:
    """Session absente ou expiree : retour a l'ecran de connexion."""
    destination = quote(request.url.path, safe="/")
    return RedirectResponse(f"/connexion?next={destination}", status_code=303)


@app.exception_handler(MustEnroll)
async def _rediriger_vers_enrolement(
    request: Request, exc: MustEnroll
) -> RedirectResponse:
    """Privilégié sans second facteur : enrôlement MFA obligatoire."""
    return RedirectResponse("/mfa/enroler", status_code=303)


def _identity_for_refused_request(request: Request) -> None:
    """Display-only identity: signed JWT + backing session + full MFA checks.

    Never derive a dossier or rights from cookies. A rejected request must
    not refresh inactivity, execute the rejected action or disclose identity
    if the database or session verification fails.
    """
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return
    try:
        payload = decode_token(token)
        with session_scope() as db:
            user, _ = validate_session(db, payload, touch_activity=False)
            request.state.verified_identity = SimpleNamespace(
                id=user.id, full_name=user.full_name
            )
    except (PyJWTError, SessionRefused, SQLAlchemyError):
        return


async def _early_error_403(request: Request, message: str) -> HTMLResponse:
    # The middleware runs before dependency injection. Database work stays
    # off the asynchronous event loop and uses an independent session.
    await run_in_threadpool(_identity_for_refused_request, request)
    return _error_403(request, message)


def _error_403(request: Request, message: str) -> HTMLResponse:
    response = render(request, "erreur.html", title="Accès refusé", code=403, message=message)
    response.status_code = 403
    response.headers["Cache-Control"] = "no-store, private"
    # Also applied to early CSRF refusals that return before the main middleware footer.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Content-Security-Policy"] = _CSP
    return response


@app.exception_handler(NotAuthorized)
async def _acces_refuse(request: Request, exc: NotAuthorized) -> HTMLResponse:
    if isinstance(exc, NoAccessibleCompany):
        return _error_403(request, "Aucun dossier comptable ne vous est accessible actuellement. Revenez à Mon espace pour gérer votre compte.")
    if isinstance(exc, DossierSelectionDenied):
        return _error_403(request, "Ce dossier ne fait pas partie de vos accès actuels. Revenez à votre espace pour sélectionner un dossier autorisé.")
    if isinstance(exc, WorkspaceConfirmationRequired):
        return _error_403(request, str(exc))
    if isinstance(exc, TrainingConfirmationRequired):
        return _error_403(request, "Confirmation administrative requise ou expirée. Revenez à Formation pour confirmer votre identité.")
    return _error_403(request, "Votre rôle ne permet pas cette opération ou les conditions d’accès ne sont plus remplies.")


@app.get("/api", tags=["systeme"], summary="Informations techniques sur l'application")
def api_info() -> dict:
    """Point d'entree de l'API : renvoie l'etat de l'application."""
    infos: dict = {
        "application": settings.app_name,
        "version": app.version,
        "devise": settings.currency,
        "interface_graphique": "/",
    }
    # Hors exposition publique uniquement : documentation et nature du backend
    # (évite toute fuite d'architecture ; /health reste la sonde Docker).
    if docs_enabled():
        infos["documentation_api"] = "/docs"
        infos["base_de_donnees"] = "sqlite" if settings.is_sqlite else "postgresql"
    return infos


@app.get("/health", tags=["systeme"], summary="Etat de l'application (supervision)")
def health() -> dict:
    return {
        "status": "ok",
        "database": "sqlite" if settings.is_sqlite else "postgresql",
        "taux_tva_courant": settings.default_vat_rate,
    }


# ---------------------------------------------------------------------------
# Montage des routeurs : ISOLATION STRICTE API / INTERFACE
# ---------------------------------------------------------------------------
# L'API REST est montee **uniquement sous le prefixe `API_PREFIX` (/api)** :
# aucune route API ne peut donc se confondre avec un ecran de l'interface
# (`/audit`, `/stocks`...). Cette isolation est structurelle : elle ne depend ni
# de l'ordre de montage, ni du fait qu'une session Web soit presente ou non.
# Un test de non-regression (`tests/test_routing_isolation.py`) verifie qu'aucun
# couple (methode, chemin) n'est partage entre les deux surfaces.
API_PREFIX = "/api"

# 1) API REST (JSON) -> /api/...
for module in (
    auth,
    companies,
    accounts,
    parties,
    invoices,
    entries,
    vat,
    reports,
    assets,
    audit,
    stocks,
    greffe,
    payroll,
    liasse,
    fiscal,
):
    app.include_router(module.router, prefix=API_PREFIX)

# 2) Interface graphique (HTML, francais) -> racine /
# `include_in_schema=False` : la documentation OpenAPI (/docs) ne decrit que
# l'API /api ; les ecrans HTML n'y apparaissent pas (isolation des surfaces).
app.include_router(web.router, include_in_schema=False)
# Ecrans **lecture seule** de la navigation P2 (aucune mutation comptable) :
# meme surface HTML, chemins distincts des routes metier existantes.
app.include_router(web_lecture.router, include_in_schema=False)
# MFA et sessions personnelles (LAC-IAM-01) : meme surface HTML.
app.include_router(web_mfa.router, include_in_schema=False)
# Demandes d'acces, invitations, recuperation (LAC-IAM-01).
app.include_router(web_demandes.router, include_in_schema=False)
app.include_router(web_workspaces.router, include_in_schema=False)
app.include_router(web_training.router, include_in_schema=False)
app.include_router(web_branding.router, include_in_schema=False)
app.include_router(web_lms.router, include_in_schema=False)
