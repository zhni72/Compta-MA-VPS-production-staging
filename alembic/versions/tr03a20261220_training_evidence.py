"""Training UX: additive, no inferred historical associations."""
from alembic import op
import sqlalchemy as sa

revision = "tr03a20261220"
down_revision = "lr02a20261217"
branch_labels = None
depends_on = None


def upgrade():
    condition = "(work_type = 'text' AND fiscal_year IS NULL) OR (work_type = 'entry' AND fiscal_year IS NOT NULL)"
    dialect = op.get_context().dialect.name
    if dialect == "sqlite":
        # SQLite cannot add a table constraint independently; attach the CHECK
        # to the second new column without rebuilding the referenced table.
        # Existing rows receive work_type='text', fiscal_year=NULL.
        op.execute("ALTER TABLE training_tasks ADD COLUMN work_type VARCHAR(12) NOT NULL DEFAULT 'text'")
        op.execute("ALTER TABLE training_tasks ADD COLUMN fiscal_year INTEGER CONSTRAINT ck_training_task_work_type CHECK (" + condition + ")")
    elif dialect == "postgresql":
        op.add_column("training_tasks", sa.Column("work_type", sa.String(12), nullable=False, server_default="text"))
        op.add_column("training_tasks", sa.Column("fiscal_year", sa.Integer(), nullable=True))
        op.create_check_constraint(op.f("ck_training_task_work_type"), "training_tasks", condition)
    else:
        raise RuntimeError("Dialecte de migration non qualifié : " + dialect)
    op.create_table(
        "training_submission_entries",
        sa.Column("task_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("entries.id", ondelete="RESTRICT"), primary_key=True),
        sa.ForeignKeyConstraint(["task_id", "user_id"], ["training_submissions.task_id", "training_submissions.user_id"], name="fk_training_entry_submission"),
    )
    op.create_index("ix_training_submission_entries_entry_id", "training_submission_entries", ["entry_id"])


def downgrade():
    raise RuntimeError("Downgrade destructif interdit : conserver les preuves pédagogiques.")
