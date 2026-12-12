"""Add append-only incident evidence revisions and audit events.

Revision ID: 0004_evidence_audit
Revises: 0003_team102_identity

Application startup also creates these tables (create_all), so a table that
already exists is accepted only when its columns match this frozen definition.
"""

import sqlalchemy as sa
from alembic import op
from alembic.util.exc import CommandError

revision = "0004_evidence_audit"
down_revision = "0003_team102_identity"
branch_labels = None
depends_on = None


def _evidence_columns():
    return [
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("incident_id", sa.String(36), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("source_snapshot_id", sa.String(36), nullable=True),
        sa.Column("supersedes_id", sa.String(36), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("submitted_by", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
    ]


def _audit_columns():
    return [
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("incident_id", sa.String(36), nullable=True),
        sa.Column("entity_id", sa.String(36), nullable=True),
        sa.Column("actor", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=False),
    ]


def _exists(name, columns):
    inspector = sa.inspect(op.get_bind())
    if name not in inspector.get_table_names():
        return False
    actual = {column["name"]: column["nullable"] for column in inspector.get_columns(name)}
    if actual != {column.name: column.nullable for column in columns}:
        raise CommandError(f"Cannot adopt {name}: existing columns differ from revision 0004")
    return True


def upgrade():
    evidence = _evidence_columns()
    if not _exists("incident_evidence", evidence):
        op.create_table(
            "incident_evidence", *evidence,
            sa.ForeignKeyConstraint(["incident_id"], ["incidents.id"]),
            sa.ForeignKeyConstraint(["supersedes_id"], ["incident_evidence.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("incident_id", "revision", name="uq_incident_evidence_revision"),
            sa.UniqueConstraint("supersedes_id", name="uq_incident_evidence_supersedes"),
        )
    audit = _audit_columns()
    if not _exists("audit_events", audit):
        op.create_table("audit_events", *audit, sa.PrimaryKeyConstraint("id"))
        op.create_index("ix_audit_events_incident_id", "audit_events", ["incident_id"])


def downgrade():
    op.drop_index("ix_audit_events_incident_id", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_table("incident_evidence")
