"""K4：死信台账补 failure_id 与源位置。

K3 的死信台账只能按 `(consumer_id, event_id)` 幂等，非法消息没有 event_id 时会重复插入。
K4 的 DLQ 与源 offset 不是原子操作（计划 §7.2 接受可识别的重复死信），因此台账改成按
`failure_id`（来自 消费组 + 源 topic/partition/offset）幂等，便于重放工具去重。
"""

from __future__ import annotations

from alembic import op

revision = "0013_kafka_dead_letters"
down_revision = "0012_kafka_projections"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
alter table control_lab.consumer_dead_letters
  add column if not exists failure_id uuid,
  add column if not exists source_topic text,
  add column if not exists source_partition integer,
  add column if not exists source_offset bigint;

create unique index if not exists consumer_dead_letters_failure_uniq
  on control_lab.consumer_dead_letters (consumer_id, failure_id)
  where failure_id is not null;

create index if not exists consumer_dead_letters_source_idx
  on control_lab.consumer_dead_letters (consumer_id, source_topic, source_partition, source_offset)
  where source_topic is not null;
"""

_DOWNGRADE_SQL = """
drop index if exists control_lab.consumer_dead_letters_source_idx;
drop index if exists control_lab.consumer_dead_letters_failure_uniq;
alter table control_lab.consumer_dead_letters
  drop column if exists source_offset,
  drop column if exists source_partition,
  drop column if exists source_topic,
  drop column if exists failure_id;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
