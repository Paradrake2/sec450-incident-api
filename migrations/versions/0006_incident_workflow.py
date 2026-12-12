"""Add protected incident analysis, determinations and disclosure provenance."""

import sqlalchemy as sa
from alembic import op

revision = "0006_incident_workflow"
down_revision = "0005_merge_accounts_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "incident_analysis_runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("incident_id", sa.String(36), sa.ForeignKey("incidents.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("engine", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("result", sa.Text()),
        sa.Column("error_code", sa.String(48)),
        sa.Column("error_message", sa.String(400)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_incident_analysis_runs_incident_id", "incident_analysis_runs", ["incident_id"])
    op.create_table(
        "incident_filing_deadlines",
        sa.Column("incident_id", sa.String(36), sa.ForeignKey("incidents.id"), primary_key=True),
        sa.Column("review_id", sa.String(36), sa.ForeignKey("incident_reviews.id"), nullable=False),
        sa.Column("determined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("basis", sa.String(32), nullable=False),
    )
    op.create_table(
        "disclosure_versions",
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("disclosure_drafts.id"), primary_key=True),
        sa.Column("review_id", sa.String(36), sa.ForeignKey("incident_reviews.id"), nullable=False),
        sa.Column("parent_id", sa.String(36), sa.ForeignKey("disclosure_versions.draft_id")),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("engine", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200)),
        sa.Column("source_material", sa.Text()),
        sa.Column("reason", sa.Text()),
        sa.Column("reviewed_by", sa.Text()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("review_note", sa.Text()),
    )
    op.create_table(
        "disclosure_generation_attempts",
        sa.Column("review_id", sa.String(36), sa.ForeignKey("incident_reviews.id"), primary_key=True),
        sa.Column("attempt_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(48)),
        sa.Column("error_message", sa.String(400)),
        sa.CheckConstraint("status IN ('RUNNING','FAILED','COMPLETED','SUPERSEDED')",
                           name="ck_disclosure_generation_status"),
    )


def downgrade():
    op.drop_table("disclosure_generation_attempts")
    op.drop_table("disclosure_versions")
    op.drop_table("incident_filing_deadlines")
    op.drop_index("ix_incident_analysis_runs_incident_id", table_name="incident_analysis_runs")
    op.drop_table("incident_analysis_runs")
