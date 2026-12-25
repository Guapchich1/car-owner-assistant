"""Личные проверки и история завершённых поездок."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    with op.batch_alter_table(
        "trips", table_kwargs={"sqlite_autoincrement": True}
    ) as batch_op:
        batch_op.add_column(
            sa.Column("custom_checks", sa.JSON(), server_default="{}", nullable=False)
        )
        batch_op.add_column(sa.Column("completed_on", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("start_km", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("end_km", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("expenses", sa.Numeric(precision=12, scale=2), nullable=True)
        )
        batch_op.alter_column("slot", existing_type=sa.INTEGER(), nullable=True)

        batch_op.create_check_constraint(
            "ck_trips_completion",
            "(slot IS NOT NULL AND completed_on IS NULL AND start_km IS NULL AND end_km IS NULL) OR "
            "(slot IS NULL AND completed_on IS NOT NULL AND completed_on >= start_date "
            "AND start_km IS NOT NULL AND end_km IS NOT NULL AND start_km >= 0 AND end_km >= start_km)",
        )


def downgrade() -> None:
    # В 0012 нельзя представить завершённые поездки и личные пункты без потери данных.
    if op.get_bind().scalar(
        sa.text(
            "SELECT 1 FROM trips WHERE slot IS NULL OR custom_checks <> '{}' LIMIT 1"
        )
    ):
        raise RuntimeError(
            "В базе есть история поездок или личные проверки. Откат приведёт к потере данных."
        )
    with op.batch_alter_table(
        "trips", table_kwargs={"sqlite_autoincrement": True}
    ) as batch_op:
        batch_op.drop_constraint("ck_trips_completion", type_="check")
        batch_op.alter_column("slot", existing_type=sa.INTEGER(), nullable=False)
        batch_op.drop_column("expenses")
        batch_op.drop_column("end_km")
        batch_op.drop_column("start_km")
        batch_op.drop_column("completed_on")
        batch_op.drop_column("custom_checks")
