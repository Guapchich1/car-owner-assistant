"""Подготовка к двум поездкам на автомобиль."""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.create_table(
        "trips",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("car_id", sa.Integer(), nullable=False),
        sa.Column("slot", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("return_date", sa.Date(), nullable=True),
        sa.Column("distance_km", sa.Integer(), nullable=False),
        sa.Column("mileage", sa.Integer(), nullable=False),
        sa.Column("checks", sa.JSON(), nullable=False),
        sa.CheckConstraint("distance_km > 0", name="ck_trips_distance"),
        sa.CheckConstraint("mileage >= 0", name="ck_trips_mileage"),
        sa.CheckConstraint("return_date >= start_date", name="ck_trips_dates"),
        sa.CheckConstraint("slot IN (1, 2)", name="ck_trips_slot"),
        sa.ForeignKeyConstraint(["car_id"], ["cars.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("car_id", "slot", name="uq_trips_car_slot"),
        sqlite_autoincrement=True,
    )


def downgrade() -> None:
    op.drop_table("trips")
