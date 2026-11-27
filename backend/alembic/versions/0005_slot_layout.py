"""Split controller slot namespaces into main and alt layouts."""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("firefly_slots") as batch:
        batch.add_column(sa.Column("layout", sa.String(4), nullable=False, server_default="main"))
        batch.drop_constraint("uq_firefly_slots_device_slot_index", type_="unique")
        batch.drop_constraint("uq_firefly_slots_device_external_slot_id", type_="unique")
        batch.create_check_constraint("ck_firefly_slots_layout", "layout IN ('main', 'alt')")
        batch.create_unique_constraint(
            "uq_firefly_slots_device_layout_index", ["device_id", "layout", "slot_index"]
        )
        batch.create_unique_constraint(
            "uq_firefly_slots_device_layout_external_id",
            ["device_id", "layout", "external_slot_id"],
        )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM firefly_slots WHERE layout = 'alt'")):
        raise RuntimeError(
            "Remove alt slots before downgrade; the previous schema cannot represent them."
        )
    with op.batch_alter_table("firefly_slots") as batch:
        batch.drop_constraint("ck_firefly_slots_layout", type_="check")
        batch.drop_constraint("uq_firefly_slots_device_layout_external_id", type_="unique")
        batch.drop_constraint("uq_firefly_slots_device_layout_index", type_="unique")
        batch.drop_column("layout")
        batch.create_unique_constraint(
            "uq_firefly_slots_device_slot_index", ["device_id", "slot_index"]
        )
        batch.create_unique_constraint(
            "uq_firefly_slots_device_external_slot_id", ["device_id", "external_slot_id"]
        )
