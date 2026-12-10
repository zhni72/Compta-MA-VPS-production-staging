"""WORKSPACE-01: structures contextuelles, distinctes des identités IAM."""
from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, ForeignKeyConstraint, Index, String, true, false
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class Organization(Base):
    __tablename__ = 'organizations'
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(180))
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
