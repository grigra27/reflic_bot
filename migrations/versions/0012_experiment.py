"""Keep one opt-in weekly comparison per user, without diary text."""

import sqlalchemy as sa
from alembic import op

revision = "0012_experiment"
down_revision = "0011_notifications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("active_experiment", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "active_experiment")
