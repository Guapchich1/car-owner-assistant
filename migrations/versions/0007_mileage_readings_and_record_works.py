"""Показания пробега, работы регламента в записи журнала, «Позже» для вопроса о пробеге

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-19 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Создаёт mileage_readings, добавляет service_records.works и
    cars.mileage_prompt_hidden_on.

    Каждой машине — одно показание car_added: текущий пробег на дату пробега.
    """
    op.create_table(
        "mileage_readings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("car_id", sa.Integer(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("mileage", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.func.current_timestamp(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('car_added', 'confirmed', 'manual', 'journal')",
            name="ck_mileage_readings_source",
        ),
        sa.ForeignKeyConstraint(["car_id"], ["cars.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("mileage_readings", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_mileage_readings_car_id"), ["car_id"], unique=False
        )
    op.execute(
        "INSERT INTO mileage_readings (car_id, date, mileage, source) "
        "SELECT id, mileage_date, mileage, 'car_added' FROM cars"
    )

    # Колонки без ограничений: в SQLite хватает ALTER TABLE ADD COLUMN
    with op.batch_alter_table("service_records", schema=None) as batch_op:
        batch_op.add_column(sa.Column("works", sa.JSON(), nullable=True))
    with op.batch_alter_table("cars", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("mileage_prompt_hidden_on", sa.Date(), nullable=True)
        )


def downgrade() -> None:
    """Удаляет показания пробега и новые колонки; остальные данные остаются."""
    with op.batch_alter_table("cars", schema=None) as batch_op:
        batch_op.drop_column("mileage_prompt_hidden_on")
    with op.batch_alter_table("service_records", schema=None) as batch_op:
        batch_op.drop_column("works")
    with op.batch_alter_table("mileage_readings", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_mileage_readings_car_id"))
    op.drop_table("mileage_readings")
