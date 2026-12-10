"""Autorisations métier partagées par les routes et les gabarits Web."""
from __future__ import annotations

ADMIN_ROLES = ("ADMIN",)
MANAGEMENT_ROLES = ("ADMIN", "EXPERT_COMPTABLE")
ACCOUNTING_ROLES = (*MANAGEMENT_ROLES, "COMPTABLE")
SALES_ROLES = (*ACCOUNTING_ROLES, "COMMERCIAL")
PAYMENT_ROLES = (*ACCOUNTING_ROLES, "CAISSIER")
WEB_ACTION_ROLES = {
    "admin": ADMIN_ROLES,
    "management": MANAGEMENT_ROLES,
    "accounting": ACCOUNTING_ROLES,
    "sales": SALES_ROLES,
    # Contrat Web historique DEMO-04 : CAISSIER peut créer un tiers.
    "tiers": (*SALES_ROLES, "CAISSIER"),
    "payment": PAYMENT_ROLES,
}


def has_roles(user, *codes: str, company_id=None) -> bool:
    from sqlalchemy.orm import object_session
    from app.core.workspace_policy import can_access
    db = object_session(user) if user is not None else None
    return bool(db is not None and company_id is not None and can_access(db, user.id, company_id, *codes))


def can_web_action(user, action: str, *, company_id=None) -> bool:
    from sqlalchemy.orm import object_session
    from app.core.workspace_policy import is_platform_admin
    if action == 'admin':
        db = object_session(user) if user is not None else None
        return bool(db is not None and is_platform_admin(db, user.id))
    roles = WEB_ACTION_ROLES.get(action)
    return bool(roles and has_roles(user, *roles, company_id=company_id))
