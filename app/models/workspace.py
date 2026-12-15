"""WORKSPACE-01: structures contextuelles, distinctes des identités IAM."""
from __future__ import annotations

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, ForeignKeyConstraint, Index, String, LargeBinary, true, false
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class Organization(Base):
    __tablename__ = 'organizations'
    __table_args__ = (CheckConstraint("kind IN ('legacy','enterprise','cabinet')", name='ck_workspace_org_kind'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(20), default="legacy", server_default="legacy")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class OrganizationMembership(Base):
    __tablename__ = 'organization_memberships'
    organization_id: Mapped[int] = mapped_column(ForeignKey('organizations.id'), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    is_org_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class CompanyRoleAssignment(Base):
    __tablename__ = 'company_role_assignments'
    __table_args__ = (
        ForeignKeyConstraint(['company_id','organization_id'], ['companies.id','companies.organization_id'], name='fk_ws_assignment_company_org'),
        ForeignKeyConstraint(['organization_id','user_id'], ['organization_memberships.organization_id','organization_memberships.user_id'], name='fk_ws_assignment_membership'),
        Index('ix_ws_assignment_user', 'user_id', 'company_id'),
    )
    company_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(primary_key=True)
    role_id: Mapped[int] = mapped_column(ForeignKey('roles.id'), primary_key=True)
    organization_id: Mapped[int] = mapped_column()


class PlatformAdminAssignment(Base):
    __tablename__ = 'platform_admin_assignments'
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)


class CompanyAccount(Base):
    __tablename__ = 'company_accounts'
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey('accounts.id'), primary_key=True)
    label: Mapped[str] = mapped_column(String(180))
    is_collectif: Mapped[bool] = mapped_column(Boolean)
    is_active: Mapped[bool] = mapped_column(Boolean)


class ProfessionalInvitation(Base):
    """Private scope; never a public signup or a global IAM role."""
    __tablename__ = 'professional_invitations'
    __table_args__ = (
        ForeignKeyConstraint(['company_id', 'organization_id'], ['companies.id', 'companies.organization_id'], name='fk_pro_inv_company_org'),
        CheckConstraint("(company_id IS NULL AND role_code IS NULL AND org_admin) OR (company_id IS NOT NULL AND role_code IS NOT NULL AND NOT org_admin)", name='ck_pro_inv_scope'),
    )
    request_id: Mapped[int] = mapped_column(ForeignKey('account_requests.id'), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey('organizations.id'))
    company_id: Mapped[int | None] = mapped_column()
    role_code: Mapped[str | None] = mapped_column(ForeignKey('roles.code'))
    org_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class OrganizationLogo(Base):
    """Optional, sanitized organization image. No change to accounting records."""
    __tablename__ = 'organization_logos'
    organization_id: Mapped[int] = mapped_column(ForeignKey('organizations.id'), primary_key=True)
    png: Mapped[bytes] = mapped_column(LargeBinary)


class CompanyLogo(Base):
    """Issuer identity, never inherited from the cabinet."""
    __tablename__ = 'company_logos'
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), primary_key=True)
    png: Mapped[bytes] = mapped_column(LargeBinary)
