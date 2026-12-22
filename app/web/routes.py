"""Interface graphique (Jinja2) : ecrans de gestion 100 % francais.

Toute la logique metier est deleguee a `app/services` : l'interface ne fait que
collecter la saisie, appeler le service et afficher le resultat.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode

logger = logging.getLogger("lacompta.auth")

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.accounts import account_query, account_label, count_accounts
from app.core.workspace_policy import accessible_company_ids, can_access, is_platform_admin, any_effective_roles
from app.core.rate_limit import (
    LOGIN_ACCOUNT_LIMIT,
    LOGIN_IP_LIMIT,
    check_and_record,
    get_client_ip,
    is_blocked,
    login_account_key,
    login_ip_key,
    record_failure,
    reset_key,
)
from app.core.security import hash_password, needs_rehash, verify_password
from app.db.seed import create_user as creer_utilisateur
from app.db.seed import get_or_create_fiscal_year
from app.db.session import get_db
from app.services import assets as immobilisations
from app.services import audit_trail as piste
from app.services import banking
from app.services import closing as cloture
from app.services import etats_synthese as synthese
from app.services import edi_dts
from app.services.vat_reconciliation import rapprochement_preparatoire, TVA_HOLD
from app.services import greffe as depot_greffe
from app.services import liasse_edi
from app.services import payroll as paie
from app.services import pdf_documents as documents_pdf
from app.services import period_locks as verrous
from app.services import stocks as magasin
from app.services.edi_tva import (
    BASE_PERIODE_DEFAUT,
    BASES_PERIODE,
    collect_rd_lines,
    controle_taille,
    regime_code,
    xml_filename,
)
from app.services.identifiers import (
    ComplianceError,
    validate_fiscal_id,
    validate_ice,
)
from app.models import (
    ASSET_METHOD_LABELS,
    ASSET_STATUS_LABELS,
    VALUATION_METHOD_LABELS,
    BankStatement,
    BankStatementLine,
    CGNC_CLASSES,
    ENTRY_STATUS_VALIDATED,
    INVOICE_STATUS_CANCELLED,
    INVOICE_STATUS_DRAFT,
    INVOICE_STATUS_PAID,
    INVOICE_STATUS_PARTIALLY_PAID,
    INVOICE_STATUS_VALIDATED,
    Account,
    Company,
    Entry,
    FiscalYear,
    Invoice,
    InvoiceLine,
    Journal,
    Payment,
    Payslip,
    PeriodLock,
    Role,
    ThirdParty,
    User,
    VatRate,
)
from app.services.accounting import (
    AccountingError,
    create_entry,
    get_fiscal_year,
    get_journal,
    reverse_entry,
    validate_entry,
)
from app.services.accounts import InvalidAccountNumber, ensure_account
from app.services.invoicing import (
    add_line,
    cancel_invoice,
    controles_coherence_facture,
    create_invoice,
    register_payment,
    validate_invoice,
)
from app.services.parties import create_third_party, find_third_party
from app.services.reporting import (
    balance_generale,
    grand_livre,
    income_statement,
    journal_entries,
    year_bounds,
)
from app.services.vat import (
    coherence_ventilation_tva,
    current_vat_period,
    period_bounds,
    prochaine_echeance_tva,
    vat_return,
    vat_summary_by_rate,
)
from app.services.sessions import (
    AccountBlocked,
    check_account_usable,
    create_mfa_pending_token,
    create_session,
    mfa_enrolled,
    revoke_all_user_sessions,
)
from app.web.deps import (
    COMPANY_COOKIE,
    ROLE_LABELS_WEB,
    SESSION_COOKIE,
    NotAuthorized,
    clear_mfa_pending_cookie,
    etat_session_web,
    exiger_action,
    format_amount,
    get_web_company,
    get_personal_company,
    get_web_user,
    login_user,
    logout_user,
    render,
    set_mfa_pending_cookie,
    safe_internal_destination,
)

from app.web.read_period import COOKIE as READ_PERIOD_COOKIE, preference_cookie, read_year

router = APIRouter(tags=["interface"])


# ---------------------------------------------------------------------------
# Aides
# ---------------------------------------------------------------------------
def redirect_to(path: str, msg: str = "", level: str = "success") -> RedirectResponse:
    from app.web.notifications import notice_redirect
    return notice_redirect(path, msg, level)


def tiers_map(db: Session, company_id: int) -> dict[int, str]:
    """{id_tiers: 'CL0001 - Raison sociale'} pour l'affichage des tableaux."""
    rows = db.execute(
        select(ThirdParty.id, ThirdParty.code, ThirdParty.name).where(
            ThirdParty.company_id == company_id
        )
    ).all()
    return {row[0]: f"{row[1]} - {row[2]}" for row in rows}


def safe_float(value: str | None, default: float = 0.0) -> float:
    """Convertit une saisie utilisateur (virgule ou point) en nombre."""
    if value is None or str(value).strip() == "":
        return default
    texte = str(value).strip().replace(" ", "").replace(",", ".")
    try:
        return float(texte)
    except ValueError:
        return default


def current_year(company: Company | None, db: Session) -> int:
    """Exercice courant : le plus récent ouvert de la société, sinon l'année civile."""
    if company is not None:
        fiscal_year = db.execute(
            select(FiscalYear)
            .where(FiscalYear.company_id == company.id)
            .order_by(FiscalYear.year.desc())
        ).scalars().first()
        if fiscal_year is not None:
            return fiscal_year.year
    return date.today().year


def selected_fiscal_year(db: Session, company: Company, year: int) -> FiscalYear | None:
    return db.execute(
        select(FiscalYear).where(
            FiscalYear.company_id == company.id, FiscalYear.year == year
        )
    ).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Connexion / deconnexion
# ---------------------------------------------------------------------------
def destination_interne(next: str | None) -> str:
    """Garde-fou open-redirect : seules les destinations internes sont honorées."""
    return safe_internal_destination(next)


@router.get("/connexion", response_class=HTMLResponse)
def page_connexion(
    request: Request, next: str = "/", db: Session = Depends(get_db),
    activation: bool = False,
) -> HTMLResponse:
    """Écran de connexion — la session est VALIDÉE, pas seulement détectée.

    LAC-IAM-02 §S01 (défaut corrigé) : la présence du cookie `compta_session`
    était assimilée à une authentification. Après l'enrôlement MFA, la session
    de transition (`mfa_passed=False`) restait en place :

        GET /                 → 303 /connexion?next=/   (MfaRequired)
        GET /connexion        → 303 /                   (cookie présent)
        GET /                 → …                       (boucle infinie)

    Désormais : session valide → redirection ; session inutilisable (révoquée,
    expirée, second facteur non validé) → cookie purgé + formulaire affiché.
    """
    destination = destination_interne(next)
    etat = etat_session_web(request, db)
    if etat == "ok" and not activation:
        return RedirectResponse(destination, status_code=303)
    if etat == "enroll" and not activation:
        return RedirectResponse("/mfa/enroler", status_code=303)
    contexte: dict[str, str] = {
        "title": "Connexion",
        "next_url": destination,
    }
    if activation:
        contexte["msg"] = "Compte activé. Connectez-vous avec votre adresse et le mot de passe que vous venez de définir. Si un autre compte est ouvert, utilisez une fenêtre privée."
        contexte["level"] = "success"
    elif etat == "mfa":
        contexte["msg"] = (
            "Connexion incomplète : reconnectez-vous et saisissez votre second facteur."
        )
        contexte["level"] = "warning"
    reponse = render(request, "login.html", **contexte)
    if etat not in ("ok", "enroll"):
        # Repartir sans contexte comptable ni jeton MFA résiduel.
        logout_user(reponse, db, request.cookies.get(SESSION_COOKIE))
        clear_mfa_pending_cookie(reponse)
    return reponse


@router.post("/connexion")
def connexion(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form("/"),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    adresse = (email or "").strip().lower()
    ip = get_client_ip(request)
    allowed_ip, retry_ip = check_and_record(db, login_ip_key(ip), LOGIN_IP_LIMIT)
    if not allowed_ip:
        logger.warning("auth.web rate-limit ip=%s email=%s", ip, adresse)
        reponse = render(
            request, "login.html", title="Connexion",
            msg="Trop de tentatives : réessayez dans quelques minutes.",
            level="error", email=email, next_url=next,
        )
        reponse.status_code = 429
        reponse.headers["Retry-After"] = str(retry_ip)
        return reponse
    account_key = login_account_key(adresse)
    blocked, retry_acct = is_blocked(db, account_key, LOGIN_ACCOUNT_LIMIT)
    if blocked:
        logger.warning("auth.web compte verrouillé email=%s ip=%s", adresse, ip)
        reponse = render(
            request, "login.html", title="Connexion",
            msg="Trop de tentatives : réessayez dans quelques minutes.",
            level="error", email=email, next_url=next,
        )
        reponse.status_code = 429
        reponse.headers["Retry-After"] = str(retry_acct)
        return reponse
    user = db.execute(
        select(User).where(User.email == adresse)
    ).scalar_one_or_none()
    if (
        user is None
        or not user.is_active
        or not verify_password(password, user.password_hash)
    ):
        record_failure(db, account_key, LOGIN_ACCOUNT_LIMIT)
        logger.warning("auth.web échec email=%s ip=%s", adresse, ip)
        return render(
            request,
            "login.html",
            title="Connexion",
            msg="Adresse e-mail ou mot de passe incorrect.",
            level="error",
            email=email,
            next_url=next,
        )
    try:
        check_account_usable(user)
    except AccountBlocked as exc:
        logger.warning("auth.web compte bloqué email=%s ip=%s", adresse, ip)
        return render(
            request, "login.html", title="Connexion", msg=str(exc),
            level="error", email=email, next_url=next,
        )
    reset_key(db, account_key)
    logger.info("auth.web succès email=%s ip=%s user_id=%s", adresse, ip, user.id)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
        db.commit()
    # Garde-fou open-redirect : seules les redirections internes sont honorées.
    destination = destination_interne(next)
    # MFA : second facteur avant toute session (cookie d'attente 5 min).
    if mfa_enrolled(db, user.id):
        response = redirect_to("/mfa/verifier?" + urlencode({"next": destination}), "", "info")
        logout_user(response, db, request.cookies.get(SESSION_COOKIE))
        set_mfa_pending_cookie(response, create_mfa_pending_token(user))
        return response
    jeton = create_session(
        db, user, ip=ip, user_agent=request.headers.get("user-agent", "")
    )
    response = redirect_to(destination, f"Bienvenue {user.full_name}.")
    logout_user(response, db, request.cookies.get(SESSION_COOKIE))
    clear_mfa_pending_cookie(response)
    login_user(response, jeton)
    return response


@router.post("/deconnexion")
def deconnexion(request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    """Déconnexion par POST protégé (CSRF) : session révoquée en base."""
    response = redirect_to("/connexion", "Vous avez été déconnecté.", "info")
    logout_user(response, db, request.cookies.get(SESSION_COOKIE))
    clear_mfa_pending_cookie(response)
    return response


# ---------------------------------------------------------------------------
# Tableau de bord
# ---------------------------------------------------------------------------
@router.get("/", response_class=HTMLResponse)
def tableau_de_bord(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    from app.services.workspace_admin import managed_organizations
    from app.services.training import visible_spaces, activity_summary, TrainingDenied, active_delegation
    from app.models.workspace import OrganizationMembership
    assigned = accessible_company_ids(db, user.id)
    managed = managed_organizations(db, user.id)
    platform = is_platform_admin(db, user.id)
    # DEMO only: the actual Academy dashboard is the initial pedagogical landing.
    # A selected accounting dossier and mixed professional accounts keep their existing route.
    if settings.is_demo and not request.cookies.get(COMPANY_COOKIE) and not managed:
        from app.models.training import TrainingSpace
        training_ids = set(db.scalars(select(TrainingSpace.company_id).where(TrainingSpace.company_id.in_(assigned))))
        if assigned <= training_ids and (platform or active_delegation(db,user.id) is not None or visible_spaces(db,user.id)):
            return RedirectResponse("/lms",status_code=303)
    if not assigned and (managed or platform):
        ids = [o.id for o in managed]
        companies = list(db.scalars(select(Company).where(Company.organization_id.in_(ids))))
        memberships = list(db.scalars(select(OrganizationMembership).where(OrganizationMembership.organization_id.in_(ids), OrganizationMembership.is_active.is_(True))))
        return render(request, 'accueil_professionnel.html', user=user, title='Tableau de bord professionnel', active='tableau-de-bord', organisations=managed, dossiers_actifs=sum(c.is_active for c in companies), dossiers_archives=sum(not c.is_active for c in companies), appartenances=len(memberships))
    if not platform and not managed and not request.cookies.get(COMPANY_COOKIE):
        spaces = visible_spaces(db, user.id)
        if spaces and assigned and assigned <= {space.company_id for space in spaces}:
            activities = []
            for space in spaces:
                try:
                    activities.append((space, activity_summary(db, user.id, space.id)))
                except TrainingDenied:
                    continue
            return render(request, 'accueil_pedagogique.html', user=user, title='Tableau de bord pédagogique', active='tableau-de-bord', activities=activities)
    try:
        company = get_web_company(request, db, user)
    except NotAuthorized:
        # L'administration d'organisation ne confère aucun accès comptable.
        if not accessible_company_ids(db, user.id):
            return render(request, "aucun_dossier.html", user=user, title="Mon espace", active="tableau-de-bord")
        # A stale or foreign dossier cookie must never select another dossier silently.
        response = RedirectResponse("/parametres/societe", status_code=303)
        response.delete_cookie(COMPANY_COOKIE)
        return response
    if company is None:
        if is_platform_admin(db, user.id):
            return RedirectResponse('/parametres/espaces', status_code=303)
        raise NotAuthorized()
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin = year_bounds(exercice)

    cpc = income_statement(db, company.id, debut, fin)
    balance = balance_generale(db, company.id, debut, fin)

    def solde(prefixe: str) -> Decimal:
        return sum(
            (l["solde"] for l in balance["lines"] if l["account_number"].startswith(prefixe)),
            Decimal("0"),
        )

    # Periode declarative selon le regime du dossier (ANO-DEMO-001) : mensuelle
    # pour un dossier mensuel, trimestrielle pour un dossier trimestriel.
    tva_debut, tva_fin, tva_libelle, _tva_mois, _tva_trimestre = current_vat_period(
        company.vat_regime, exercice
    )
    tva = vat_return(db, company.id, tva_debut, tva_fin)
    prochaine_tva = prochaine_echeance_tva(db, company.id, company.vat_regime, exercice)

    derniers = db.execute(
        select(Invoice)
        .where(Invoice.company_id == company.id)
        .order_by(Invoice.invoice_date.desc(), Invoice.id.desc())
        .limit(8)
    ).scalars().all()
    en_attente = [
        f
        for f in db.execute(
            select(Invoice)
            .where(
                Invoice.company_id == company.id,
                Invoice.status.in_(
                    (INVOICE_STATUS_VALIDATED, INVOICE_STATUS_PARTIALLY_PAID)
                ),
            )
            .order_by(Invoice.due_date)
        ).scalars().all()
        if f.remaining_amount > 0
    ]
    clients_sans_ice = db.execute(
        select(func.count())
        .select_from(ThirdParty)
        .where(
            ThirdParty.company_id == company.id,
            ThirdParty.kind == "client",
            ThirdParty.is_individual.is_(False),
            ThirdParty.ice.is_(None),
        )
    ).scalar_one()

    return render(
        request,
        "dashboard.html",
        user=user,
        company=company,
        title="Tableau de bord",
        active="tableau-de-bord",
        year=exercice,
        today=date.today(),
        periode_debut=debut, periode_fin=fin,
        resultat=cpc["resultat"],
        total_produits=cpc["total_produits"],
        total_charges=cpc["total_charges"],
        tva_periode=tva_libelle,
        tva_regime=company.vat_regime,
        tva_collectee=tva["tva_collectee"],
        tva_deductible=tva["tva_deductible"],
        tva_solde_comptable=tva["tva_nette"],
        echeance_tva=prochaine_tva["echeance"],
        echeance_tva_periode=prochaine_tva["periode"],
        echeance_tva_en_retard=prochaine_tva["en_retard"],
        echeance_tva_statut=prochaine_tva["statut"],
        echeance_tva_libelle_statut=prochaine_tva["libelle_statut"],
        tresorerie=solde("514") + solde("516") + solde("511"),
        creances_clients=solde("342"),
        dettes_fournisseurs=-solde("441"),
        derniers_documents=derniers,
        factures_impayees=en_attente[:8],
        nb_factures_impayees=len(en_attente),
        tiers_map=tiers_map(db, company.id),
        alerts=clients_sans_ice,
    )


# ---------------------------------------------------------------------------
# Tiers : clients, fournisseurs, salaries
# ---------------------------------------------------------------------------
@router.get("/tiers", response_class=HTMLResponse)
def liste_tiers(
    request: Request,
    kind: str | None = Query(default=None),
    search: str | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    stmt = select(ThirdParty).where(ThirdParty.company_id == company.id)
    if kind in ("client", "fournisseur", "salarie"):
        stmt = stmt.where(ThirdParty.kind == kind)
    if search:
        stmt = stmt.where(ThirdParty.name.ilike(f"%{search}%"))
    tiers = db.execute(stmt.order_by(ThirdParty.code)).scalars().all()
    return render(
        request,
        "tiers_liste.html",
        user=user,
        company=company,
        title="Clients & fournisseurs",
        active="tiers",
        tiers=tiers,
        kind=kind or "",
        search=search or "",
    )


@router.get("/tiers/nouveau", response_class=HTMLResponse, dependencies=[Depends(exiger_action("tiers"))])
def formulaire_tiers(
    request: Request,
    kind: str = Query(default="client"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    return render(
        request,
        "tiers_formulaire.html",
        user=user,
        company=company,
        title="Nouveau tiers",
        active="tiers",
        kind=kind if kind in ("client", "fournisseur", "salarie") else "client",
    )


@router.post("/tiers/nouveau", dependencies=[Depends(exiger_action("tiers"))])
def creer_tiers(
    request: Request,
    kind: str = Form("client"),
    name: str = Form(...),
    ice: str = Form(""),
    fiscal_id: str = Form(""),
    rc: str = Form(""),
    address: str = Form(""),
    city: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    is_individual: str = Form(""),
    payment_terms_days: str = Form("0"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    # Un particulier n'a pas d'ICE (dispense legale) ; un professionnel doit en avoir un.
    particulier = is_individual == "1"
    try:
        tiers = create_third_party(
            db,
            company=company,
            kind=kind,
            name=name.strip(),
            ice=None if particulier else (ice.strip() or None),
            fiscal_id=fiscal_id.strip() or None,
            rc=rc.strip() or None,
            address=address.strip() or None,
            city=city.strip() or None,
            phone=phone.strip() or None,
            email=email.strip() or None,
            is_individual=particulier,
            payment_terms_days=int(safe_float(payment_terms_days, 0)),
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/tiers/nouveau", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/tiers?kind={kind}",
        f"Tiers {tiers.code} créé (compte {tiers.account_number}).",
    )


@router.get("/tiers/{code}", response_class=HTMLResponse)
def fiche_tiers(
    code: str,
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    tiers = find_third_party(db, company.id, code)
    if tiers is None:
        return redirect_to("/tiers", "Tiers introuvable.", "error")
    debut, fin = year_bounds(current_year(company, db))
    livre = grand_livre(db, company.id, tiers.account_number, debut, fin)
    documents = db.execute(
        select(Invoice)
        .where(Invoice.company_id == company.id, Invoice.partner_id == tiers.id)
        .order_by(Invoice.invoice_date.desc(), Invoice.id.desc())
        .limit(50)
    ).scalars().all()
    return render(
        request,
        "tiers_fiche.html",
        user=user,
        company=company,
        title=f"{tiers.code} - {tiers.name}",
        active="tiers",
        tiers=tiers,
        livre=livre,
        documents=documents,
    )


# ---------------------------------------------------------------------------
# Factures (ventes, achats, avoirs) et reglements
# ---------------------------------------------------------------------------
@router.get("/factures", response_class=HTMLResponse)
def liste_factures(
    request: Request,
    type: str = Query(default="vente"),
    statut: str = Query(default=""),
    search: str = Query(default=""),
    avoir: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    type_facture = "achat" if type == "achat" else "vente"
    stmt = select(Invoice).where(
        Invoice.company_id == company.id, Invoice.invoice_type == type_facture
    )
    if statut:
        stmt = stmt.where(Invoice.status == statut)
    if search:
        stmt = stmt.where(Invoice.number.ilike(f"%{search}%"))
    if avoir == "1":
        stmt = stmt.where(Invoice.is_credit_note.is_(True))
    elif avoir == "0":
        stmt = stmt.where(Invoice.is_credit_note.is_(False))
    documents = db.execute(
        stmt.order_by(Invoice.invoice_date.desc(), Invoice.id.desc()).limit(300)
    ).scalars().all()
    totaux = {
        "ttc": sum((f.total_ttc for f in documents if f.status != INVOICE_STATUS_CANCELLED), Decimal("0")),
        "reste": sum((f.remaining_amount for f in documents if f.status != INVOICE_STATUS_CANCELLED), Decimal("0")),
    }
    return render(
        request,
        "factures_liste.html",
        user=user,
        company=company,
        title="Factures de vente" if type_facture == "vente" else "Factures d'achat",
        active="ventes" if type_facture == "vente" else "achats",
        documents=documents,
        type_facture=type_facture,
        statut=statut,
        search=search,
        avoir=avoir,
        totaux=totaux,
        tiers_map=tiers_map(db, company.id),
    )


@router.get("/factures/nouvelle", response_class=HTMLResponse, dependencies=[Depends(exiger_action("sales"))])
def formulaire_facture(
    request: Request,
    type: str = Query(default="vente"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    type_facture = "achat" if type == "achat" else "vente"
    kind_tiers = "fournisseur" if type_facture == "achat" else "client"
    tiers = db.execute(
        select(ThirdParty)
        .where(ThirdParty.company_id == company.id, ThirdParty.kind == kind_tiers)
        .order_by(ThirdParty.name)
    ).scalars().all()
    return render(
        request,
        "factures_formulaire.html",
        user=user,
        company=company,
        title=f"Nouvelle facture {'d\'achat' if type_facture == 'achat' else 'de vente'}",
        active="ventes" if type_facture == "vente" else "achats",
        type_facture=type_facture,
        tiers=tiers,
        today=date.today(),
    )


@router.post("/factures/nouvelle", dependencies=[Depends(exiger_action("sales"))])
def creer_facture(
    request: Request,
    invoice_type: str = Form("vente"),
    partner_code: str = Form(...),
    invoice_date: str = Form(...),
    due_date: str = Form(""),
    payment_mode: str = Form("virement"),
    reference: str = Form(""),
    notes: str = Form(""),
    is_credit_note: str = Form(""),
    auto_validate: str = Form(""),
    designation: list[str] = Form(default=[]),
    quantity: list[str] = Form(default=[]),
    unit_price: list[str] = Form(default=[]),
    vat_rate: list[str] = Form(default=[]),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    tiers = find_third_party(db, company.id, partner_code)
    if tiers is None:
        return redirect_to("/factures", "Tiers sélectionné introuvable.", "error")

    lignes: list[dict] = []
    for index, libelle in enumerate(designation):
        if not libelle.strip():
            continue
        lignes.append(
            {
                "designation": libelle.strip(),
                "quantity": safe_float(quantity[index] if index < len(quantity) else "1", 1),
                "unit_price": safe_float(unit_price[index] if index < len(unit_price) else "0"),
                "vat_rate": safe_float(vat_rate[index] if index < len(vat_rate) else "20", 20),
            }
        )
    if not lignes:
        return redirect_to(
            f"/factures/nouvelle?type={invoice_type}",
            "Ajoutez au moins une ligne à la facture.",
            "error",
        )
    try:
        facture = create_invoice(
            db,
            company=company,
            invoice_type="achat" if invoice_type == "achat" else "vente",
            partner=tiers,
            invoice_date=date.fromisoformat(invoice_date),
            due_date=date.fromisoformat(due_date) if due_date else None,
            payment_mode=payment_mode or None,
            reference=reference.strip() or None,
            notes=notes.strip() or None,
            is_credit_note=is_credit_note == "1",
            lines=lignes,
        )
        message = (
            "Facture enregistrée en brouillon "
            f"({format_amount(facture.total_ttc)} DH TTC)."
        )
        if auto_validate == "1":
            validate_invoice(db, facture, user_id=user.id)
            message = (
                f"Facture {facture.number} validée et comptabilisée "
                f"({format_amount(facture.total_ttc)} DH TTC)."
            )
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to(
            f"/factures/nouvelle?type={invoice_type}", f"Erreur : {exc}", "error"
        )
    return redirect_to(f"/factures/{facture.id}", message)


@router.get("/factures/{invoice_id}", response_class=HTMLResponse)
def detail_facture(
    invoice_id: int,
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    tiers = db.get(ThirdParty, facture.partner_id)
    ecriture = db.get(Entry, facture.entry_id) if facture.entry_id else None
    reglements = db.execute(
        select(Payment).where(Payment.invoice_id == facture.id).order_by(Payment.payment_date)
    ).scalars().all()
    return render(
        request,
        "factures_detail.html",
        user=user,
        company=company,
        title=facture.number or f"Brouillon #{facture.id}",
        active="ventes" if facture.invoice_type == "vente" else "achats",
        facture=facture,
        tiers=tiers,
        ecriture=ecriture,
        reglements=reglements,
        incoherences=controles_coherence_facture(facture),
        today=date.today(),
    )


@router.post("/factures/{invoice_id}/valider", dependencies=[Depends(exiger_action("accounting"))])
def valider_facture(
    invoice_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE")):
        return redirect_to(
            f"/factures/{invoice_id}",
            "Votre rôle ne permet pas de valider une facture.",
            "error",
        )
    try:
        validate_invoice(db, facture, user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to(f"/factures/{invoice_id}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/factures/{invoice_id}",
        f"Facture {facture.number} validée : numéro attribué et écriture comptable générée.",
    )


@router.post("/factures/{invoice_id}/regler", dependencies=[Depends(exiger_action("payment"))])
def regler_facture(
    invoice_id: int,
    amount: str = Form(...),
    payment_date: str = Form(""),
    method: str = Form("virement"),
    reference: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE", "CAISSIER")):
        return redirect_to(
            f"/factures/{invoice_id}",
            "Votre rôle ne permet pas d'enregistrer un règlement.",
            "error",
        )
    try:
        register_payment(
            db,
            facture,
            amount=safe_float(amount),
            payment_date=date.fromisoformat(payment_date) if payment_date else date.today(),
            method=method,
            reference=reference.strip() or None,
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(f"/factures/{invoice_id}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/factures/{invoice_id}",
        f"Règlement enregistré. Reste à payer : {format_amount(facture.remaining_amount)} DH.",
    )


@router.post("/factures/{invoice_id}/annuler", dependencies=[Depends(exiger_action("accounting"))])
def annuler_facture(
    invoice_id: int,
    reason: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE")):
        return redirect_to(
            f"/factures/{invoice_id}",
            "Votre rôle ne permet pas d'annuler une facture.",
            "error",
        )
    try:
        cancel_invoice(db, facture, reason=reason.strip(), user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to(f"/factures/{invoice_id}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/factures/{invoice_id}",
        "Facture annulée : contre-écriture générée, numéro conservé (pas de trou).",
    )


@router.get("/factures/{invoice_id}/impression", response_class=HTMLResponse)
def imprimer_facture(
    invoice_id: int,
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    tiers = db.get(ThirdParty, facture.partner_id)
    # Ventilation de la TVA par taux (obligatoire sur la facture marocaine).
    ventilation: dict[Decimal, dict] = {}
    for ligne in facture.lines:
        entree = ventilation.setdefault(ligne.vat_rate, {"base": Decimal("0"), "tva": Decimal("0")})
        entree["base"] += ligne.line_ht
        entree["tva"] += ligne.line_vat
    return render(
        request,
        "factures_impression.html",
        user=user,
        company=company,
        title=f"Impression {facture.number or 'brouillon'}",
        active="",
        facture=facture,
        tiers=tiers,
        incoherences=controles_coherence_facture(facture),
        ventilation_tva=[
            {"taux": taux, "base": valeurs["base"], "tva": valeurs["tva"]}
            for taux, valeurs in sorted(ventilation.items())
        ],
    )


@router.get("/reglements", response_class=HTMLResponse)
def liste_reglements(
    request: Request,
    type: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    stmt = select(Payment).where(Payment.company_id == company.id)
    if type in ("vente", "achat"):
        stmt = stmt.join(Invoice, Invoice.id == Payment.invoice_id).where(
            Invoice.invoice_type == type
        )
    reglements = db.execute(
        stmt.order_by(Payment.payment_date.desc(), Payment.id.desc()).limit(300)
    ).scalars().all()
    return render(
        request,
        "reglements_liste.html",
        user=user,
        company=company,
        title="Règlements",
        active="reglements",
        reglements=reglements,
        type=type,
        tiers_map=tiers_map(db, company.id),
        total=sum((r.amount for r in reglements), Decimal("0")),
        factures={
            f.id: (f.number or f"#{f.id}")
            for f in db.execute(
                select(Invoice).where(Invoice.company_id == company.id)
            ).scalars().all()
        },
    )


# ---------------------------------------------------------------------------
# Saisie comptable (ecritures)
# ---------------------------------------------------------------------------
@router.get("/ecritures", response_class=HTMLResponse)
def liste_ecritures(
    request: Request,
    journal_code: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = current_year(company, db)
    debut, fin = year_bounds(exercice)
    stmt = (
        select(Entry)
        .where(Entry.company_id == company.id)
        .order_by(Entry.entry_date.desc(), Entry.id.desc())
        .limit(300)
    )
    if journal_code:
        journal = db.execute(
            select(Journal).where(
                Journal.company_id == company.id, Journal.code == journal_code
            )
        ).scalar_one_or_none()
        if journal is not None:
            stmt = stmt.where(Entry.journal_id == journal.id)
    if date_from:
        stmt = stmt.where(Entry.entry_date >= date.fromisoformat(date_from))
    if date_to:
        stmt = stmt.where(Entry.entry_date <= date.fromisoformat(date_to))
    ecritures = db.execute(stmt).scalars().all()
    journaux = db.execute(
        select(Journal).where(Journal.company_id == company.id).order_by(Journal.code)
    ).scalars().all()
    return render(
        request,
        "ecritures_liste.html",
        user=user,
        company=company,
        title="Saisie des écritures",
        active="ecritures",
        ecritures=ecritures,
        journaux=journaux,
        journal_code=journal_code,
        date_from=date_from,
        date_to=date_to,
        exercice=exercice,
        debut=debut,
        fin=fin,
        journaux_map={j.id: j.code for j in journaux},
    )


@router.get("/ecritures/nouvelle", response_class=HTMLResponse, dependencies=[Depends(exiger_action("accounting"))])
def formulaire_ecriture(
    request: Request,
    journal_code: str = Query(default="OD"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    journaux = db.execute(
        select(Journal).where(Journal.company_id == company.id).order_by(Journal.code)
    ).scalars().all()
    comptes = db.execute(account_query(company.id).order_by(Account.number)).all()
    return render(
        request,
        "ecritures_formulaire.html",
        user=user,
        company=company,
        title="Nouvelle écriture comptable",
        active="ecritures",
        journaux=journaux,
        journal_code=journal_code,
        today=date.today(),
        comptes=[(a.number, a.label) for a in comptes],
    )


@router.post("/ecritures/nouvelle", dependencies=[Depends(exiger_action("accounting"))])
def creer_ecriture(
    request: Request,
    journal_code: str = Form("OD"),
    entry_date: str = Form(...),
    label: str = Form(...),
    reference: str = Form(""),
    account_number: list[str] = Form(default=[]),
    debit: list[str] = Form(default=[]),
    credit: list[str] = Form(default=[]),
    line_label: list[str] = Form(default=[]),
    auto_validate: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    lignes: list[dict] = []
    for index, compte in enumerate(account_number):
        montant_debit = safe_float(debit[index] if index < len(debit) else "0")
        montant_credit = safe_float(credit[index] if index < len(credit) else "0")
        if not compte.strip() and montant_debit == 0 and montant_credit == 0:
            continue
        lignes.append(
            {
                "account_number": compte.strip(),
                "debit": montant_debit,
                "credit": montant_credit,
                "label": (line_label[index] if index < len(line_label) else "") or None,
            }
        )
    try:
        journal = get_journal(db, company.id, journal_code)
        jour = date.fromisoformat(entry_date)
        fiscal_year = get_fiscal_year(db, company.id, jour.year)
        ecriture = create_entry(
            db,
            company_id=company.id,
            fiscal_year=fiscal_year,
            journal=journal,
            entry_date=jour,
            label=label.strip(),
            reference=reference.strip() or None,
            created_by=user.id,
            lines=lignes,
            validate=auto_validate == "1",
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/ecritures/nouvelle", f"Erreur : {exc}", "error")
    return redirect_to(
        "/ecritures",
        f"Écriture {ecriture.entry_number or '(brouillon)'} enregistrée "
        f"dans le journal {journal_code}.",
    )


@router.post("/ecritures/{entry_id}/valider", dependencies=[Depends(exiger_action("accounting"))])
def valider_ecriture(
    entry_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    ecriture = db.get(Entry, entry_id)
    if ecriture is None or ecriture.company_id != company.id:
        return redirect_to("/ecritures", "Écriture introuvable.", "error")
    try:
        validate_entry(db, ecriture, user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to("/ecritures", f"Erreur : {exc}", "error")
    return redirect_to("/ecritures", f"Écriture {ecriture.entry_number} validée.")


@router.post("/ecritures/{entry_id}/extourner", dependencies=[Depends(exiger_action("accounting"))])
def extourner_ecriture(
    entry_id: int,
    reason: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    ecriture = db.get(Entry, entry_id)
    if ecriture is None or ecriture.company_id != company.id:
        return redirect_to("/ecritures", "Écriture introuvable.", "error")
    try:
        extourne = reverse_entry(db, ecriture, reason=reason.strip(), user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to("/ecritures", f"Erreur : {exc}", "error")
    return redirect_to("/ecritures", f"Contre-écriture {extourne.entry_number} générée.")


# ---------------------------------------------------------------------------
# Plan comptable (PCGE / CGNC)
# ---------------------------------------------------------------------------
@router.get("/comptes", response_class=HTMLResponse)
def liste_comptes(
    request: Request,
    prefix: str = Query(default=""),
    account_class: str = Query(default=""),
    search: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        raise NotAuthorized()
    stmt = account_query(company.id).order_by(Account.number)
    if prefix:
        stmt = stmt.where(Account.number.like(f"{prefix}%"))
    if account_class.isdigit():
        stmt = stmt.where(Account.account_class == int(account_class))
    if search:
        stmt = stmt.where(account_label().ilike(f"%{search}%"))
    comptes = db.execute(stmt.limit(500)).all()
    return render(
        request,
        "comptes_liste.html",
        user=user,
        company=company,
        title="Plan comptable (CGNC)",
        active="comptes",
        comptes=comptes,
        prefix=prefix,
        account_class=account_class,
        search=search,
        total_comptes=count_accounts(db, company_id=company.id),
    )


@router.post("/comptes/nouveau", dependencies=[Depends(exiger_action("accounting"))])
def creer_compte(
    number: str = Form(...),
    label: str = Form(...),
    is_collectif: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    try:
        if company is None:
            raise NotAuthorized()
        ensure_account(db, number.strip(), label=label.strip(), is_collectif=is_collectif == "1", company_id=company.id)
        db.commit()
    except (InvalidAccountNumber, ValueError) as exc:
        db.rollback()
        return redirect_to("/comptes", f"Erreur : {exc}", "error")
    return redirect_to("/comptes", f"Compte {number.strip()} créé dans le plan comptable.")


# ---------------------------------------------------------------------------
# Etats comptables
# ---------------------------------------------------------------------------
def _periode_etats(exercice: int, month: str, quarter: str) -> tuple[date, date, str]:
    """Bornes de la période d'édition + libellé lisible pour l'en-tête."""
    if month.isdigit():
        debut, fin = period_bounds(exercice, month=int(month))
        return debut, fin, f"mois {int(month):02d}/{exercice}"
    if quarter.isdigit():
        debut, fin = period_bounds(exercice, quarter=int(quarter))
        return debut, fin, f"{int(quarter)}e trimestre {exercice}"
    debut, fin = year_bounds(exercice)
    return debut, fin, f"exercice {exercice}"


@router.get("/etats/balance", response_class=HTMLResponse)
def page_balance(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    prefix: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    balance = balance_generale(db, company.id, debut, fin, prefix=prefix or None)
    par_classe: dict[int, dict] = {}
    for ligne in balance["lines"]:
        agregat = par_classe.setdefault(
            ligne["account_class"], {"debit": Decimal("0"), "credit": Decimal("0")}
        )
        agregat["debit"] += ligne["debit"]
        agregat["credit"] += ligne["credit"]
    return render(
        request,
        "etats_balance.html",
        user=user,
        company=company,
        title="Balance générale",
        active="balance",
        balance=balance,
        libelle=libelle,
        debut=debut,
        fin=fin,
        exercice=exercice,
        month=month,
        quarter=quarter,
        prefix=prefix,
        par_classe=[
            {
                "classe": classe,
                "libelle": CGNC_CLASSES.get(classe, ""),
                "debit": valeurs["debit"],
                "credit": valeurs["credit"],
                "solde": valeurs["debit"] - valeurs["credit"],
            }
            for classe, valeurs in sorted(par_classe.items())
        ],
    )


@router.get("/etats/grand-livre", response_class=HTMLResponse)
def page_grand_livre(
    request: Request,
    account_number: str = Query(default=""),
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    livre = (
        grand_livre(db, company.id, account_number.strip(), debut, fin)
        if account_number.strip()
        else None
    )
    comptes = db.execute(
        account_query(company.id).order_by(Account.number).limit(400)
    ).all()
    return render(
        request,
        "etats_grand_livre.html",
        user=user,
        company=company,
        title="Grand livre",
        active="grand-livre",
        livre=livre,
        account_number=account_number,
        libelle=libelle,
        exercice=exercice,
        month=month,
        quarter=quarter,
        comptes=comptes,
    )


@router.get("/etats/cpc", response_class=HTMLResponse)
def page_cpc(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    # ANO-DEMO-005 : CPC detaille (meme moteur que le PDF : resultat avant
    # impot, impot sur les resultats, resultat net, comparatif N-1).
    return render(
        request,
        "etats_cpc.html",
        user=user,
        company=company,
        title="Compte de produits et charges",
        active="cpc",
        cpc=synthese.cpc_detaille(db, company.id, debut, fin),
        libelle=libelle,
        exercice=exercice,
        month=month,
        quarter=quarter,
    )


@router.get("/etats/bilan", response_class=HTMLResponse)
def page_bilan(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    # ANO-DEMO-003 : l'ecran utilise le moteur officiel `bilan_normal` (brut /
    # amortissements et provisions / net), identique au PDF — les comptes 28x,
    # 29x, 39x, 49x et 59x sont presentes en deduction de l'actif, jamais au passif.
    return render(
        request,
        "etats_bilan.html",
        user=user,
        company=company,
        title="Bilan",
        active="bilan",
        bilan=synthese.bilan_normal(db, company.id, debut, fin),
        cgnc=CGNC_CLASSES,
        libelle=libelle,
        exercice=exercice,
        month=month,
        quarter=quarter,
    )


# ---------------------------------------------------------------------------
# Journaux comptables
# ---------------------------------------------------------------------------
@router.get("/etats/journal", response_class=HTMLResponse)
def page_journal(
    request: Request,
    journal_code: str = Query(default=""),
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    lignes = journal_entries(
        db, company.id, debut, fin, journal_code=journal_code or None
    )
    journaux = db.execute(
        select(Journal).where(Journal.company_id == company.id).order_by(Journal.code)
    ).scalars().all()
    return render(
        request,
        "etats_journal.html",
        user=user,
        company=company,
        title="Journal comptable",
        active="journal" if not journal_code else "paie-ecritures",
        lignes=lignes,
        journaux=journaux,
        journal_code=journal_code,
        libelle=libelle,
        exercice=exercice,
        month=month,
        quarter=quarter,
        total_debit=sum((l["debit"] for l in lignes), Decimal("0")),
        total_credit=sum((l["credit"] for l in lignes), Decimal("0")),
    )


# ---------------------------------------------------------------------------
# Declarations fiscales (TVA)
# ---------------------------------------------------------------------------
@router.get("/tva", response_class=HTMLResponse)
def page_tva(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercice = read_year(request, db, company, year, current_year(company, db))
    # Par défaut : période en cours selon le régime déclaratif de la société
    # (source unique `current_vat_period`, ANO-DEMO-001).
    if not month and not quarter:
        _d, _f, _l, month, quarter = current_vat_period(company.vat_regime, exercice)
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    declaration = vat_return(db, company.id, debut, fin)
    # D06-B : confronter la ventilation par taux (factures) aux totaux du grand
    # livre ; l'ecart eventuel est affiche explicitement (aucun blocage).
    coherence = coherence_ventilation_tva(
        db, company.id, debut, fin, declaration=declaration
    )
    debut_exercice, fin_exercice = year_bounds(exercice)
    cpc = income_statement(db, company.id, debut_exercice, fin_exercice)
    taux = db.execute(select(VatRate).order_by(VatRate.rate.desc())).scalars().all()
    return render(
        request,
        "tva_declaration.html",
        user=user,
        company=company,
        title="TVA — contrôle préparatoire",
        active="tva",
        declaration=declaration,
        rapprochement=rapprochement_preparatoire(db, company, debut, fin),
        ventilation_ventes=vat_summary_by_rate(
            db, company.id, debut, fin, invoice_type="vente"
        ),
        ventilation_achats=vat_summary_by_rate(
            db, company.id, debut, fin, invoice_type="achat"
        ),
        coherence=coherence,
        taux=taux,
        libelle=libelle,
        debut=debut,
        fin=fin,
        exercice=exercice,
        month=month,
        quarter=quarter,
        seuil_mensuel=1000000,
        ca_annuel=cpc["total_produits"],
        regime_conseille="mensuel" if cpc["total_produits"] >= 1000000 else "trimestriel",
    )


# ---------------------------------------------------------------------------
# Releve des deductions TVA - export EDI (fichier XML a deposer sur Simpl-TVA)
# ---------------------------------------------------------------------------
def _periode_edi(company: Company, year: int | None, month: str, quarter: str):
    """Periode du relevé : mois ou trimestre selon le regime de la societe."""
    exercice = year or date.today().year
    if not month and not quarter:
        _d, _f, _l, month, quarter = current_vat_period(company.vat_regime, exercice)
    debut, fin, libelle = _periode_etats(exercice, month, quarter)
    return debut, fin, libelle, exercice, month, quarter


def _base_periode_edi(valeur: str) -> str:
    """Base de rattachement de la periode : paiement (defaut) ou facture."""
    return valeur if valeur in BASES_PERIODE else BASE_PERIODE_DEFAUT


def _prorata_edi(valeur: str) -> Decimal:
    """Hypothèse explicite, jamais remplacée silencieusement par 100 %."""
    try:
        pourcentage = Decimal(valeur.strip().replace(",", "."))
        if not pourcentage.is_finite() or not Decimal("0") < pourcentage <= Decimal("100"):
            raise ValueError("Prorata de contrôle hors limites (0, 100].")
    except ArithmeticError as exc:
        raise ValueError("Prorata de contrôle invalide.") from exc
    fraction = (pourcentage / Decimal("100")).quantize(Decimal("0.0001"))
    if fraction == 0:
        raise ValueError("Prorata de contrôle trop faible pour la précision disponible.")
    return fraction


@router.get("/tva/edi", response_class=HTMLResponse)
def page_tva_edi(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    include_zero: str = Query(default=""),
    tx_unit: str = Query(default="percent"),
    prorata: str = Query(default=""),
    base_periode: str = Query(default=BASE_PERIODE_DEFAUT),
    taux_prorata: str = Query(default="100"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    debut, fin, libelle, exercice, month, quarter = _periode_edi(
        company, read_year(request, db, company, year, date.today().year), month, quarter
    )
    regime = regime_code(company)
    periode = int(month or quarter or 0)
    base_periode = _base_periode_edi(base_periode)
    try:
        prorata_valeur = _prorata_edi(taux_prorata)
    except ValueError as exc:
        return redirect_to("/tva/edi", str(exc), "warning")
    collecte = collect_rd_lines(
        db,
        company,
        debut,
        fin,
        include_zero_vat=include_zero == "1",
        prorata=prorata_valeur,
        base_periode=base_periode,
    )
    return render(
        request,
        "tva_edi.html",
        user=user,
        company=company,
        title="Relevé préparatoire des déductions TVA",
        active="tva-edi",
        collecte=collecte,
        lignes=collecte["lignes"],
        anomalies=collecte["anomalies"],
        anomalies_bloquantes=[a for a in collecte["anomalies"] if a["bloquant"]],
        exclues=collecte["exclues"],
        totaux=collecte["totaux"],
        regime=regime,
        periode=periode,
        tx_unit=tx_unit,
        prorata=prorata,
        base_periode=base_periode,
        taux_prorata=taux_prorata,
        prorata_valeur=prorata_valeur,
        include_zero=include_zero,
        libelle=libelle,
        debut=debut,
        fin=fin,
        exercice=exercice,
        month=month,
        quarter=quarter,
    )


@router.get("/tva/edi/xml")
def telecharger_tva_edi(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    include_zero: str = Query(default=""),
    tx_unit: str = Query(default="percent"),
    prorata: str = Query(default=""),
    base_periode: str = Query(default=BASE_PERIODE_DEFAUT),
    taux_prorata: str = Query(default="100"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    return redirect_to("/tva/edi", TVA_HOLD, "error")


# ---------------------------------------------------------------------------
# Parametres : societe, exercices, utilisateurs
# ---------------------------------------------------------------------------
@router.post("/workspace/exercice")
def choisir_exercice(request: Request, year: int = Form(...), user: User = Depends(get_web_user), company: Company | None = Depends(get_web_company), db: Session = Depends(get_db)):
    if company is None or selected_fiscal_year(db, company, year) is None:
        raise NotAuthorized()
    response = RedirectResponse(f"/?year={year}", status_code=303)
    response.set_cookie(READ_PERIOD_COOKIE, preference_cookie(request, company.id, year), httponly=True, samesite="lax", secure=not settings.debug)
    return response


@router.post("/workspace/dossier")
def choisir_dossier(company_id: int = Form(...), destination: str = Form("societe"), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    if company_id not in accessible_company_ids(db, user.id):
        from app.web.deps import DossierSelectionDenied
        raise DossierSelectionDenied()
    response = RedirectResponse("/" if destination == "dashboard" else "/parametres/societe", status_code=303)
    response.set_cookie(COMPANY_COOKIE, str(company_id), httponly=True, samesite="lax", secure=not settings.debug)
    response.delete_cookie(READ_PERIOD_COOKIE)
    return response


@router.get("/parametres/societe", response_class=HTMLResponse)
def page_societe(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    societes_q = select(Company).order_by(Company.id)
    societes_q = societes_q.where(Company.id.in_(accessible_company_ids(db, user.id)))
    return render(
        request,
        "parametres_societe.html",
        user=user,
        company=company,
        title="Fiche de la société",
        active="societe",
        societes=db.execute(societes_q).scalars().all(),
        total_comptes_plan=count_accounts(db, company_id=company.id) if company else 0,
        exercices=db.execute(
            select(FiscalYear).where(FiscalYear.company_id == (company.id if company else -1)).order_by(FiscalYear.year.desc())
        ).scalars().all(),
        annee_courante=date.today().year,
    )


@router.post("/parametres/societe", dependencies=[Depends(exiger_action("management"))])
def enregistrer_societe(
    request: Request,
    name: str = Form(...),
    legal_form: str = Form(""),
    ice: str = Form(""),
    fiscal_id: str = Form(""),
    rc: str = Form(""),
    patente: str = Form(""),
    cnss_number: str = Form(""),
    address: str = Form(""),
    city: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    vat_regime: str = Form("trimestriel"),
    require_ice: str = Form(""),
    year: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Cree la societe si elle n'existe pas, sinon met a jour sa fiche."""
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    if company is None:
        company = Company(name=name.strip())
        db.add(company)
        db.flush()
    company.name = name.strip()
    company.legal_form = legal_form.strip() or None
    try:
        company.ice = validate_ice(ice)
        # IF : 7 ou 8 chiffres, utilise TEL QUEL (aucune transformation).
        company.fiscal_id = validate_fiscal_id(fiscal_id)
    except ComplianceError as exc:
        db.rollback()
        return redirect_to("/parametres/societe", f"Erreur : {exc}", "error")
    company.rc = rc.strip() or None
    company.patente = patente.strip() or None
    company.cnss_number = cnss_number.strip() or None
    company.address = address.strip() or None
    company.city = city.strip() or None
    company.phone = phone.strip() or None
    company.email = email.strip() or None
    company.vat_regime = (
        vat_regime if vat_regime in ("mensuel", "trimestriel") else "trimestriel"
    )
    company.require_ice = require_ice == "1"
    if year.isdigit():
        get_or_create_fiscal_year(db, company, int(year))
    db.commit()
    return redirect_to("/parametres/societe", "Fiche société enregistrée.")


@router.get("/parametres/exercices", response_class=HTMLResponse)
def page_exercices(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    exercices = db.execute(
        select(FiscalYear)
        .where(FiscalYear.company_id == company.id)
        .order_by(FiscalYear.year.desc())
    ).scalars().all()
    stats = {}
    for exercice in exercices:
        debut, fin = year_bounds(exercice.year)
        stats[exercice.year] = {
            "ecritures": db.execute(
                select(func.count())
                .select_from(Entry)
                .where(
                    Entry.company_id == company.id,
                    Entry.entry_date >= debut,
                    Entry.entry_date <= fin,
                )
            ).scalar_one(),
            "documents": db.execute(
                select(func.count())
                .select_from(Invoice)
                .where(
                    Invoice.company_id == company.id,
                    Invoice.invoice_date >= debut,
                    Invoice.invoice_date <= fin,
                )
            ).scalar_one(),
        }
    return render(
        request,
        "parametres_exercices.html",
        user=user,
        company=company,
        title="Exercices comptables",
        active="exercices",
        exercices=exercices,
        stats=stats,
        annee_courante=date.today().year,
    )


@router.post("/parametres/exercices/nouveau", dependencies=[Depends(exiger_action("management"))])
def creer_exercice(
    year: int = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    get_or_create_fiscal_year(db, company, year)
    db.commit()
    return redirect_to("/parametres/exercices", f"Exercice {year} ouvert.")


@router.get("/parametres/utilisateurs", response_class=HTMLResponse, dependencies=[Depends(exiger_action("admin"))])
def page_utilisateurs(
    request: Request,
    page: int = Query(1, ge=1),
    recherche: str = Query("", max_length=150),
    etat: str = Query("", max_length=30),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_personal_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    from app.models import COMPTE_STATUT_LABELS, UserTotp
    from app.services.identity_display import identity_display
    from app.models.workspace import PlatformAdminAssignment

    from sqlalchemy import case
    from datetime import datetime, timezone
    moment = datetime.now(timezone.utc).replace(tzinfo=None)
    # Même ordre de décision que identity_display.account_state.
    state = case(
        (User.status != "actif", User.status),
        (User.is_active.is_(False), "inactif"),
        (User.expires_at <= moment, "expire"),
        ((User.created_via_request_id.is_not(None)) & User.email_verified_at.is_(None), "non_verifie"),
        else_="actif")
    compte_etats = dict(db.execute(select(state, func.count(User.id)).group_by(state)).all())
    total_comptes = sum(compte_etats.values())
    q = select(User)
    if recherche:
        q = q.where(User.full_name.icontains(recherche.strip(), autoescape=True) | User.email.icontains(recherche.strip(), autoescape=True))
    if etat:
        q = q.where(state == etat)
    total_filtre = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    taille = 20
    pages = max(1, (total_filtre + taille - 1) // taille)
    page = min(page,pages)
    utilisateurs = list(db.scalars(q.order_by(User.id).offset((page-1)*taille).limit(taille)))
    roles = db.execute(select(Role).order_by(Role.id)).scalars().all()
    mfa_total = db.scalar(select(func.count(UserTotp.user_id)).where(UserTotp.enabled.is_(True))) or 0
    mfa_actifs = set(db.scalars(select(UserTotp.user_id).where(UserTotp.enabled.is_(True), UserTotp.user_id.in_([u.id for u in utilisateurs]))))
    from app.web import confirmation

    acteur_totp = db.get(UserTotp, user.id, populate_existing=True)
    confirmation_possible = bool(acteur_totp is not None and acteur_totp.enabled)
    confirmation_until = confirmation.active_until(request, db, user, "comptes")
    confirmation_ttl = confirmation.TTL_SECONDS // 60
    from app.services.sessions import is_privileged
    ordinary_deadline_ids = {u.id for u in utilisateurs if settings.is_demo and not is_privileged(u)}
    confirmation_policy = {key: confirmation.policy(key) for key in confirmation.POLICY}
    return render(
        request,
        "parametres_utilisateurs.html",
        user=user,
        company=company,
        title="Utilisateurs & rôles",
        active="utilisateurs",
        utilisateurs=utilisateurs,
        roles=roles,
        workspace_user_roles={u.id: sorted(any_effective_roles(db, u.id)) for u in utilisateurs},
        identity_views={u.id: identity_display(db, u) for u in utilisateurs},
        platform_identity_ids={u.id for u in utilisateurs if u.is_superadmin or db.get(PlatformAdminAssignment, u.id) is not None},
        workspace_platform_users={u.id for u in utilisateurs if is_platform_admin(db, u.id)},
        mfa_actifs=mfa_actifs,
        statuts=COMPTE_STATUT_LABELS,
        compte_etats=compte_etats, total_comptes=total_comptes, mfa_total=mfa_total,
        total_filtre=total_filtre, page=page, pages=pages, recherche=recherche, etat_filtre=etat,
        confirmation_until=confirmation_until,
        confirmation_possible=confirmation_possible,
        confirmation_ttl=confirmation_ttl,
        confirmation_policy=confirmation_policy,
        ordinary_deadline_ids=ordinary_deadline_ids,
        demo_iam_strict=settings.is_demo,
    )


@router.post("/parametres/confirmation", dependencies=[Depends(exiger_action("admin"))])
def confirmer_session_admin(
    request: Request,
    reconfirm_password: str = Form(""),
    reconfirm_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """LAC-DEMO-FINAL-04 : ouvre une confirmation de session ADMIN de 5 minutes.

    La confirmation est un cookie signé lié au ``jti`` de la session, à
    l'identité et au périmètre « comptes ». Elle n'est jamais prolongée : une
    demande alors qu'un ticket est actif renvoie simplement l'échéance en cours.
    """
    from app.web import confirmation

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    if confirmation.active_until(request, db, user, "comptes") is not None:
        return redirect_to(
            "/parametres/utilisateurs",
            "Confirmation de session déjà active : elle n’est pas prolongeable.",
            "info",
        )
    confirmation.require_confirmation(
        db, request, user, "compte.confirmation_session", reconfirm_password, reconfirm_code
    )
    db.commit()  # le code TOTP est consommé avant de délivrer le ticket
    response = redirect_to(
        "/parametres/utilisateurs",
        f"Confirmation de session active pour {confirmation.TTL_SECONDS // 60} minutes.",
        "info",
    )
    confirmation.issue(response, request, db, user, "comptes")
    return response


@router.post("/parametres/utilisateurs", dependencies=[Depends(exiger_action("admin"))])
def creer_compte_utilisateur(
    request: Request,
    email: str = Form(...),
    full_name: str = Form(""),
    password: str = Form(...),
    roles: list[str] = Form(default=[]),
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    roles_choisis = tuple(roles) or ("COMPTABLE",)
    # Attribution ADMIN : politique centralisée (niveau « confirm », mot de passe
    # de l'administrateur ou confirmation de session « comptes » encore valide).
    if "ADMIN" in roles_choisis or (settings.is_demo and "EXPERT_COMPTABLE" in roles_choisis):
        from app.web import confirmation
        from app.web.deps import WorkspaceConfirmationRequired

        try:
            confirmation.require_confirmation(
                db, request, user, "compte.creer_admin", reauth_password, reauth_code
            )
        except WorkspaceConfirmationRequired as exc:
            return redirect_to("/parametres/utilisateurs", str(exc), "error")
        # Consume the fresh TOTP before attempting the downstream account create.
        if settings.is_demo:
            db.commit()
    # Politique NIST (LAC-IAM-01) : 15 minimum, sans composition imposée.
    from app.core.password_policy import validate_new_password

    rejets = validate_new_password(password, email=email, full_name=full_name)
    if rejets:
        return redirect_to("/parametres/utilisateurs", " ".join(rejets), "error")
    try:
        creer_utilisateur(
            db,
            email.strip().lower(),
            password,
            full_name=full_name.strip() or email.strip(),
            roles=roles_choisis,
            company=company,
            is_superadmin=False,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        return redirect_to("/parametres/utilisateurs", f"Erreur : {exc}", "error")
    return redirect_to(
        "/parametres/utilisateurs",
        f"Utilisateur {email.strip()} créé avec le(s) rôle(s) {', '.join(roles_choisis)}.",
    )


# ---------------------------------------------------------------------------
# Administration du cycle de vie des comptes (LAC-IAM-01 §6C, ADMIN + CSRF)
# ---------------------------------------------------------------------------
def _cible_compte(db: Session, user_id: int, admin: User, *, lock=True) -> User | RedirectResponse:
    """Résout un compte administrable (jamais soi-même pour ces actions)."""
    # Lock actor and target in a deterministic order: simultaneous administrators
    # cannot both suspend each other using a stale actor status.
    if lock:
        rows = list(db.scalars(select(User).where(User.id.in_({admin.id, user_id})).order_by(User.id).with_for_update().execution_options(populate_existing=True)))
        if not is_platform_admin(db, admin.id):
            raise NotAuthorized()
        cible = next((row for row in rows if row.id == user_id), None)
    else:
        cible = db.get(User, user_id, populate_existing=True)
    if cible is None:
        return redirect_to("/parametres/utilisateurs", "Compte introuvable.", "error")
    if cible.is_superadmin and not admin.is_superadmin:
        raise NotAuthorized()
    if cible.id == admin.id:
        return redirect_to(
            "/parametres/utilisateurs",
            "Opération interdite sur votre propre compte.",
            "error",
        )
    return cible


def _notifier_changement(db: Session, cible: User, detail: str) -> None:
    from app.services import mail_content
    from app.services.mailer import queue_email

    objet, texte, html = mail_content.changement_sensible(
        (cible.full_name or cible.email).split(" ")[0], detail
    )
    queue_email(db, to_email=cible.email, subject=objet, body_text=texte,
                body_html=html, kind="sensible")


def _confirmer_cycle_compte(db, request, user, password, code, action):
    """LAC-DEMO-FINAL-04 : applique la politique IAM centralisée.

    ``action`` est une clé de ``app.web.confirmation.POLICY``. Un ticket de
    confirmation de session (5 min, lié au jti, périmètre « comptes ») évite la
    ressaisie pour les actions de niveau « confirmation » ; les actions de
    niveau « renforcé » exigent toujours une preuve fraîche.
    """
    from app.web import confirmation

    confirmation.require_confirmation(db, request, user, action, password, code)
    # The existing proof consumes a TOTP; commit it before acquiring target lock.
    db.commit()


def _cible_echeance_confirmee(db, request, user, user_id, password, code, action):
    """DEMO: ordinary deadline changes need only the verified session.
    Hold the target row lock until the existing mutation commits; never grant
    this shortcut to privileged or inactive identities.
    """
    from app.web import confirmation
    from app.services.sessions import is_privileged
    from app.services.identity_display import account_state
    from app.models.workspace import PlatformAdminAssignment
    if settings.is_demo:
        cible = _cible_compte(db, user_id, user)
        if isinstance(cible, RedirectResponse):
            return cible
        if (account_state(cible) == "actif" and not is_privileged(cible)
                and db.get(PlatformAdminAssignment, cible.id) is None):
            confirmation.require_confirmation(db, request, user, "compte.echeance_ordinaire")
            return cible
        db.rollback()  # preserve lock ordering of the existing fresh-proof path
    _confirmer_cycle_compte(db, request, user, password, code, action)
    return _cible_compte(db, user_id, user)


def _refus_cycle(db, message):
    db.rollback()
    return redirect_to('/parametres/utilisateurs', message, 'error')


@router.post("/parametres/utilisateurs/{user_id}/suspendre", dependencies=[Depends(exiger_action("admin"))])
def suspendre_compte(
    request: Request,
    user_id: int,
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.audit import log_action
    from app.models import COMPTE_SUSPENDU

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, reauth_password, reauth_code, "compte.suspendre")
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    from app.services.identity_display import account_state
    if account_state(cible) != "actif":
        return _refus_cycle(db, "Seul un compte actif peut être suspendu.")
    cible.status = COMPTE_SUSPENDU
    revoquees = revoke_all_user_sessions(db, cible.id, "account_suspended", commit=False)
    _notifier_changement(db, cible, "Votre compte LACOMPTA a été suspendu par l'administrateur.")
    log_action(db, action="ACCOUNT_SUSPENDED", entity="User", entity_id=cible.id,
               user_id=user.id, payload={"sessions_revoquees": revoquees},
               ip_address=get_client_ip(request))
    db.commit()
    return redirect_to("/parametres/utilisateurs", f"Compte {cible.email} suspendu.", "info")


@router.post("/parametres/utilisateurs/{user_id}/activer", dependencies=[Depends(exiger_action("admin"))])
def activer_compte(
    request: Request,
    user_id: int,
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.audit import log_action
    from app.models import COMPTE_ACTIF

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, reauth_password, reauth_code, "compte.activer")
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    from datetime import datetime, timezone
    if (cible.status != 'suspendu' or not cible.is_active
            or (cible.expires_at is not None and cible.expires_at.replace(tzinfo=None) <= datetime.now(timezone.utc).replace(tzinfo=None))
            or (cible.created_via_request_id is not None and cible.email_verified_at is None)):
        return _refus_cycle(db, "Réactivation refusée : seul un compte suspendu, non expiré et éligible peut être réactivé ici.")
    cible.status = COMPTE_ACTIF
    _notifier_changement(db, cible, "Votre compte LACOMPTA est de nouveau actif.")
    log_action(db, action="ACCOUNT_ACTIVATED", entity="User", entity_id=cible.id,
               user_id=user.id, ip_address=get_client_ip(request))
    db.commit()
    return redirect_to("/parametres/utilisateurs", f"Compte {cible.email} activé.")


@router.post("/parametres/utilisateurs/{user_id}/expirer", dependencies=[Depends(exiger_action("admin"))])
def expirer_compte(
    request: Request,
    user_id: int,
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.audit import log_action
    from app.models import COMPTE_EXPIRE

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, reauth_password, reauth_code, "compte.expirer")
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    from app.models.workspace import PlatformAdminAssignment
    if cible.is_superadmin or db.get(PlatformAdminAssignment, cible.id) is not None:
        return _refus_cycle(db, "Expiration d’un administrateur plateforme : procédure dédiée requise.")
    from app.services.identity_display import account_state
    if account_state(cible) != "actif":
        return _refus_cycle(db, "Seul un compte actif peut être expiré.")
    cible.status = COMPTE_EXPIRE
    revoquees = revoke_all_user_sessions(db, cible.id, "account_expired", commit=False)
    _notifier_changement(db, cible, "Votre accès LACOMPTA a expiré.")
    log_action(db, action="ACCOUNT_EXPIRED", entity="User", entity_id=cible.id,
               user_id=user.id, payload={"sessions_revoquees": revoquees},
               ip_address=get_client_ip(request))
    db.commit()
    return redirect_to("/parametres/utilisateurs", f"Compte {cible.email} expiré.", "info")


@router.post("/parametres/utilisateurs/{user_id}/prolonger", dependencies=[Depends(exiger_action("admin"))])
def prolonger_compte(
    request: Request,
    user_id: int,
    jours: int = Form(30),
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from datetime import datetime, timezone

    from app.core.audit import log_action
    from app.models import COMPTE_ACTIF

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_echeance_confirmee(db, request, user, user_id, reauth_password, reauth_code, "compte.prolonger")
    if isinstance(cible, RedirectResponse):
        return cible
    from app.models.workspace import PlatformAdminAssignment
    if cible.is_superadmin or db.get(PlatformAdminAssignment, cible.id) is not None:
        return _refus_cycle(db, "Échéance d’un administrateur plateforme : procédure dédiée requise.")
    from app.services.identity_display import account_state
    maintenant = datetime.now(timezone.utc).replace(tzinfo=None)
    if account_state(cible, maintenant) != COMPTE_ACTIF or cible.expires_at is None:
        return _refus_cycle(db, "Prolongation réservée aux comptes actifs avec échéance future. Aucun changement de statut.")
    if not 1 <= jours <= 365:
        return _refus_cycle(db, "Durée invalide (1 à 365 jours).")
    cible.expires_at = cible.expires_at + timedelta(days=jours)
    log_action(db, action="ACCOUNT_EXTENDED", entity="User", entity_id=cible.id,
               user_id=user.id, payload={"jours": jours},
               ip_address=get_client_ip(request))
    db.commit()
    return redirect_to(
        "/parametres/utilisateurs", f"Compte {cible.email} prolongé de {jours} jour(s)."
    )


@router.post('/parametres/utilisateurs/{user_id}/echeance', dependencies=[Depends(exiger_action('admin'))])
def definir_echeance(request: Request, user_id: int, echeance: date = Form(...), reauth_password: str = Form(''), reauth_code: str = Form(''), user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    from datetime import datetime, timezone, time
    from app.services.identity_display import account_state
    from app.core.audit import log_action
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_echeance_confirmee(db, request, user, user_id, reauth_password, reauth_code, "compte.echeance")
    if isinstance(cible, RedirectResponse):
        return cible
    from app.models.workspace import PlatformAdminAssignment
    if cible.is_superadmin or db.get(PlatformAdminAssignment, cible.id) is not None:
        return _refus_cycle(db, "Échéance d’un administrateur plateforme : procédure dédiée requise.")
    moment = datetime.now(timezone.utc).replace(tzinfo=None)
    if account_state(cible, moment) != 'actif' or not moment.date() <= echeance <= moment.date() + timedelta(days=365):
        return _refus_cycle(db, 'Échéance refusée : compte actif et date dans les 365 prochains jours requis.')
    avant = cible.expires_at.isoformat() if cible.expires_at else None
    cible.expires_at = datetime.combine(echeance, time(23, 59, 59))
    log_action(db, action='ACCOUNT_DEADLINE_SET', entity='User', entity_id=cible.id, user_id=user.id, payload={'avant': avant, 'apres': cible.expires_at.isoformat()}, ip_address=get_client_ip(request))
    db.commit()
    return redirect_to('/parametres/utilisateurs', 'Échéance UTC enregistrée, statut inchangé.')


@router.get('/parametres/utilisateurs/{user_id}/sessions', response_class=HTMLResponse, dependencies=[Depends(exiger_action('admin'))])
def consulter_sessions_compte(request: Request, user_id: int, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    from app.services.sessions import list_active_sessions
    cible = _cible_compte(db, user_id, user, lock=False)
    if isinstance(cible, RedirectResponse):
        return cible
    from app.web import confirmation
    return render(request, 'admin_sessions_compte.html', user=user, title='Sessions du compte', active='utilisateurs', cible=cible, sessions=list_active_sessions(db, cible.id), confirmation_until=confirmation.active_until(request, db, user))


@router.post("/parametres/utilisateurs/{user_id}/revoquer-sessions", dependencies=[Depends(exiger_action("admin"))])
def revoquer_sessions_compte(
    request: Request,
    user_id: int,
    reauth_password: str = Form(""),
    reauth_code: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    from app.core.audit import log_action

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, reauth_password, reauth_code, "compte.revoquer_sessions")
    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    revoquees = revoke_all_user_sessions(db, cible.id, "revoked_by_admin", commit=False)
    log_action(db, action="SESSIONS_REVOKED_BY_ADMIN", entity="User",
               entity_id=cible.id, user_id=user.id,
               payload={"sessions_revoquees": revoquees},
               ip_address=get_client_ip(request))
    db.commit()
    return redirect_to(
        "/parametres/utilisateurs",
        f"{revoquees} session(s) révoquée(s) pour {cible.email}.",
        "info",
    )


@router.post("/parametres/utilisateurs/{user_id}/reinitialiser-mfa", dependencies=[Depends(exiger_action("admin"))])
def reinitialiser_mfa_compte(
    request: Request,
    user_id: int,
    reauth_password: str = Form(...),
    reauth_code: str = Form(""),
    motif: str = Form(""),
    user: User = Depends(get_web_user),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Réinitialisation MFA administrée par un ADMIN / SUPERADMIN (LAC-IAM-02 §S03/S04).

    Garanties cumulatives :

    - **ré-authentification** de l'administrateur : mot de passe re-fourni et,
      si son propre second facteur est actif, code TOTP valide non rejoué ;
    - **périmètre** : jamais son propre compte (page Sécurité), jamais un
      SUPERADMIN quand on n'est pas soi-même SUPERADMIN ;
    - **motif obligatoire** (≥ 10 caractères), journalisé ;
    - **révocation atomique** : secret TOTP remplacé, codes de secours
      supprimés, sessions fermées, dans une seule transaction ;
    - **autorisation de ré-enrôlement à usage unique** affichée une seule fois
      à l'administrateur, qui la transmet hors bande. Sans elle, aucun nouveau
      QR code ne peut être obtenu : le ré-enrôlement ne dépend plus du seul mot
      de passe (fermeture du défaut constaté après suppression en base).
    """
    from app.core.audit import log_action

    from app.services.mfa_recovery import (
        MfaRecoveryError,
        issue_authorization,
        valider_motif,
    )

    if not is_platform_admin(db, user.id):
        raise NotAuthorized()
    if not settings.is_demo and not verify_password(reauth_password or "", user.password_hash):
        logger.warning(
            "mfa.reset_admin ré-auth refusée admin_id=%s cible=%s",
            user.id, user_id,
        )
        return redirect_to(
            "/parametres/utilisateurs",
            "Réinitialisation MFA refusée : confirmez avec votre mot de passe.",
            "error",
        )
    if user.id == user_id:
        return redirect_to(
            "/parametres/utilisateurs",
            "Contactez l’assistance pour réinitialiser votre propre second facteur.",
            "error",
        )
    try:
        motif_ok = valider_motif(motif)
    except MfaRecoveryError as exc:
        return redirect_to("/parametres/utilisateurs", str(exc), "error")
    # Preuve fraîche exigée à chaque réinitialisation (niveau « renforcé » :
    # aucun ticket de session accepté). L'acteur sans second facteur actif reste
    # couvert par son mot de passe re-fourni (dégradation documentée).
    from app.web import confirmation
    from app.web.deps import WorkspaceConfirmationRequired

    try:
        confirmation.require_confirmation(
            db, request, user, "compte.reinitialiser_mfa", reauth_password, reauth_code
        )
    except WorkspaceConfirmationRequired as exc:
        db.rollback()
        logger.warning("mfa.reset_admin preuve refusée admin_id=%s", user.id)
        return redirect_to("/parametres/utilisateurs", str(exc), "error")
    cible = db.get(User, user_id)
    if cible is None:
        return redirect_to("/parametres/utilisateurs", "Compte introuvable.", "error")
    if cible.is_superadmin and not user.is_superadmin:
        return redirect_to(
            "/parametres/utilisateurs",
            "Seul un superadministrateur peut réinitialiser un superadministrateur.",
            "error",
        )
    autorisation = issue_authorization(
        db, cible, issued_by=f"user:{user.id}", source="web", motif=motif_ok
    )
    _notifier_changement(
        db, cible,
        "Votre second facteur a été réinitialisé par un administrateur. "
        "Vos sessions sont fermées et votre ancien second facteur ne fonctionne plus. "
        "Demandez le code d'autorisation de ré-enrôlement à votre administrateur "
        "(communication hors e-mail), puis reconnectez-vous.",
    )
    # Journal : action, périmètre et motif — jamais de secret ni de code.
    log_action(
        db, action="MFA_RESET_BY_ADMIN", entity="User", entity_id=cible.id,
        user_id=user.id,
        payload={
            "motif": motif_ok,
            "sessions_revoquees": autorisation.sessions_revoquees,
            "codes_revoques": autorisation.codes_revoques,
            "autorisation_expire_le": autorisation.expires_at.isoformat(timespec="seconds"),
        },
        ip_address=get_client_ip(request),
    )
    db.commit()
    logger.info(
        "mfa.reset_admin succès admin_id=%s cible_id=%s sessions=%s codes=%s",
        user.id, cible.id, autorisation.sessions_revoquees,
        autorisation.codes_revoques,
    )
    reponse = render(
        request, "mfa_reinitialisation.html", user=user, company=None,
        title="Réinitialisation MFA", active="utilisateurs",
        cible=cible, autorisation=autorisation.code,
        expire_le=autorisation.expires_at, motif=motif_ok,
        codes_revoques=autorisation.codes_revoques,
        sessions_revoquees=autorisation.sessions_revoquees,
    )
    reponse.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    reponse.headers["Pragma"] = "no-cache"
    return reponse


# Fiche DEMO : mêmes garde-fous et moteur de cycle de vie existants.
@router.get('/parametres/utilisateurs/{user_id}/profil', response_class=HTMLResponse, dependencies=[Depends(exiger_action('admin'))])
def consulter_profil_utilisateur(request: Request, user_id: int, user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    from app.models import UserTotp
    from app.services.identity_display import identity_display
    from app.web import confirmation
    if not settings.is_demo or not is_platform_admin(db, user.id):
        raise NotAuthorized()
    cible = _cible_compte(db, user_id, user, lock=False)
    if isinstance(cible, RedirectResponse):
        return cible
    factor = db.get(UserTotp, cible.id)
    return render(request, 'utilisateur_profil.html', user=user, title='Fiche utilisateur',
        active='utilisateurs', cible=cible, vue=identity_display(db, cible),
        mfa_active=bool(factor and factor.enabled),
        confirmation_until=confirmation.active_until(request, db, user))


@router.post('/parametres/utilisateurs/{user_id}/profil', dependencies=[Depends(exiger_action('admin'))])
def modifier_profil_utilisateur(request: Request, user_id: int, full_name: str = Form(''),
    user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    from app.core.audit import log_action
    if not settings.is_demo or not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, "", "", "compte.modifier_profil")
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    nom = full_name.strip()
    if not nom or len(nom) > 150:
        return _refus_cycle(db, "Nom invalide.")
    cible.full_name = nom
    log_action(db, action='USER_PROFILE_MODIFIED', entity='User', entity_id=cible.id,
               user_id=user.id, ip_address=get_client_ip(request))
    db.commit()
    return redirect_to(f'/parametres/utilisateurs/{user_id}/profil', "Profil modifié.")


@router.post('/parametres/utilisateurs/{user_id}/mot-de-passe', dependencies=[Depends(exiger_action('admin'))])
def reinitialiser_mot_de_passe_utilisateur(request: Request, user_id: int,
    reauth_password: str = Form(''), reauth_code: str = Form(''),
    user: User = Depends(get_web_user), db: Session = Depends(get_db)):
    from app.core.audit import log_action
    from app.web.demandes import queue_password_reset
    from app.services.identity_display import account_state
    if not settings.is_demo or not is_platform_admin(db, user.id):
        raise NotAuthorized()
    _confirmer_cycle_compte(db, request, user, reauth_password, reauth_code, "compte.reinitialiser_mot_de_passe")
    cible = _cible_compte(db, user_id, user)
    if isinstance(cible, RedirectResponse):
        return cible
    # Ne jamais envoyer un secret vers une adresse non vérifiée.
    if account_state(cible) != "actif" or cible.email_verified_at is None:
        return _refus_cycle(db, "Compte actif avec adresse vérifiée requis. Contactez l'assistance.")
    queue_password_reset(db, cible)
    log_action(db, action='PASSWORD_RESET_REQUESTED_BY_ADMIN', entity='User', entity_id=cible.id,
               user_id=user.id, ip_address=get_client_ip(request))
    db.commit()
    return redirect_to(f'/parametres/utilisateurs/{user_id}/profil', "Lien de réinitialisation placé en file d'envoi.")


# ---------------------------------------------------------------------------
# Documents PDF (etats de synthese, pieces, bordereaux) — jalon J1
# ---------------------------------------------------------------------------
def _reponse_pdf(pdf: bytes, nom_fichier: str) -> Response:
    """Reponse HTTP de telechargement d'un PDF (nom de fichier normalise)."""
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{nom_fichier}"'},
    )


def _societe_pdf(company: Company | None):
    """Controle commun : la fiche societe doit exister."""
    if company is None:
        return redirect_to(
            "/parametres/societe", "Créez d'abord votre société.", "warning"
        )
    return None


@router.get("/etats/bordereau-greffe/pdf")
def telecharger_bordereau_greffe(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Bordereau et checklist du depot des etats de synthese au greffe (PDF)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    pdf = documents_pdf.pdf_bordereau_greffe(db, company, exercice)
    return _reponse_pdf(
        pdf,
        documents_pdf.nom_fichier_pdf("Bordereau_greffe", exercice, company.name),
    )


@router.get("/etats/{etat}/pdf")
def telecharger_etat_pdf(
    request: Request,
    etat: str,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Telechargement PDF d'un etat de synthese : bilan, cpc, esg, etic, financement."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    generateurs = {
        "bilan": documents_pdf.pdf_bilan_synthese,
        "bilan-detaille": documents_pdf.pdf_bilan_detaille,
        "cpc": documents_pdf.pdf_cpc,
        "esg": documents_pdf.pdf_esg,
        "etic": documents_pdf.pdf_etic,
        "financement": documents_pdf.pdf_financement,
    }
    generateur = generateurs.get(etat.lower())
    if generateur is None:
        return redirect_to(
            f"/etats/bilan?year={exercice}", f"État PDF inconnu : {etat}", "error"
        )
    pdf = generateur(db, company, exercice)
    return _reponse_pdf(
        pdf, documents_pdf.nom_fichier_pdf(etat.upper(), exercice, company.name)
    )


@router.get("/factures/{invoice_id}/pdf")
def telecharger_facture_pdf(
    invoice_id: int,
    duplicata: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Facture au format PDF (mentions CGI art. 145, original ou duplicata)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    facture = db.get(Invoice, invoice_id)
    if facture is None or facture.company_id != company.id:
        return redirect_to("/factures", "Facture introuvable.", "error")
    try:
        pdf = documents_pdf.pdf_facture(db, facture, duplicata=duplicata == "1")
    except documents_pdf.DocumentIncoherentError as exc:
        return redirect_to(
            f"/factures/{invoice_id}", f"Document non généré : {exc}", "error"
        )
    return _reponse_pdf(
        pdf,
        documents_pdf.nom_fichier_pdf(
            "Facture",
            facture.number or f"brouillon-{facture.id}",
            "duplicata" if duplicata == "1" else "originale",
        ),
    )


@router.get("/tva/edi/bordereau/pdf")
def telecharger_bordereau_tva(
    request: Request,
    year: int | None = Query(default=None),
    month: str = Query(default=""),
    quarter: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Bordereau recapitulatif du releve des deductions TVA (PDF, avant depot)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    debut, fin, libelle, exercice, month, quarter = _periode_edi(
        company, read_year(request, db, company, year, date.today().year), month, quarter
    )
    try:
        pdf = documents_pdf.pdf_bordereau_tva(
            db,
            company,
            exercice,
            month=int(month) if month else None,
            quarter=int(quarter) if quarter else None,
        )
    except AccountingError as exc:
        return redirect_to("/tva/edi", f"Bordereau impossible : {exc}", "error")
    return _reponse_pdf(
        pdf,
        documents_pdf.nom_fichier_pdf(
            "Bordereau_TVA", exercice, f"P{month or quarter or 0}", company.name
        ),
    )


# ---------------------------------------------------------------------------
# Immobilisations et amortissements (P1.2)
# ---------------------------------------------------------------------------
def _contexte_immobilisations(
    request: Request,
    *,
    user: User,
    company: Company,
    exercice: int,
    **extra: object,
) -> dict:
    """Contexte commun des ecrans d'immobilisations (statuts, methodes, controles)."""
    return {
        "user": user,
        "company": company,
        "exercice": exercice,
        "statuts": ASSET_STATUS_LABELS,
        "methodes": ASSET_METHOD_LABELS,
        **extra,
    }


@router.get("/immobilisations", response_class=HTMLResponse)
def page_immobilisations(
    request: Request,
    statut: str = Query(default=""),
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Liste des immobilisations : totaux, etat par poste et contrôles de cohérence."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    fiches = immobilisations.list_assets(db, company.id, statut=statut or None)
    etat = immobilisations.etat_immobilisations(db, company.id, exercice)
    controles = immobilisations.controles_immobilisations(db, company.id, exercice)
    return render(
        request,
        "immobilisations_liste.html",
        title="Immobilisations",
        active="immobilisations",
        **_contexte_immobilisations(
            request,
            user=user,
            company=company,
            exercice=exercice,
            fiches=fiches,
            etat=etat,
            controles=controles,
            statut=statut,
            vnc_par_fiche={
                fiche.id: immobilisations.valeur_nette_comptable(fiche)
                for fiche in fiches
            },
            bloquants=len([c for c in controles if c["niveau"] == "bloquant"]),
            avertissements=len([c for c in controles if c["niveau"] == "avertissement"]),
        ),
    )


@router.get("/immobilisations/etats", response_class=HTMLResponse)
def page_etats_immobilisations(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Etats du module : immobilisations, amortissements déductibles, cessions."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    return render(
        request,
        "immobilisations_etats.html",
        title="Etats des immobilisations",
        active="immobilisations-etats",
        **_contexte_immobilisations(
            request,
            user=user,
            company=company,
            exercice=exercice,
            etat=immobilisations.etat_immobilisations(db, company.id, exercice),
            amortissements=immobilisations.amortissements_deductibles(
                db, company.id, exercice
            ),
            cessions=immobilisations.tableau_cessions(db, company.id, exercice),
            controles=immobilisations.controles_immobilisations(db, company.id, exercice),
        ),
    )


@router.get("/immobilisations/etat/pdf")
def telecharger_etat_immobilisations(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Etat des immobilisations (brut / amortissements / net) au format PDF."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    pdf = documents_pdf.pdf_etat_immobilisations(db, company, exercice)
    return _reponse_pdf(
        pdf, documents_pdf.nom_fichier_pdf("Etat_immobilisations", exercice, company.name)
    )


@router.get("/immobilisations/cessions/pdf")
def telecharger_tableau_cessions(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Tableau des cessions de l'exercice au format PDF."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    pdf = documents_pdf.pdf_tableau_cessions(db, company, exercice)
    return _reponse_pdf(
        pdf, documents_pdf.nom_fichier_pdf("Cessions", exercice, company.name)
    )



@router.get("/immobilisations/nouvelle", response_class=HTMLResponse, dependencies=[Depends(exiger_action("accounting"))])
def formulaire_immobilisation(
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Formulaire de création d'une fiche d'immobilisation."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    comptes = list(
        db.execute(
            account_query(company.id).with_only_columns(Account.number, account_label().label("label"))
            .where(
                Account.number.like("2%"),
                ~Account.number.like("28%"),
                ~Account.number.like("29%"),
            )
            .order_by(Account.number)
        ).all()
    )
    return render(
        request,
        "immobilisations_formulaire.html",
        title="Nouvelle immobilisation",
        active="immobilisations",
        **_contexte_immobilisations(
            request,
            user=user,
            company=company,
            exercice=date.today().year,
            comptes=comptes,
            tva_immo=settings.vat_deductible_asset_account,
            prorata_defaut=settings.immo_prorata_temporis,
            coefficients={
                "court": settings.coefficient_degressif_court,
                "moyen": settings.coefficient_degressif_moyen,
                "long": settings.coefficient_degressif_long,
            },
        ),
    )


@router.post("/immobilisations/nouvelle", dependencies=[Depends(exiger_action("accounting"))])
def creer_immobilisation_web(
    label: str = Form(...),
    account_number: str = Form(...),
    acquisition_date: str = Form(...),
    service_date: str = Form(""),
    valeur_origine: str = Form(...),
    valeur_residuelle: str = Form("0"),
    duree_annees: str = Form("0"),
    mode: str = Form("lineaire"),
    coefficient: str = Form(""),
    prorata_temporis: str = Form(""),
    tva_montant: str = Form("0"),
    comptabiliser: str = Form(""),
    compte_contrepartie: str = Form(""),
    third_party_id: str = Form(""),
    notes: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Enregistre une fiche d'immobilisation (et son écriture d'acquisition si demandé)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection

    def _jour(valeur: str) -> date | None:
        valeur = (valeur or "").strip()
        if not valeur:
            return None
        try:
            return date.fromisoformat(valeur)
        except ValueError as exc:
            raise AccountingError(f"Date invalide : {valeur}") from exc

    try:
        fiche = immobilisations.creer_immobilisation(
            db,
            company=company,
            label=label,
            account_number=account_number.strip(),
            acquisition_date=_jour(acquisition_date),
            service_date=_jour(service_date),
            valeur_origine=safe_float(valeur_origine, 0),
            valeur_residuelle=safe_float(valeur_residuelle, 0),
            duree_annees=int(safe_float(duree_annees, 0)),
            mode=mode,
            coefficient=safe_float(coefficient, 0) or None,
            prorata_temporis=(
                True if prorata_temporis == "1" else False
            ),
            tva_montant=safe_float(tva_montant, 0),
            third_party_id=int(third_party_id) if third_party_id.strip().isdigit() else None,
            notes=notes.strip() or None,
            user_id=user.id,
            comptabiliser=comptabiliser == "1",
            compte_contrepartie=compte_contrepartie.strip() or None,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/immobilisations/nouvelle", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/immobilisations/{fiche.code}",
        f"Immobilisation {fiche.code} créée au compte {fiche.account_number}.",
    )


@router.post("/immobilisations/dotations", dependencies=[Depends(exiger_action("accounting"))])
def comptabiliser_dotations_web(
    year: int = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Constate en une action les dotations de toutes les immobilisations en service."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        resultats = immobilisations.comptabiliser_dotations(
            db, company, year, user_id=user.id
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(
            f"/immobilisations?year={year}", f"Erreur : {exc}", "error"
        )
    comptabilisees = [r for r in resultats if r["erreur"] is None]
    erreurs = [r for r in resultats if r["erreur"] is not None]
    niveau = "warning" if erreurs else "success"
    return redirect_to(
        f"/immobilisations?year={year}",
        f"Dotations {year} : {len(comptabilisees)} écriture(s) validée(s)"
        + (f", {len(erreurs)} fiche(s) en erreur." if erreurs else "."),
        niveau,
    )



@router.get("/immobilisations/{code}", response_class=HTMLResponse)
def fiche_immobilisation(
    code: str,
    request: Request,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Fiche d'immobilisation : plan, journal des mouvements, actions (dotation, sortie)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        fiche = immobilisations.get_asset(db, company.id, code)
    except AccountingError as exc:
        return redirect_to("/immobilisations", f"Erreur : {exc}", "error")
    exercice = date.today().year
    return render(
        request,
        "immobilisations_fiche.html",
        title=f"Immobilisation {fiche.code}",
        active="immobilisations",
        **_contexte_immobilisations(
            request,
            user=user,
            company=company,
            exercice=exercice,
            fiche=fiche,
            plan=immobilisations.plan_amortissement(fiche),
            comptes=immobilisations.comptes_immobilisation(db, fiche.account_number, company_id=fiche.company_id),
            cumul=immobilisations.amortissements_cumules(fiche),
            vnc=immobilisations.valeur_nette_comptable(fiche),
            dotation_annee=(
                immobilisations.dotation_constatee(fiche, exercice)
                or immobilisations.dotation_exercice(fiche, exercice)
            ),
            regularisation=immobilisations.regularisation_tva_art106(
                fiche, date(exercice, 12, 31)
            ),
            jour=date.today(),
        ),
    )


@router.get("/immobilisations/{code}/plan/pdf")
def telecharger_plan_amortissement(
    code: str,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Plan d'amortissement d'une immobilisation au format PDF."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        fiche = immobilisations.get_asset(db, company.id, code)
    except AccountingError as exc:
        return redirect_to("/immobilisations", f"Erreur : {exc}", "error")
    pdf = documents_pdf.pdf_plan_amortissement(db, company, fiche)
    return _reponse_pdf(
        pdf, documents_pdf.nom_fichier_pdf("Plan_amortissement", fiche.code)
    )



@router.post("/immobilisations/{code}/doter", dependencies=[Depends(exiger_action("accounting"))])
def doter_immobilisation(
    code: str,
    exercice: int = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Constate la dotation aux amortissements d'un exercice (6193x / 283x)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        fiche = immobilisations.get_asset(db, company.id, code)
        operation = immobilisations.comptabiliser_dotation(
            db, fiche, exercice, user_id=user.id
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(f"/immobilisations/{code}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/immobilisations/{code}",
        f"Dotation {exercice} constatée : {format_amount(operation['annuite'])} DH "
        f"({operation['compte_dotation']} / {operation['compte_amortissement']}), "
        f"écriture {operation['entry_number']}.",
    )


@router.post("/immobilisations/{code}/ceder", dependencies=[Depends(exiger_action("accounting"))])
def ceder_immobilisation_web(
    code: str,
    date_cession: str = Form(...),
    prix: str = Form(...),
    tva_taux: str = Form("0"),
    compte_encaissement: str = Form(""),
    regulariser_tva: str = Form("1"),
    motif: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Cède une immobilisation : produit, sortie d'actif et régularisation art. 106."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        fiche = immobilisations.get_asset(db, company.id, code)
        resultat = immobilisations.ceder_immobilisation(
            db,
            fiche,
            date_cession=date.fromisoformat(date_cession),
            prix=safe_float(prix, 0),
            tva_taux=safe_float(tva_taux, 0),
            compte_encaissement=compte_encaissement.strip() or None,
            regulariser_tva=regulariser_tva == "1",
            motif=motif.strip() or None,
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(f"/immobilisations/{code}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/immobilisations/{code}",
        f"Cession enregistrée (écriture {resultat['entry_number']}) : VNC "
        f"{format_amount(resultat['vnc'])} DH, résultat "
        f"{format_amount(resultat['resultat_cession'])} DH, TVA régularisée "
        f"{format_amount(resultat['regularisation']['montant'])} DH.",
    )


@router.post("/immobilisations/{code}/rebut", dependencies=[Depends(exiger_action("accounting"))])
def rebut_immobilisation(
    code: str,
    date_rebut: str = Form(...),
    motif: str = Form(...),
    regulariser_tva: str = Form("1"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Met une immobilisation au rebut (sortie d'actif sans contrepartie)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        fiche = immobilisations.get_asset(db, company.id, code)
        resultat = immobilisations.mettre_au_rebut(
            db,
            fiche,
            date_rebut=date.fromisoformat(date_rebut),
            motif=motif,
            regulariser_tva=regulariser_tva == "1",
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(f"/immobilisations/{code}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/immobilisations/{code}",
        f"Mise au rebut enregistrée (écriture {resultat['entry_number']}) : VNC "
        f"{format_amount(resultat['vnc'])} DH.",
    )



# ---------------------------------------------------------------------------
# Audit & tracabilite (P1.6) : journal, piste fiable, rapprochement bancaire
# ---------------------------------------------------------------------------
def _pages_audit(page: int, nb_pages: int, rayon: int = 2) -> list[int | None]:
    """Numeros de page a afficher (fenetre autour de la page courante).

    ``None`` marque une ellipse : le journal peut compter des milliers de pages,
    la barre de pagination reste lisible et cliquable.
    """
    if nb_pages <= 7:
        return list(range(1, nb_pages + 1))
    vus: list[int | None] = [1]
    debut = max(2, page - rayon)
    fin = min(nb_pages - 1, page + rayon)
    if debut > 2:
        vus.append(None)
    vus.extend(range(debut, fin + 1))
    if fin < nb_pages - 1:
        vus.append(None)
    vus.append(nb_pages)
    return vus


def _lien_journal(criteres: dict, page: int, par_page: int) -> str:
    """URL de l'ecran du journal pour une page donnee (memes filtres)."""
    parametres = {cle: valeur for cle, valeur in criteres.items() if valeur}
    parametres["page"] = page
    parametres["par_page"] = par_page
    return f"/audit?{urlencode(parametres)}"


def _criteres_journal(company_id: int, **valeurs: str) -> dict:
    """Criteres de filtrage du journal, valides une fois pour l'ecran et l'export."""

    def _jour(valeur: str) -> date | None:
        try:
            return date.fromisoformat(valeur) if valeur else None
        except ValueError:
            return None

    return {
        "company_id": company_id,
        "action": valeurs.get("action") or None,
        "entity": valeurs.get("entity") or None,
        "entity_id": (
            int(valeurs["entity_id"]) if (valeurs.get("entity_id") or "").isdigit() else None
        ),
        "user_id": (
            int(valeurs["user_id"]) if (valeurs.get("user_id") or "").isdigit() else None
        ),
        "search": valeurs.get("search") or None,
        "date_from": _jour(valeurs.get("date_from") or ""),
        "date_to": _jour(valeurs.get("date_to") or ""),
    }


@router.get("/audit", response_class=HTMLResponse)
def page_audit(
    request: Request,
    action: str = Query(default=""),
    entity: str = Query(default=""),
    entity_id: str = Query(default=""),
    user_id: str = Query(default=""),
    search: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    par_page: int = Query(default=piste.PAGE_JOURNAL_DEFAUT),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Journal d'audit : filtres, pagination serveur, export CSV, piste fiable.

    Les criteres de l'ecran (periode, acteur, action, objet, dossier) sont
    **exactement** ceux du comptage et de l'export : ce qui est affiche est ce qui
    est compte, ce qui est exporte est ce qui est filtre. Le dossier reste celui
    de la session (habilitations existantes), jamais un dossier arbitraire.
    """
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    criteres = _criteres_journal(
        company.id,
        action=action,
        entity=entity,
        entity_id=entity_id,
        user_id=user_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
    )
    pagination = piste.page_journal(db, page=page, par_page=par_page, **criteres)

    libelles = dict(piste.utilisateurs_journal(db, company.id))
    lignes = [
        {
            "id": entree.id,
            "horodatage": entree.created_at,
            "utilisateur": (
                libelles.get(entree.user_id)
                or (f"utilisateur #{entree.user_id}" if entree.user_id else "système")
            ),
            "action": entree.action,
            "entite": entree.entity,
            "entite_id": entree.entity_id,
            # Minimisation loi 09-08 : l'ecran masque exactement comme l'export.
            "detail": piste.anonymiser_payload(entree.payload_json),
            "ip": piste.MASQUE if entree.ip_address else None,
        }
        for entree in pagination["lignes"]
    ]
    filtre = {
        "action": action,
        "entity": entity,
        "entity_id": entity_id,
        "user_id": user_id,
        "search": search,
        "date_from": date_from,
        "date_to": date_to,
    }
    actifs = {cle: valeur for cle, valeur in criteres.items() if valeur and cle != "company_id"}
    export_url = "/audit/export" + (f"?{urlencode(actifs)}" if actifs else "")
    pages = [
        {
            "numero": numero,
            "url": (
                None
                if numero is None
                else _lien_journal(criteres, numero, pagination["par_page"])
            ),
            "actif": numero == pagination["page"],
        }
        for numero in _pages_audit(pagination["page"], pagination["nb_pages"])
    ]
    return render(
        request,
        "audit_journal.html",
        user=user,
        company=company,
        title="Journal d'audit",
        active="audit",
        lignes=lignes,
        pagination=pagination,
        pages=pages,
        tailles_page=piste.PAGES_JOURNAL,
        lien_precedente=(
            _lien_journal(criteres, pagination["precedente"], pagination["par_page"])
            if pagination["precedente"]
            else None
        ),
        lien_suivante=(
            _lien_journal(criteres, pagination["suivante"], pagination["par_page"])
            if pagination["suivante"]
            else None
        ),
        export_url=export_url,
        actions=piste.actions_journal(db, company.id),
        utilisateurs=piste.utilisateurs_journal(db, company.id),
        entites=piste.entites_journal(db, company.id),
        filtre=filtre,
        controle=piste.verifier_chainage(db, company.id),
        alertes=banking.alertes_ecarts_anciens(db, company.id),
        nb_entrees=pagination["total"],
    )


@router.get("/audit/export")
def exporter_journal(
    action: str = Query(default=""),
    entity: str = Query(default=""),
    entity_id: str = Query(default=""),
    user_id: str = Query(default=""),
    search: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Export CSV du journal d'audit (donnees personnelles masquees — loi 09-08).

    L'export reprend **les filtres de l'ecran** : le fichier contient exactement le
    perimetre affiche, dans le meme ordre, et non tout le journal. Le masquage des
    donnees personnelles n'est pas desactivable depuis le web.
    """
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    contenu = piste.export_journal_csv(
        db,
        **_criteres_journal(
            company.id,
            action=action,
            entity=entity,
            entity_id=entity_id,
            user_id=user_id,
            search=search,
            date_from=date_from,
            date_to=date_to,
        ),
    )
    nom = f"journal_audit_{date.today().isoformat()}.csv"
    return Response(
        content=contenu.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{nom}"'},
    )


@router.post("/audit/sceller", dependencies=[Depends(exiger_action("management"))])
def sceller_la_piste(
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Scelle les ecritures validees anterieures a la piste d'audit (reprise de dossier)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    resultat = piste.sceller_ecritures(db, company.id)
    db.commit()
    return redirect_to(
        "/audit",
        f"Piste d'audit : {resultat['nb_scellees']} écriture(s) scellée(s) sur "
        f"{resultat['total_ecritures']}.",
    )



@router.get("/rapprochement", response_class=HTMLResponse)
def page_rapprochement(
    request: Request,
    releve_id: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Rapprochement bancaire : relevés, appariement et état de rapprochement."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    releves = list(
        db.execute(
            select(BankStatement)
            .where(BankStatement.company_id == company.id)
            .order_by(BankStatement.date_to.desc())
        ).scalars()
    )
    courant = None
    if releve_id is not None:
        courant = next((r for r in releves if r.id == releve_id), None)
    elif releves:
        courant = releves[0]
    return render(
        request,
        "rapprochement_bancaire.html",
        user=user,
        company=company,
        title="Rapprochement bancaire",
        active="rapprochement",
        releves=releves,
        courant=courant,
        etat=banking.etat_rapprochement(db, courant) if courant else None,
        a_rapprocher=banking.lignes_a_rapprocher(db, courant) if courant else [],
        comptes_tresorerie=list(
            db.execute(
                account_query(company.id).with_only_columns(Account.number, account_label().label("label"))
                .where(Account.number.like("51%"))
                .order_by(Account.number)
            ).all()
        ),
        alertes=banking.alertes_ecarts_anciens(db, company.id),
    )


@router.post("/rapprochement/importer", dependencies=[Depends(exiger_action("accounting"))])
def importer_releve_web(
    account_number: str = Form(...),
    date_from: str = Form(...),
    date_to: str = Form(...),
    closing_balance: str = Form("0"),
    opening_balance: str = Form("0"),
    contenu: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Importe un relevé collé au format CSV normalisé (point-virgule)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        lignes = banking.parser_csv_releve(contenu)
        releve = banking.importer_releve(
            db,
            company=company,
            account_number=account_number,
            date_from=date.fromisoformat(date_from),
            date_to=date.fromisoformat(date_to),
            opening_balance=safe_float(opening_balance, 0),
            closing_balance=safe_float(closing_balance, 0),
            lignes=lignes,
            file_name="saisie manuelle",
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/rapprochement", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/rapprochement?releve_id={releve.id}",
        f"Relevé importé : {len(releve.lines)} ligne(s).",
    )


@router.post("/rapprochement/{releve_id}/auto", dependencies=[Depends(exiger_action("accounting"))])
def rapprochement_automatique_web(
    releve_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Apparie automatiquement les lignes du relevé (montant exact, date proche)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    releve = db.get(BankStatement, releve_id)
    if releve is None or releve.company_id != company.id:
        return redirect_to("/rapprochement", "Relevé introuvable.", "error")
    resultat = banking.rapprocher_automatiquement(db, releve, user_id=user.id)
    db.commit()
    return redirect_to(
        f"/rapprochement?releve_id={releve.id}",
        f"Appariement automatique : {resultat['nb_rapprochees']} ligne(s) rapprochée(s), "
        f"{resultat['nb_restantes']} restante(s).",
    )



@router.post("/rapprochement/lignes/{ligne_id}/rapprocher", dependencies=[Depends(exiger_action("accounting"))])
def rapprocher_ligne_web(
    ligne_id: int,
    entry_line_id: str = Form(""),
    motif: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Rapproche (ou ajuste) une ligne de relevé avec une écriture de trésorerie."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    ligne = db.get(BankStatementLine, ligne_id)
    if ligne is None:
        return redirect_to("/rapprochement", "Ligne de relevé introuvable.", "error")
    releve = db.get(BankStatement, ligne.statement_id)
    if releve is None or releve.company_id != company.id:
        return redirect_to("/rapprochement", "Ligne hors dossier.", "error")
    ecriture = db.get(EntryLine, int(entry_line_id)) if entry_line_id.isdigit() else None
    try:
        banking.rapprocher(
            db,
            ligne,
            ecriture,
            type_rapprochement="rapproche" if ecriture is not None else "ajustement",
            motif=motif or None,
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to(
            f"/rapprochement?releve_id={releve.id}", f"Erreur : {exc}", "error"
        )
    return redirect_to(f"/rapprochement?releve_id={releve.id}", "Ligne rapprochée.")


@router.post("/rapprochement/lignes/{ligne_id}/de-rapprocher", dependencies=[Depends(exiger_action("accounting"))])
def de_rapprocher_ligne_web(
    ligne_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Annule le rapprochement d'une ligne de relevé."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    ligne = db.get(BankStatementLine, ligne_id)
    if ligne is None:
        return redirect_to("/rapprochement", "Ligne de relevé introuvable.", "error")
    releve_id = ligne.statement_id
    try:
        banking.de_rapprocher(db, ligne, user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to(
            f"/rapprochement?releve_id={releve_id}", f"Erreur : {exc}", "error"
        )
    return redirect_to(f"/rapprochement?releve_id={releve_id}", "Rapprochement annulé.")



# ---------------------------------------------------------------------------
# Cloture d'exercice et verrouillage de periode (P1.6 — ecart 9)
# ---------------------------------------------------------------------------
@router.post("/parametres/exercices/{year}/cloturer", dependencies=[Depends(exiger_action("management"))])
def cloturer_exercice_web(
    year: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Clôture l'exercice et génère les **à-nouveaux** de l'exercice suivant (écart 9)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    try:
        resultat = cloture.cloturer_exercice(db, company, year, user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to("/parametres/exercices", f"Erreur : {exc}", "error")
    a_nouveaux = resultat.get("a_nouveaux") or {}
    message = (
        f"Exercice {year} clôturé (résultat "
        f"{format_amount(resultat['resultat_net'])} DH)."
    )
    if a_nouveaux.get("genere"):
        message += (
            f" À-nouveaux {a_nouveaux['exercice_cible']} générés : écriture "
            f"{a_nouveaux['entry_number']} ({a_nouveaux['nb_lignes']} lignes, "
            f"{format_amount(a_nouveaux['total_debit'])} DH)."
        )
    elif a_nouveaux:
        message += f" À-nouveaux non générés : {a_nouveaux.get('motif', '')}"
    return redirect_to("/parametres/exercices", message)


@router.post("/parametres/exercices/{year}/verrouiller", dependencies=[Depends(exiger_action("management"))])
def verrouiller_periode_web(
    year: int,
    periode: str = Form(""),
    motif: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Verrouille un mois (1-12) ou l'exercice entier : plus aucune saisie possible."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    try:
        verrou = verrous.verrouiller_periode(
            db,
            company_id=company.id,
            year=year,
            periode=int(periode) if periode.strip() else None,
            motif=motif.strip() or None,
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/parametres/exercices", f"Erreur : {exc}", "error")
    return redirect_to(
        "/parametres/exercices",
        f"Verrouillage posé sur {verrou.libelle} de l'exercice {year} : saisie interdite.",
    )


@router.post("/parametres/exercices/{year}/{statut}", dependencies=[Depends(exiger_action("management"))])
def changer_statut_exercice(
    year: int,
    statut: str,
    motif: str = Form(""),
    regenerer_a_nouveaux: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Change l'etat d'un exercice **par les services metier** (P1, A9/A10).

    - ``open`` : **reouverture encadree** (motif obligatoire, verrous verifies,
      impact sur N+1 restitue et regeneration des a-nouveaux demandee
      explicitement) ;
    - ``closed`` : clôture par le service (controle du bilan) ;
    - ``locked`` : verrouillage definitif trace d'un exercice clos.

    Aucun changement de statut n'est ecrit directement en base.
    """
    if company is None:
        return redirect_to("/parametres/societe", "Créez d'abord votre société.", "warning")
    if statut not in ("open", "closed", "locked"):
        return redirect_to("/parametres/exercices", "Statut invalide.", "error")
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    exercice = selected_fiscal_year(db, company, year)
    if exercice is None:
        return redirect_to("/parametres/exercices", "Exercice introuvable.", "error")
    try:
        if statut == "open":
            resultat = cloture.reouvrir_exercice(
                db,
                company,
                year,
                motif=motif,
                user_id=user.id,
                regenerer_a_nouveaux=regenerer_a_nouveaux == "1",
            )
            db.commit()
            return redirect_to(
                "/parametres/exercices",
                f"Exercice {year} réouvert (motif tracé). Impact : "
                f"{resultat['impact_suivant']}.",
                "warning",
            )
        if statut == "closed":
            resultat = cloture.cloturer_exercice(db, company, year, user_id=user.id)
            db.commit()
            return redirect_to(
                "/parametres/exercices",
                f"Exercice {year} clôturé : résultat net "
                f"{format_amount(resultat['resultat_net'])} DH, à-nouveaux "
                f"{'générés' if resultat['a_nouveaux'] else 'non générés'}.",
            )
        resultat = cloture.verrouiller_exercice(
            db, company, year, motif=motif, user_id=user.id
        )
        db.commit()
        return redirect_to(
            "/parametres/exercices",
            f"Exercice {year} verrouillé définitivement (motif tracé).",
            "warning",
        )
    except AccountingError as exc:
        db.rollback()
        return redirect_to("/parametres/exercices", f"Opération refusée : {exc}", "error")


@router.post("/parametres/verrous/{lock_id}/deverrouiller", dependencies=[Depends(exiger_action("management"))])
def deverrouiller_periode_web(
    lock_id: int,
    motif: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Déverrouille une période (ADMIN / EXPERT_COMPTABLE, avec motif tracé)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *("ADMIN", "EXPERT_COMPTABLE")):
        raise NotAuthorized()
    verrou = db.get(PeriodLock, lock_id)
    if verrou is None or verrou.company_id != company.id:
        return redirect_to("/parametres/exercices", "Verrou introuvable.", "error")
    try:
        verrous.deverrouiller_periode(db, verrou, motif=motif, user_id=user.id)
        db.commit()
    except AccountingError as exc:
        db.rollback()
        return redirect_to("/parametres/exercices", f"Erreur : {exc}", "error")
    return redirect_to("/parametres/exercices", "Période déverrouillée (motif tracé).")



# ---------------------------------------------------------------------------
# Stocks et inventaire permanent (P1.3)
# ---------------------------------------------------------------------------
@router.get("/stocks", response_class=HTMLResponse)
def page_stocks(
    request: Request,
    year: int | None = Query(default=None),
    sous_seuil: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Etat de stock valorise (CMUP/FIFO), alertes de seuil et controles du module."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    return render(
        request,
        "stocks_liste.html",
        user=user,
        company=company,
        title="Stocks",
        active="stocks",
        exercice=exercice,
        etat=magasin.etat_stocks(db, company.id, sous_seuil=sous_seuil == "1"),
        articles=magasin.list_items(db, company.id),
        methodes=VALUATION_METHOD_LABELS,
        controles=magasin.controles_stocks(db, company.id, exercice),
        variation=magasin.variation_stocks(db, company.id, exercice),
        sous_seuil=sous_seuil,
    )


@router.post("/stocks/article", dependencies=[Depends(exiger_action("accounting"))])
def creer_article_web(
    reference: str = Form(...),
    label: str = Form(...),
    stock_account: str = Form("3111"),
    unit: str = Form("U"),
    family: str = Form(""),
    valuation_method: str = Form("cmup"),
    alert_threshold: str = Form("0"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Cree une fiche article (compte de stock 3xxx, methode de valorisation)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        article = magasin.creer_article(
            db,
            company=company,
            reference=reference,
            label=label,
            stock_account=stock_account,
            unit=unit,
            family=family.strip() or None,
            valuation_method=valuation_method,
            alert_threshold=safe_float(alert_threshold, 0),
            user_id=user.id,
        )
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/stocks", f"Erreur : {exc}", "error")
    return redirect_to(
        "/stocks",
        f"Article {article.reference} créé (compte {article.stock_account}, "
        f"{magasin.VALUATION_METHOD_LABELS.get(article.valuation_method, '')}).",
    )


@router.post("/stocks/{reference}/mouvement", dependencies=[Depends(exiger_action("accounting"))])
def mouvement_stock_web(
    reference: str,
    movement_date: str = Form(...),
    movement_type: str = Form("entree"),
    quantity: str = Form(...),
    unit_cost: str = Form(""),
    reason: str = Form("achat"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Enregistre une entree ou une sortie valorisee (CMUP/FIFO) et son ecriture."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        article = magasin.get_item(db, company.id, reference)
        mouvement = magasin.enregistrer_mouvement(
            db,
            article=article,
            movement_date=date.fromisoformat(movement_date),
            movement_type=movement_type,
            quantity=safe_float(quantity, 0),
            unit_cost=safe_float(unit_cost, 0) if unit_cost.strip() else None,
            reason=reason,
            user_id=user.id,
        )
        operation = magasin.comptabiliser_mouvement(db, mouvement, user_id=user.id)
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/stocks", f"Erreur : {exc}", "error")
    return redirect_to(
        "/stocks",
        f"{'Entrée' if mouvement.quantity > 0 else 'Sortie'} de "
        f"{abs(mouvement.quantity)} {article.unit} sur {article.reference} : "
        f"{format_amount(abs(mouvement.value))} DH (écriture {operation['entry_number']}).",
    )


@router.post("/stocks/stock-final", dependencies=[Depends(exiger_action("accounting"))])
def stock_final_web(
    exercice: int = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Constate le stock final et la variation (regime intermittent, 3111 / 6114)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        resultat = magasin.constater_stock_final(db, company, exercice, user_id=user.id)
        db.commit()
    except (AccountingError, ValueError) as exc:
        db.rollback()
        return redirect_to("/stocks", f"Erreur : {exc}", "error")
    if not resultat["genere"]:
        return redirect_to(
            "/stocks", f"Stock final {exercice} : {resultat['motif']}", "warning"
        )
    return redirect_to(
        "/stocks",
        f"Stock final {exercice} constaté : écriture {resultat['entry_number']} "
        f"(écart {format_amount(resultat['total_ecart'])} DH).",
    )


# ---------------------------------------------------------------------------
# Depot au greffe du tribunal (P1.5)
# ---------------------------------------------------------------------------
@router.get("/greffe", response_class=HTMLResponse)
def page_greffe(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Dossier de depot au greffe : checklist, controles, suivi des 7 etats."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    depot = depot_greffe.depot_par_exercice(db, company.id, exercice)
    return render(
        request,
        "greffe_dossier.html",
        user=user,
        company=company,
        title="Dépôt au greffe",
        active="greffe",
        exercice=exercice,
        depot=depot,
        etats=depot_greffe.GREFFE_ETAT_LABELS,
        etats_possibles=(
            [
                (code, depot_greffe.GREFFE_ETAT_LABELS[code])
                for code in depot_greffe.GREFFE_TRANSITIONS.get(depot.statut, ())
            ]
            if depot is not None
            else []
        ),
        moyens=depot_greffe.GREFFE_MOYEN_LABELS,
        catalogue=depot_greffe.checklist(db, depot) if depot else [],
        pieces_disponibles=depot_greffe.CATALOGUE_PIECES if depot else [],
        completude=depot_greffe.taux_completude(db, depot) if depot else None,
        controles=depot_greffe.controles_depot(db, depot) if depot else [],
        alertes=depot_greffe.alertes_depot(db, depot) if depot else [],
        taxes=(
            {
                "montant": depot.montant_taxes,
                "paye": depot_greffe.total_paye(db, depot),
                "solde": depot_greffe.solde_taxes(db, depot),
            }
            if depot
            else None
        ),
        journal=list(depot.events) if depot else [],
        dossiers=depot_greffe.list_depots(db, company.id),
        formes=depot_greffe.FORMES_SUPPORTEES,
        portail=depot_greffe.URL_PORTAIL,
    )


@router.post("/greffe/dossier", dependencies=[Depends(exiger_action("accounting"))])
def creer_dossier_greffe_web(
    exercice: int = Form(...),
    forme_juridique: str = Form(""),
    date_ag: str = Form(""),
    montant_taxes: str = Form("0"),
    notes: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Cree le dossier de depot de l'exercice (date limite : cloture + 6 mois)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        depot = depot_greffe.creer_depot(
            db,
            company=company,
            exercice=exercice,
            user_id=user.id,
            forme_juridique=forme_juridique or None,
            date_ag=date.fromisoformat(date_ag) if date_ag else None,
            montant_taxes=montant_taxes or "0",
            notes=notes or None,
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Dossier {depot.exercice} créé (forme {depot.forme_juridique}) — date limite "
        f"d'AG et de dépôt : {depot.date_limite_depot.strftime('%d/%m/%Y')}.",
    )


def _dossier_web(
    db: Session, company: Company, deposit_id: int
):
    """Retrouve un dossier de depot en le cloisonnant a la societe active."""
    try:
        return depot_greffe.get_depot(db, company.id, deposit_id), None
    except depot_greffe.GreffeError as exc:
        return None, redirect_to("/greffe", f"Erreur : {exc}", "error")


@router.post("/greffe/{deposit_id}/pieces/generer", dependencies=[Depends(exiger_action("accounting"))])
def generer_pieces_greffe_web(
    deposit_id: int,
    date_ag: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Genere les pieces produites par l'application (etats, bordereau, rapport, PV).

    Le **rapport de gestion** et le **PV d'AG** sont rediges a partir des comptes
    de l'exercice (P1 greffe) : la **date d'assemblée générale** est obligatoire
    (formulaire ou date deja enregistree sur le dossier) — elle est reportee sur
    le PV.
    """
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        date_assemblee = date.fromisoformat(date_ag) if date_ag.strip() else None
    except ValueError:
        return redirect_to("/greffe", f"Date d'AG invalide : « {date_ag} ».", "error")
    try:
        resultat = depot_greffe.generer_pieces(
            db, depot, company=company, user_id=user.id, date_ag=date_assemblee
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"{len(resultat['documents'])} pièce(s) générée(s) : "
        + ", ".join(document.nom_fichier for document in resultat["documents"]),
    )


@router.post("/greffe/{deposit_id}/pieces", dependencies=[Depends(exiger_action("accounting"))])
def televerser_piece_greffe_web(
    deposit_id: int,
    piece_code: str = Form(...),
    fichier: UploadFile = File(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Televerse une piece PDF du dossier (controle 10 Mo du portail)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        document = depot_greffe.ajouter_piece(
            db,
            depot,
            piece_code=piece_code,
            nom_fichier=fichier.filename,
            contenu=fichier.file.read(),
            user_id=user.id,
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Pièce « {document.libelle} » archivée "
        f"({depot_greffe.taille_lisible(document.taille_octets)}, "
        f"SHA-256 {document.hash_sha256[:16]}…).",
    )


@router.post("/greffe/{deposit_id}/pieces/{piece_code}/supprimer", dependencies=[Depends(exiger_action("accounting"))])
def supprimer_piece_greffe_web(
    deposit_id: int,
    piece_code: str,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Retire une piece du dossier (fichier archive et ligne)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        supprime = depot_greffe.supprimer_piece(db, depot, piece_code, user_id=user.id)
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    if not supprime:
        return redirect_to("/greffe", "Pièce introuvable dans ce dossier.", "warning")
    return redirect_to(f"/greffe?year={depot.exercice}", "Pièce retirée du dossier.")


@router.post("/greffe/{deposit_id}/etat", dependencies=[Depends(exiger_action("accounting"))])
def changer_etat_greffe_web(
    deposit_id: int,
    etat: str = Form(...),
    motif: str = Form(""),
    forcer: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Fait evoluer le dossier dans les 7 etats du portail (transitions controlees)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        depot_greffe.changer_etat(
            db,
            depot,
            etat,
            motif=motif or None,
            user_id=user.id,
            forcer_hors_delai=forcer == "1",
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Dossier {depot.exercice} : état « {depot.etat_libelle} » enregistré.",
    )


@router.post("/greffe/{deposit_id}/paiement", dependencies=[Depends(exiger_action("accounting"))])
def paiement_greffe_web(
    deposit_id: int,
    montant: str = Form(...),
    moyen: str = Form("cmi"),
    reference: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Enregistre le paiement des taxes (delai de 3 jours des l'approbation)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        depot_greffe.enregistrer_paiement(
            db,
            depot,
            montant=montant,
            moyen=moyen,
            reference=reference or None,
            user_id=user.id,
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    solde = depot_greffe.solde_taxes(db, depot)
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Paiement de {format_amount(montant)} DH enregistré — reste à payer "
        f"{format_amount(solde)} DH.",
    )


@router.post("/greffe/{deposit_id}/certificat", dependencies=[Depends(exiger_action("accounting"))])
def certificat_greffe_web(
    deposit_id: int,
    fichier: UploadFile = File(...),
    reference: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Archive le certificat de depot signe (preuve legale, SHA-256 en base)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        depot_greffe.enregistrer_certificat(
            db,
            depot,
            nom_fichier=fichier.filename,
            contenu=fichier.file.read(),
            reference=reference or None,
            user_id=user.id,
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Certificat de dépôt archivé (SHA-256 {depot.certificat_hash[:16]}…).",
    )


@router.post("/greffe/{deposit_id}/amende", dependencies=[Depends(exiger_action("accounting"))])
def amende_greffe_web(
    deposit_id: int,
    montant: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Provisionne l'amende hors delai (dotation 6195 / provision 1515)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        resultat = depot_greffe.comptabiliser_amende(
            db, company, depot, montant=montant, user_id=user.id
        )
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/greffe?year={depot.exercice}",
        f"Amende provisionnée : écriture {resultat['entry_number']} "
        f"({format_amount(resultat['montant'])} DH en 6195 / 1515).",
    )


@router.get("/greffe/{deposit_id}/dossier")
def telecharger_dossier_greffe_web(
    deposit_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Archive ZIP du dossier (pieces PDF + bordereau + manifeste des empreintes)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        archive = depot_greffe.assembler_dossier(db, company, depot)
        # L'assemblage journalise `GREFFE_ARCHIVE_BUILT` (piste d'audit fiable,
        # loi 09-08) ; `get_db` ne commite jamais : sans ce commit explicite, la
        # trace serait perdue au `close()` de la session et le telechargement
        # d'archive resterait un evenement non trace. Aucune donnee metier n'est
        # ecrite par cette route : seule la ligne d'audit (append-only) est
        # persistee, le dossier de depot reste inchange.
        db.commit()
    except (depot_greffe.GreffeError, ValueError) as exc:
        db.rollback()
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": (
                f'attachment; filename="Dossier_greffe_{depot.exercice}.zip"'
            )
        },
    )


@router.get("/greffe/{deposit_id}/bordereau.pdf")
def bordereau_greffe_web(
    deposit_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Bordereau recapitulatif du dossier (PDF)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    return _reponse_pdf(
        depot_greffe.pdf_recapitulatif_dossier(db, company, depot),
        f"Bordereau_greffe_{depot.exercice}.pdf",
    )


@router.get("/greffe/{deposit_id}/attestation.pdf")
def attestation_greffe_web(
    deposit_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Attestation de paiement des taxes (PDF)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    return _reponse_pdf(
        depot_greffe.pdf_attestation_paiement(db, company, depot),
        f"Attestation_paiement_taxes_{depot.exercice}.pdf",
    )


@router.get("/greffe/{deposit_id}/certificat.pdf")
def certificat_pdf_greffe_web(
    deposit_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Telechargement du certificat de depot archive."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    depot, erreur = _dossier_web(db, company, deposit_id)
    if erreur is not None:
        return erreur
    try:
        contenu = depot_greffe.lire_certificat(depot)
    except depot_greffe.GreffeError as exc:
        return redirect_to("/greffe", f"Erreur : {exc}", "error")
    return _reponse_pdf(contenu, depot.certificat_nom or "certificat_depot.pdf")


# ---------------------------------------------------------------------------
# Paie et DTS « 9421 » (P1.4)
# ---------------------------------------------------------------------------
@router.get("/paie", response_class=HTMLResponse)
def page_paie(
    request: Request,
    year: int | None = Query(default=None),
    periode: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Paie : salaries, bulletins du mois, ecriture, etats et DTS « 9421 »."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    periode = periode or f"{exercice}-01"
    run = paie.get_run(db, company.id, periode)
    try:
        dts_modele = edi_dts.construire_dts(db, company, exercice)
    except edi_dts.DtsError:
        dts_modele = None
    return render(
        request,
        "paie_liste.html",
        user=user,
        company=company,
        title="Paie",
        active="paie",
        exercice=exercice,
        periode=periode,
        employes=paie.list_employes(db, company.id, actifs_seulement=False),
        run=run,
        bulletins=paie.list_bulletins(db, run) if run else [],
        controles=paie.controles_paie(db, company.id, periode),
        livre=paie.livre_de_paie(db, company.id, exercice),
        cotisations=paie.etat_cotisations(db, company.id, exercice),
        dts=dts_modele,
        dts_declarations=edi_dts.list_declarations(db, company.id),
        contrats=paie.CONTRAT_LABELS,
        situations=paie.SITUATION_LABELS,
        paiements=paie.PAIEMENT_PAIE_LABELS,
    )


@router.post("/paie/salarie", dependencies=[Depends(exiger_action("accounting"))])
def creer_salarie_web(
    matricule: str = Form(...),
    nom: str = Form(...),
    date_entree: str = Form(...),
    cin: str = Form(""),
    cnss: str = Form(""),
    situation_familiale: str = Form("celibataire"),
    enfants: int = Form(0),
    type_contrat: str = Form("cdi"),
    fonction: str = Form(""),
    salaire_base: str = Form("0"),
    exoneration: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Cree la fiche salarie et son premier element contractuel de remuneration."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        employe = paie.creer_employe(
            db,
            company=company,
            matricule=matricule,
            nom=nom,
            date_entree=date.fromisoformat(date_entree),
            cin=cin or None,
            cnss=cnss or None,
            situation_familiale=situation_familiale,
            enfants=enfants,
            type_contrat=type_contrat,
            fonction=fonction or None,
            exoneration_art_57_20=exoneration == "1",
            user_id=user.id,
        )
        if Decimal(salaire_base or "0") > 0:
            paie.ajouter_contrat(
                db,
                employe,
                salaire_base=salaire_base,
                date_effet=date.fromisoformat(date_entree),
                user_id=user.id,
            )
        db.commit()
    except (paie.PayrollError, ValueError) as exc:
        db.rollback()
        return redirect_to("/paie", f"Erreur : {exc}", "error")
    return redirect_to(
        "/paie",
        f"Salarié {employe.matricule} créé ({employe.personnes_a_charge} personne(s) "
        "à charge).",
    )


@router.post("/paie/preparer", dependencies=[Depends(exiger_action("accounting"))])
def preparer_paie_web(
    periode: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Prepare (calcule) la paie de la periode demandee."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    try:
        run = paie.preparer_paie(db, company, periode, user_id=user.id)
        db.commit()
    except (paie.PayrollError, ValueError) as exc:
        db.rollback()
        return redirect_to("/paie", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/paie?periode={periode}",
        f"Paie {periode} préparée : {len(paie.list_bulletins(db, run))} bulletin(s), "
        f"net {format_amount(run.total_net)} DH.",
    )


@router.post("/paie/valider", dependencies=[Depends(exiger_action("management"))])
def valider_paie_web(
    periode: str = Form(...),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Valide la paie : ecriture globale (equilibre controle) et bulletins figes."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    run = paie.get_run(db, company.id, periode)
    if run is None:
        return redirect_to("/paie", f"Aucune paie préparée pour {periode}.", "warning")
    try:
        ecriture = paie.valider_paie(db, run, user_id=user.id)
        db.commit()
    except (paie.PayrollError, ValueError) as exc:
        db.rollback()
        return redirect_to("/paie", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/paie?periode={periode}",
        f"Paie {periode} validée : écriture {ecriture.entry_number} "
        f"({format_amount(run.total_brut)} DH de brut).",
    )


@router.post("/paie/payer", dependencies=[Depends(exiger_action("management"))])
def payer_paie_web(
    periode: str = Form(...),
    mode: str = Form("virement"),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Regle le net a payer (virement 5141 ou caisse 5161)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    run = paie.get_run(db, company.id, periode)
    if run is None:
        return redirect_to("/paie", f"Aucune paie préparée pour {periode}.", "warning")
    try:
        ecriture = paie.payer_paie(db, run, mode=mode, user_id=user.id)
        db.commit()
    except (paie.PayrollError, ValueError) as exc:
        db.rollback()
        return redirect_to("/paie", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/paie?periode={periode}",
        f"Salaires réglés par {mode} : écriture {ecriture.entry_number} "
        f"({format_amount(run.total_net)} DH).",
    )


@router.get("/paie/bulletin/{payslip_id}/pdf")
def bulletin_pdf_web(
    payslip_id: int,
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Bulletin de paie (PDF, gabarit P1.1)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    bulletin = db.get(Payslip, payslip_id)
    if bulletin is None or bulletin.company_id != company.id:
        return redirect_to("/paie", "Bulletin introuvable dans ce dossier.", "error")
    pdf = documents_pdf.pdf_bulletin_paie(paie.bulletin_dict(db, company, bulletin))
    return _reponse_pdf(
        pdf,
        documents_pdf.nom_fichier_pdf("Bulletin_paie", bulletin.periode, payslip_id),
    )


@router.get("/paie/dts.xml")
def dts_xml_web(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Fichier XML EDI de la DTS « 9421 »."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    return redirect_to("/paie", edi_dts.DTS_HOLD, "error")


@router.get("/paie/dts.pdf")
def dts_pdf_web(
    request: Request,
    year: int | None = Query(default=None),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Fiche recapitulative de la DTS (PDF)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    try:
        modele = edi_dts.construire_dts(db, company, exercice)
    except edi_dts.DtsError as exc:
        return redirect_to("/paie", f"Erreur : {exc}", "error")
    return _reponse_pdf(
        edi_dts.pdf_bordereau_dts(modele), f"CONTROLE_NON_DEPOSABLE_DTS_{exercice}.pdf"
    )


# ---------------------------------------------------------------------------
# IS & liasse fiscale EDI Simpl-IS (P2.1)
# ---------------------------------------------------------------------------
ROLES_LIASSE = ("ADMIN", "EXPERT_COMPTABLE", "COMPTABLE")
ROLES_DEPOT_LIASSE = ("ADMIN", "EXPERT_COMPTABLE")


def _date_option(valeur: str) -> date | None:
    """Date de formulaire (`AAAA-MM-JJ`) ; vide -> None."""
    valeur = (valeur or "").strip()
    if not valeur:
        return None
    try:
        return date.fromisoformat(valeur)
    except ValueError as exc:
        raise ValueError(f"Date invalide « {valeur} » (format attendu AAAA-MM-JJ).") from exc


def _dossier_liasse_web(db, company, exercice: int, modele: str) -> tuple[dict, dict | None]:
    """Dossier de liasse + fichier EDI controle (l'ecran reste consultable)."""
    dossier = liasse_edi.dossier_liasse(db, company, exercice, modele=modele)
    try:
        production = liasse_edi.produire_liasse_xml(
            db, company, exercice, modele=modele, forcer=True
        )
    except liasse_edi.LiasseError:
        production = None
    return dossier, production


@router.get("/liasse", response_class=HTMLResponse)
def page_liasse(
    request: Request,
    year: int | None = Query(default=None),
    modele: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """IS & liasse fiscale : resultat fiscal, liasse, EFI assiste et depot."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    modele_choisi = modele or liasse_edi.MODELE_PAR_DEFAUT
    dossier = None
    production = None
    erreur = ""
    try:
        dossier, production = _dossier_liasse_web(db, company, exercice, modele_choisi)
    except Exception as exc:  # exercice absent, modele inconnu, schema illisible
        erreur = str(exc)
    return render(
        request,
        "liasse.html",
        user=user,
        company=company,
        title="IS & liasse fiscale",
        active="liasse",
        exercice=exercice,
        modele_choisi=modele_choisi,
        modeles=[
            (nom, liasse_edi.MODELE_LABELS.get(nom, nom))
            for nom in liasse_edi.MODELES_LIASSE
        ],
        dossier=dossier,
        production=production,
        erreur=erreur,
        declarations=liasse_edi.list_declarations(db, company.id),
    )


@router.post("/liasse/enregistrer", dependencies=[Depends(exiger_action("accounting"))])
def liasse_enregistrer_web(
    year: int = Form(...),
    modele: str = Form(""),
    mode_depot: str = Form("EFI"),
    avec_xml: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Enregistre la liasse (tableaux, cellules) et sa declaration (brouillon)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *ROLES_LIASSE):
        raise NotAuthorized()
    modele_choisi = modele or liasse_edi.MODELE_PAR_DEFAUT
    try:
        liasse = liasse_edi.dossier_liasse(db, company, year, modele=modele_choisi)["liasse"]
        xml = validation = None
        if avec_xml == "1":
            production = liasse_edi.produire_liasse_xml(
                db, company, year, modele=modele_choisi
            )
            xml = production["xml"]
            validation = production["validation"]
        declaration = liasse_edi.enregistrer_liasse(
            db,
            company,
            liasse,
            mode_depot=mode_depot,
            xml=xml,
            validation=validation,
            user_id=user.id,
        )
        db.commit()
    except liasse_edi.LiasseError as exc:
        db.rollback()
        return redirect_to(
            f"/liasse?year={year}&modele={modele_choisi}", f"Erreur : {exc}", "error"
        )
    return redirect_to(
        f"/liasse?year={year}&modele={modele_choisi}",
        f"Liasse {declaration.periode} enregistrée ({declaration.nb_lignes} cellule(s), "
        f"dépôt {declaration.mode_depot}).",
    )


@router.post("/liasse/depot", dependencies=[Depends(exiger_action("management"))])
def liasse_depot_web(
    year: int = Form(...),
    modele: str = Form(""),
    jour: str = Form(""),
    accuse_le: str = Form(""),
    motif_rejet: str = Form(""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Enregistre le depot (ou l'accuse de reception) dans le registre."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    if company is None or not can_access(db, user.id, company.id, *ROLES_DEPOT_LIASSE):
        raise NotAuthorized()
    declaration = liasse_edi.declaration_liasse(db, company.id, year)
    if declaration is None:
        return redirect_to(
            f"/liasse?year={year}",
            "Aucune liasse enregistrée : enregistrez-la d'abord.",
            "warning",
        )
    try:
        liasse_edi.soumettre_declaration(
            db,
            declaration,
            jour=_date_option(jour),
            accuse_le=_date_option(accuse_le),
            motif_rejet=motif_rejet.strip() or None,
            user_id=user.id,
        )
        db.commit()
    except (liasse_edi.LiasseError, ValueError) as exc:
        db.rollback()
        return redirect_to(f"/liasse?year={year}&modele={modele}", f"Erreur : {exc}", "error")
    return redirect_to(
        f"/liasse?year={year}&modele={modele}",
        f"Dépôt enregistré : déclaration « {declaration.statut_libelle} ».",
    )


@router.get("/etats/liasse.xml")
def liasse_xml_web(
    request: Request,
    year: int | None = Query(default=None),
    modele: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Fichier XML EDI de la liasse (refuse si bloquant ou si le XSD le rejette)."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    modele_choisi = modele or liasse_edi.MODELE_PAR_DEFAUT
    try:
        production = liasse_edi.produire_liasse_xml(
            db, company, exercice, modele=modele_choisi
        )
    except liasse_edi.LiasseError as exc:
        return redirect_to(
            f"/liasse?year={exercice}&modele={modele_choisi}", f"Erreur : {exc}", "error"
        )
    return Response(
        content=production["xml"].encode("utf-8"),
        media_type="application/xml",
        headers={
            "Content-Disposition": f'attachment; filename="{production["nom_fichier"]}"'
        },
    )


@router.get("/etats/liasse-efi.csv")
def liasse_efi_csv_web(
    request: Request,
    year: int | None = Query(default=None),
    modele: str = Query(default=""),
    user: User = Depends(get_web_user),
    company: Company | None = Depends(get_web_company),
    db: Session = Depends(get_db),
) -> Response:
    """Etat de saisie EFI (CSV) : `codeEdi`, libelle, valeur, lignes a completer."""
    redirection = _societe_pdf(company)
    if redirection is not None:
        return redirection
    exercice = read_year(request, db, company, year, date.today().year)
    modele_choisi = modele or liasse_edi.MODELE_PAR_DEFAUT
    try:
        liasse = liasse_edi.dossier_liasse(db, company, exercice, modele=modele_choisi)[
            "liasse"
        ]
        contenu = liasse_edi.efi_liasse_csv(liasse)
    except liasse_edi.LiasseError as exc:
        return redirect_to(
            f"/liasse?year={exercice}&modele={modele_choisi}", f"Erreur : {exc}", "error"
        )
    return Response(
        content=contenu,
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="LIASSE_EFI_{exercice}_'
                f'{company.fiscal_id or "IF"}.csv"'
            )
        },
    )
