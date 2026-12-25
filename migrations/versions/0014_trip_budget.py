"""Плановый бюджет поездки."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.add_column(
        "trips", sa.Column("budget", sa.JSON(), server_default="{}", nullable=False)
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM trips WHERE budget <> '{}' LIMIT 1")
    ):
        raise RuntimeError("Откат приведёт к потере сохранённых бюджетов поездок.")
    with op.batch_alter_table(
        "trips", table_kwargs={"sqlite_autoincrement": True}
    ) as batch_op:
        batch_op.drop_column("budget")
