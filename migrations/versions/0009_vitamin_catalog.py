"""Optional personal vitamin catalog, including retired labels for history."""

import sqlalchemy as sa
from alembic import op

revision = "0009_vitamin_catalog"
down_revision = "0008_weekly_analyses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("vitamin_catalog", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "vitamin_catalog")
