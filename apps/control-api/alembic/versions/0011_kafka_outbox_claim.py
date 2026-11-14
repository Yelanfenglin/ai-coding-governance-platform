"""K1：Kafka Outbox 认领索引。

K1 只做同事务入队；索引是给 K2 的 Relay 认领查询用的。先加部分索引，
避免 Relay 上线时对 outbox_events 全表扫描。
"""

from __future__ import annotations

from alembic import op

revision = "0011_kafka_outbox"
down_revision = "0010_platform_admin"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
create index if not exists outbox_claim_pending_idx
  on control.outbox_events (destination, next_attempt_at)
  where state = 'pending';
create index if not exists outbox_claim_processing_idx
  on control.outbox_events (destination, locked_until)
  where state = 'processing';
"""

_DOWNGRADE_SQL = """
drop index if exists control.outbox_claim_pending_idx;
drop index if exists control.outbox_claim_processing_idx;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
