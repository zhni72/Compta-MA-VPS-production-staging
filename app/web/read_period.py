"""Preference de consultation uniquement, jamais une habilitation ni une date de saisie."""
import hashlib
import hmac
from sqlalchemy import select
from app.core.config import settings
from app.models import FiscalYear

COOKIE = "compta_read_period"


def _signature(request, value):
    token = request.cookies.get("compta_session", "")
    return hmac.new(settings.secret_key.encode(), f"read-period:{token}:{value}".encode(), hashlib.sha256).hexdigest()


def preference_cookie(request, company_id, year):
    value = f"{company_id}:{year}"
    return f"{value}:{_signature(request, value)}"


def preferred_year(request, db, company, allowed_years=None):
    if company is None or not request.cookies.get("compta_session"):
        return None
    raw = request.cookies.get(COOKIE, "")
    try:
        cid, year, signature = raw.split(":")
        if len(cid) > 20 or len(year) != 4 or not cid.isascii() or not year.isascii() or not cid.isdecimal() or not year.isdecimal():
            return None
        if int(cid) != company.id or not hmac.compare_digest(signature, _signature(request, f"{cid}:{year}")):
            return None
        y = int(year)
    except (ValueError, TypeError):
        return None
    if allowed_years is not None:
        return y if y in allowed_years else None
    return y if db.scalar(select(FiscalYear.id).where(FiscalYear.company_id == company.id, FiscalYear.year == y)) is not None else None


def read_year(request, db, company, explicit, default):
    # Explicit URL/form GET always wins; legacy default is unchanged without a preference.
    chosen = explicit or preferred_year(request, db, company) or default
    request.state.read_year = chosen
    return chosen
