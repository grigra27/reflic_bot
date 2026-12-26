"""Optional personal habits and sleep. Existing diaries start without assumptions."""

import sqlalchemy as sa
from alembic import op

revision = "0010_habits"
down_revision = "0009_vitamin_catalog"
branch_labels = None
depends_on = None


def _user_column() -> sa.Column:
    return sa.Column(
        "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "habits",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_column(),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "name", name="uq_habit_user_name"),
    )
    op.create_table(
        "habit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_column(),
        sa.Column(
            "habit_id", sa.Integer(), sa.ForeignKey("habits.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("habit_date", sa.Date(), nullable=False),
        sa.Column("done", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "user_id", "habit_date", "habit_id", name="uq_habit_log_user_day_habit"
        ),
    )
    op.create_table(
        "sleep_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        _user_column(),
        sa.Column("sleep_date", sa.Date(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("quality", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "sleep_date", name="uq_sleep_log_user_date"),
        sa.CheckConstraint("minutes BETWEEN 1 AND 1440", name="ck_sleep_minutes"),
        sa.CheckConstraint("quality BETWEEN 1 AND 5", name="ck_sleep_quality"),
    )


def downgrade() -> None:
    op.drop_table("sleep_logs")
    op.drop_table("habit_logs")
    op.drop_table("habits")
