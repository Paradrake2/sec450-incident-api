"""Add account storage and optional reviewer attribution.

Revision ID: 0004_account_foundation
Revises: 0003_team102_identity
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

revision = "0004_account_foundation"
down_revision = "0003_team102_identity"
branch_labels = None
depends_on = None

_ROLE_ROWS = (
    {"name": "CONTRIBUTOR", "description": "Contributes incident information."},
    {"name": "REVIEWER", "description": "Performs human incident review."},
    {"name": "ADMINISTRATOR", "description": "Manages user accounts and role assignments."},
)
_REVIEWER_FK = "fk_incident_reviews_reviewer_user_id"
_REVIEWER_INDEX = "ix_incident_reviews_reviewer_user_id"


def _seed_roles(connection, roles):
    insert = sqlite_insert if connection.dialect.name == "sqlite" else postgres_insert
    connection.execute(insert(roles).values(_ROLE_ROWS).on_conflict_do_nothing(
        index_elements=["name"]
    ))


def upgrade():
    op.create_table(
        "auth_users",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("username", sa.String(64).with_variant(sa.String(64, collation="C"), "postgresql"),
                  nullable=False, unique=True),
        sa.Column("email", sa.String(254).with_variant(sa.String(254, collation="C"), "postgresql"),
                  nullable=False, unique=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("must_change_password", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("username = lower(username) AND length(username) BETWEEN 1 AND 64",
                           name="ck_auth_users_username_normalized"),
        sa.CheckConstraint("email = lower(email) AND length(email) BETWEEN 1 AND 254",
                           name="ck_auth_users_email_normalized"),
    )
    roles = op.create_table(
        "auth_roles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(32), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False),
    )
    op.create_table(
        "auth_user_roles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("auth_users.id"), nullable=False),
        sa.Column("role_id", sa.Integer(), sa.ForeignKey("auth_roles.id"), nullable=False),
        sa.Column("granted_by", sa.Uuid(), sa.ForeignKey("auth_users.id"), nullable=True),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("grant_reason", sa.Text(), nullable=False),
        sa.Column("revoked_by", sa.Uuid(), sa.ForeignKey("auth_users.id"), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revocation_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoked_by IS NULL AND revocation_reason IS NULL) OR "
            "(revoked_at IS NOT NULL AND revoked_at >= granted_at AND revocation_reason IS NOT NULL)",
            name="ck_auth_user_roles_revocation",
        ),
    )
    op.create_index("ix_auth_user_roles_user_id", "auth_user_roles", ["user_id"])
    op.create_index("ix_auth_user_roles_role_id", "auth_user_roles", ["role_id"])
    active = sa.text("revoked_at IS NULL")
    op.create_index("uq_auth_user_roles_active", "auth_user_roles", ["user_id", "role_id"],
                    unique=True, sqlite_where=active, postgresql_where=active)
    op.create_table(
        "auth_user_sessions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("auth_users.id"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(token_hash) = 64", name="ck_auth_user_sessions_hash_length"),
        sa.CheckConstraint("expires_at > created_at", name="ck_auth_user_sessions_expiry"),
        sa.CheckConstraint("revoked_at IS NULL OR revoked_at >= created_at",
                           name="ck_auth_user_sessions_revocation"),
    )
    op.create_index("ix_auth_user_sessions_user_id", "auth_user_sessions", ["user_id"])
    op.create_index("ix_auth_user_sessions_expires_at", "auth_user_sessions", ["expires_at"])

    connection = op.get_bind()
    if connection.dialect.name == "sqlite":
        # SQLite supports adding a nullable inline reference without copying reviews.
        op.execute("ALTER TABLE incident_reviews ADD COLUMN reviewer_user_id CHAR(32) "
                   f"CONSTRAINT {_REVIEWER_FK} REFERENCES auth_users(id)")
    else:
        op.add_column("incident_reviews", sa.Column("reviewer_user_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(_REVIEWER_FK, "incident_reviews", "auth_users",
                              ["reviewer_user_id"], ["id"])
    op.create_index(_REVIEWER_INDEX, "incident_reviews", ["reviewer_user_id"])
    _seed_roles(connection, roles)


def downgrade():
    op.drop_index(_REVIEWER_INDEX, table_name="incident_reviews")
    if op.get_bind().dialect.name == "sqlite":
        # Remove the inline foreign key together with its column.
        op.execute("ALTER TABLE incident_reviews DROP COLUMN reviewer_user_id")
    else:
        op.drop_constraint(_REVIEWER_FK, "incident_reviews", type_="foreignkey")
        op.drop_column("incident_reviews", "reviewer_user_id")
    op.drop_table("auth_user_sessions")
    op.drop_table("auth_user_roles")
    op.drop_table("auth_roles")
    op.drop_table("auth_users")
