"""Импорт документов и записи с неизвестной стоимостью."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    with op.batch_alter_table("service_records") as batch:
        batch.alter_column("amount", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("document_hash", sa.String(64)))
        batch.create_unique_constraint(
            "uq_record_car_document", ["car_id", "document_hash"]
        )
        batch.drop_constraint("ck_service_records_source", type_="check")
        batch.create_check_constraint(
            "ck_service_records_source",
            "source IN ('manual', 'apipoint', 'pdf_report', 'work_order')",
        )


def downgrade() -> None:
    # Старая схема не хранит неизвестную стоимость и новые источники.
    op.execute("UPDATE service_records SET amount = 0 WHERE amount IS NULL")
    op.execute(
        "UPDATE service_records SET source = 'manual' "
        "WHERE source IN ('pdf_report', 'work_order')"
    )
    with op.batch_alter_table("service_records") as batch:
        batch.alter_column("amount", existing_type=sa.Integer(), nullable=False)
        batch.drop_constraint("uq_record_car_document", type_="unique")
        batch.drop_column("document_hash")
        batch.drop_constraint("ck_service_records_source", type_="check")
        batch.create_check_constraint(
            "ck_service_records_source", "source IN ('manual', 'apipoint')"
        )
