"""Итог визита с точностью до копейки."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    with op.batch_alter_table("service_records") as batch:
        batch.alter_column(
            "amount", existing_type=sa.Integer(), type_=sa.Numeric(12, 2)
        )


def downgrade() -> None:
    # В прежней схеме итог хранился только в целых рублях.
    with op.batch_alter_table("service_records") as batch:
        batch.alter_column(
            "amount", existing_type=sa.Numeric(12, 2), type_=sa.Integer()
        )
