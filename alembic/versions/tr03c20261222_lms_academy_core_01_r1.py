"""Objets LMS LAC-ACADEMY-CORE-01-R1 : programmes, versions, modules, ressources, inscriptions.

Migration strictement additive (LAC-ACADEMY-CORE-01-R1) : aucune table existante n'est
modifiée. Les nouvelles tables supportent le catalogue pédagogique réutilisable, les
versions publiées protégées, les modules/ressources et les inscriptions de participants
à une session (TrainingSpace existant). Aucune donnée historique n'est transformée.
"""
from alembic import op
import sqlalchemy as sa

revision = "tr03c20261222"
down_revision = "tr03b20261221"
branch_labels = None
depends_on = None


def _table_columns(bind, table):
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _table_exists(bind, table):
    return sa.inspect(bind).has_table(table)


def upgrade():
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in ("sqlite", "postgresql"):
        raise RuntimeError("Dialecte de migration non qualifié : " + dialect)

    if any(_table_exists(bind, t) for t in ("training_programs", "training_program_versions", "training_modules", "training_resources", "training_session_programs", "training_enrollments")):
        raise RuntimeError("Schéma LMS déjà présent : HOLD, aucune reprise implicite.")

    # 1. training_programs — table puis contrainte UNIQUE sur (id, organization_id)
    #    AVANT toute cle etrangere qui y ferait reference.
    if not _table_exists(bind, "training_programs"):
        op.create_table(
            "training_programs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=150), nullable=False),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("objectives", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_by", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("archived_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_training_program_created_by"),
            sa.UniqueConstraint("id", "organization_id", name="uq_training_program_id_org"),
        )
        op.create_index("ix_training_programs_created_by", "training_programs", ["created_by"])
        op.create_index("ix_training_programs_organization", "training_programs", ["organization_id"])

    # 2. training_program_versions — table puis UNIQUE sur (id, organization_id)
    #    avant la cle etrangere composite de training_modules, puis index partiel
    #    sur la version courante (une seule is_current=True par programme,
    #    plusieurs versions historiques autorisees sous SQLite et PostgreSQL).
    if not _table_exists(bind, "training_program_versions"):
        op.create_table(
            "training_program_versions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("program_id", sa.Integer(), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("content_json", sa.Text(), nullable=False, server_default=""),
            sa.Column("published_at", sa.DateTime(), nullable=True),
            sa.Column("published_by", sa.Integer(), nullable=True),
            sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.ForeignKeyConstraint(["program_id", "organization_id"], ["training_programs.id", "training_programs.organization_id"], name="fk_training_program_version_program_org"),
            sa.ForeignKeyConstraint(["published_by"], ["users.id"], name="fk_training_program_version_published_by"),
            sa.CheckConstraint("version_number >= 1", name="ck_training_program_version_number"),
            sa.UniqueConstraint("id", "organization_id", name="uq_training_program_version_id_org"),
            sa.UniqueConstraint("program_id", "version_number", name="uq_training_program_version_number"),
        )
        op.create_index("ix_training_program_versions_program", "training_program_versions", ["program_id"])
        if dialect == "postgresql":
            op.create_index(
                "ix_training_program_versions_current",
                "training_program_versions",
                ["program_id"],
                unique=True,
                postgresql_where=sa.text("is_current = true"),
            )
        else:
            op.create_index(
                "ix_training_program_versions_current",
                "training_program_versions",
                ["program_id"],
                unique=True,
                sqlite_where=sa.text("is_current = 1"),
            )

    # 3. training_modules — table puis UNIQUE sur (id, organization_id)
    #    AVANT la cle etrangere composite de training_resources qui y fait reference.
    if not _table_exists(bind, "training_modules"):
        op.create_table(
            "training_modules",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("program_version_id", sa.Integer(), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=150), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["program_version_id", "organization_id"], ["training_program_versions.id", "training_program_versions.organization_id"], name="fk_training_module_version_org"),
            sa.CheckConstraint("position >= 1", name="ck_training_module_position"),
            sa.UniqueConstraint("id", "organization_id", name="uq_training_module_id_org"),
        )
        op.create_index("ix_training_modules_version", "training_modules", ["program_version_id"])

    # 4. training_resources — table puis cle etrangere composite sur training_modules(id, organization_id).
    if not _table_exists(bind, "training_resources"):
        op.create_table(
            "training_resources",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("module_id", sa.Integer(), nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=150), nullable=False),
            sa.Column("kind", sa.String(length=12), nullable=False),
            sa.Column("content", sa.Text(), nullable=True),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["module_id", "organization_id"], ["training_modules.id", "training_modules.organization_id"], name="fk_training_resource_module_org"),
            sa.CheckConstraint("kind IN ('document', 'link', 'activity')", name="ck_training_resource_kind"),
        )
        op.create_index("ix_training_resources_module", "training_resources", ["module_id"])

    # Unique lien session/version; aucune modification des tables historiques.
    if not _table_exists(bind, "training_session_programs"):
        op.create_table(
            "training_session_programs",
            sa.Column("space_id", sa.Integer(), sa.ForeignKey("training_spaces.id"), primary_key=True),
            sa.Column("version_id", sa.Integer(), sa.ForeignKey("training_program_versions.id"), nullable=False),
        )
        op.create_index("ix_training_session_programs_version_id", "training_session_programs", ["version_id"])


def downgrade():
    raise RuntimeError("Downgrade destructif interdit : conserver la traçabilité pédagogique.")
