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


def has_roles(user, *codes: str) -> bool:
    return bool(user is not None and (user.is_superadmin or user.role_codes.intersection(codes)))


def can_web_action(user, action: str) -> bool:
    roles = WEB_ACTION_ROLES.get(action)
    return bool(roles and has_roles(user, *roles))
