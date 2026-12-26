"""Keep existing schedules until a user customizes notification preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0011_notifications"
down_revision = "0010_habits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("notification_preferences", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "notification_preferences")
