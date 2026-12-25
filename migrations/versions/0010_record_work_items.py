"""Строки заказ-наряда с отдельными категориями и ценами."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.add_column("service_records", sa.Column("work_items", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("service_records") as batch:
        batch.drop_column("work_items")
