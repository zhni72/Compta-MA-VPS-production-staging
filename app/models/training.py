"""WORKSPACE-02 : espaces d'exercice distincts des identités et des dossiers historiques."""
from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, false, text
from sqlalchemy.schema import conv
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class TrainingSpace(Base):
    __tablename__ = 'training_spaces'
    __table_args__ = (
        ForeignKeyConstraint(['company_id', 'organization_id'], ['companies.id', 'companies.organization_id'], name='fk_training_company_org'),
        CheckConstraint("(kind = 'individual' AND owner_id IS NOT NULL) OR (kind = 'group' AND owner_id IS NULL)", name=conv('ck_training_space_kind')),
        CheckConstraint('ends_at > starts_at', name=conv('ck_training_space_dates')),
        CheckConstraint("max_learners IS NULL OR (max_learners BETWEEN 1 AND 500 AND kind = 'group')", name=conv("ck_training_capacity")),
        CheckConstraint("parent_group_id IS NULL OR kind = 'individual'", name=conv('ck_training_parent_kind')),
        UniqueConstraint('parent_group_id', 'owner_id', name='uq_training_group_owner'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(unique=True)
    company_id: Mapped[int] = mapped_column(unique=True)
    name: Mapped[str] = mapped_column(String(150))
    kind: Mapped[str] = mapped_column(String(12))
    owner_id: Mapped[int | None] = mapped_column(ForeignKey('users.id'))
    parent_group_id: Mapped[int | None] = mapped_column(ForeignKey('training_spaces.id'))
    starts_at: Mapped[datetime] = mapped_column(DateTime)
    ends_at: Mapped[datetime] = mapped_column(DateTime)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    objectives: Mapped[str] = mapped_column(Text, default="", server_default="")
    max_learners: Mapped[int | None] = mapped_column()
    responsible_trainer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", name="fk_training_responsible_trainer"))
    draft: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", name="fk_training_closed_by"))
    closed_pending: Mapped[int | None] = mapped_column()


class TrainingMember(Base):
    __tablename__ = 'training_members'
    __table_args__ = (
        CheckConstraint("kind IN ('learner', 'trainer')", name=conv('ck_training_member_kind')),
        Index('ix_training_members_user', 'user_id'),
    )
    space_id: Mapped[int] = mapped_column(ForeignKey('training_spaces.id'), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class TrainingTask(Base):
    __tablename__ = 'training_tasks'
    __table_args__ = (
        CheckConstraint("(work_type = 'text' AND fiscal_year IS NULL) OR (work_type = 'entry' AND fiscal_year IS NOT NULL)", name=conv('ck_training_task_work_type')),
    )
    work_type: Mapped[str] = mapped_column(String(12), default="text", server_default="text")
    fiscal_year: Mapped[int | None] = mapped_column()
    id: Mapped[int] = mapped_column(primary_key=True)
    space_id: Mapped[int] = mapped_column(ForeignKey('training_spaces.id'), index=True)
    title: Mapped[str] = mapped_column(String(150))
    instructions: Mapped[str] = mapped_column(Text)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime)


class TrainingSubmission(Base):
    __tablename__ = 'training_submissions'
    __table_args__ = (CheckConstraint('score IS NULL OR (score >= 0 AND score <= 20)', name=conv('ck_training_score')),)
    task_id: Mapped[int] = mapped_column(ForeignKey('training_tasks.id'), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id'), primary_key=True)
    answer: Mapped[str] = mapped_column(Text)
    submitted_at: Mapped[datetime] = mapped_column(DateTime)
    score: Mapped[int | None] = mapped_column()
    feedback: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[int | None] = mapped_column(ForeignKey('users.id'))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)


class TrainingSubmissionEntry(Base):
    """Lien de preuve explicite, jamais inféré à partir d'un libellé comptable."""
    __tablename__ = 'training_submission_entries'
    __table_args__ = (
        ForeignKeyConstraint(['task_id', 'user_id'], ['training_submissions.task_id', 'training_submissions.user_id'], name='fk_training_entry_submission'),
        Index('ix_training_submission_entries_entry_id', 'entry_id'),
    )
    task_id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey('entries.id', ondelete='RESTRICT'), primary_key=True)


class TrainingInvitation(Base):
    """Invitation administrative IAM : le dossier et le rôle ne viennent jamais du formulaire d'activation."""
    __tablename__ = 'training_invitations'
    __table_args__ = (CheckConstraint("(kind = 'individual' AND space_name IS NOT NULL) OR (kind IN ('learner', 'trainer') AND space_id IS NOT NULL AND space_name IS NULL)", name=conv('ck_training_invitation_scope')),)
    request_id: Mapped[int] = mapped_column(ForeignKey('account_requests.id'), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    space_id: Mapped[int | None] = mapped_column(ForeignKey('training_spaces.id'))
    space_name: Mapped[str | None] = mapped_column(String(150))
    options_json: Mapped[str | None] = mapped_column(Text)
    issued_by_delegation_id: Mapped[int | None] = mapped_column(ForeignKey("training_trainer_delegations.id", name="fk_training_invitation_delegation"))


class TrainingAdminGrant(Base):
    """Autorisation temporaire, limitée à la session et à la gestion formation."""
    __tablename__ = "training_admin_grants"
    jti: Mapped[str] = mapped_column(ForeignKey("user_sessions.jti", ondelete="CASCADE"), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class TrainingTrainerDelegation(Base):
    """Habilitation pédagogique explicite, temporaire et révocable, accordée par un administrateur plateforme.

    Elle n'élargit aucun rôle global, ne modifie ni l'IAM ni les droits comptables et ne
    s'applique qu'aux formations dont l'identité habilitée est formateur responsable.
    """
    __tablename__ = 'training_trainer_delegations'
    __table_args__ = (
        CheckConstraint('expires_at > granted_at', name=conv('ck_training_delegation_dates')),
        CheckConstraint('revoked_at IS NULL OR revoked_at >= granted_at', name=conv('ck_training_delegation_revoked')),
        Index('ix_training_trainer_delegations_user', 'user_id'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey('users.id', name='fk_training_delegation_user'))
    granted_by: Mapped[int] = mapped_column(ForeignKey('users.id', name='fk_training_delegation_granted_by'))
    granted_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_by: Mapped[int | None] = mapped_column(ForeignKey('users.id', name='fk_training_delegation_revoked_by'))


# ---------------------------------------------------------------------------
# Architecture LMS LAC-ACADEMY-CORE-01-R1 : objets additifs sans moteur concurrent.
# TrainingSpace (espace/session existant) reste le support des sessions et dossiers.
# Ces tables ne modifient aucun schéma existant.
# ---------------------------------------------------------------------------


class TrainingProgram(Base):
    """Programme pédagogique réutilisable, support de plusieurs sessions indépendantes."""
    __tablename__ = 'training_programs'
    __table_args__ = (
        Index('ix_training_programs_created_by', 'created_by'),
        Index('ix_training_programs_organization', 'organization_id'),
        UniqueConstraint('id', 'organization_id', name='uq_training_program_id_org'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column()
    name: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    objectives: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime)


class TrainingProgramVersion(Base):
    """Version publiée d'un programme, immuable et protégée contre les modifications rétroactives."""
    __tablename__ = 'training_program_versions'
    __table_args__ = (
        ForeignKeyConstraint(['program_id', 'organization_id'], ['training_programs.id', 'training_programs.organization_id'], name=conv('fk_training_program_version_program_org')),
        ForeignKeyConstraint(['published_by'], ['users.id'], name=conv('fk_training_program_version_published_by')),
        CheckConstraint('version_number >= 1', name=conv('ck_training_program_version_number')),
        Index('ix_training_program_versions_program', 'program_id'),
        Index('ix_training_program_versions_current', 'program_id', unique=True, postgresql_where=text('is_current = true'), sqlite_where=text('is_current = 1')),
        UniqueConstraint('id', 'organization_id', name='uq_training_program_version_id_org'),
        UniqueConstraint('program_id', 'version_number', name='uq_training_program_version_number'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column()
    organization_id: Mapped[int] = mapped_column()
    version_number: Mapped[int] = mapped_column()
    content_json: Mapped[str] = mapped_column(Text)  # modules, ressources, activités sérialisés
    published_at: Mapped[datetime | None] = mapped_column(DateTime)
    published_by: Mapped[int | None] = mapped_column()
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class TrainingModule(Base):
    """Module d'un programme publié."""
    __tablename__ = 'training_modules'
    __table_args__ = (
        ForeignKeyConstraint(['program_version_id', 'organization_id'], ['training_program_versions.id', 'training_program_versions.organization_id'], name=conv('fk_training_module_version_org')),
        CheckConstraint('position >= 1', name=conv('ck_training_module_position')),
        Index('ix_training_modules_version', 'program_version_id'),
        UniqueConstraint('id', 'organization_id', name='uq_training_module_id_org'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    program_version_id: Mapped[int] = mapped_column()
    organization_id: Mapped[int] = mapped_column()
    title: Mapped[str] = mapped_column(String(150))
    position: Mapped[int] = mapped_column()


class TrainingResource(Base):
    """Ressource pédagogique (document, lien, activité) rattachée à un module."""
    __tablename__ = 'training_resources'
    __table_args__ = (
        ForeignKeyConstraint(['module_id', 'organization_id'], ['training_modules.id', 'training_modules.organization_id'], name=conv('fk_training_resource_module_org')),
        CheckConstraint("kind IN ('document', 'link', 'activity')", name=conv('ck_training_resource_kind')),
        Index('ix_training_resources_module', 'module_id'),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    module_id: Mapped[int] = mapped_column()
    organization_id: Mapped[int] = mapped_column()
    title: Mapped[str] = mapped_column(String(150))
    kind: Mapped[str] = mapped_column(String(12))
    content: Mapped[str | None] = mapped_column(Text)  # texte ou URL selon le kind
    position: Mapped[int] = mapped_column()


class TrainingSessionProgram(Base):
    """Une version publiée, figée pour chaque session; TrainingMember reste l'inscription."""
    __tablename__ = 'training_session_programs'
    space_id: Mapped[int] = mapped_column(ForeignKey('training_spaces.id'), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey('training_program_versions.id'), index=True)
