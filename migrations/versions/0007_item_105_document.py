"""Store versioned Form 8-K fields and their rendered review copy."""

from alembic import op
import sqlalchemy as sa


revision = "0007_item_105_document"
down_revision = "0006_incident_workflow"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("disclosure_versions", sa.Column("form_data", sa.Text(), nullable=True))
    op.add_column("disclosure_versions", sa.Column("form_pdf", sa.LargeBinary(), nullable=True))


def downgrade():
    op.drop_column("disclosure_versions", "form_pdf")
    op.drop_column("disclosure_versions", "form_data")
