"""Store timestamped battery readings separately from the event log."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firefly_battery_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("device_id", sa.Integer(), sa.ForeignKey("firefly_devices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("batt_v", sa.Float()),
        sa.Column("batt_soc", sa.Float()),
        sa.Column("batt_wh", sa.Float()),
    )
    op.create_index("ix_battery_device_received", "firefly_battery_samples", ["device_id", "received_at"])


def downgrade() -> None:
    op.drop_table("firefly_battery_samples")
