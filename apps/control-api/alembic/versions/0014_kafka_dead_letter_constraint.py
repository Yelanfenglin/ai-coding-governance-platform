"""K4 修复：移除死信台账上过期的 `(consumer_id, event_id)` 唯一约束。

0012 建表时按「一个事件一条死信」设计了 `unique (consumer_id, event_id)`；
K4 的语义变成「一条源记录一条死信」（`failure_id`），同一个 `event_id` 的冲突副本
出现在不同 offset 时是**合法**的两条记录。旧约束会让第二条死信插入失败，
消费端反复重拉 ⇒ 分区卡死。这里只删旧约束，幂等语义由 `((consumer_id, failure_id))`
唯一索引承担。
"""

from __future__ import annotations

from alembic import op

revision = "0014_kafka_dlq_constraint"
down_revision = "0013_kafka_dead_letters"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
alter table control_lab.consumer_dead_letters
  drop constraint if exists consumer_dead_letters_consumer_id_event_id_key;
"""

_DOWNGRADE_SQL = """
do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conrelid = 'control_lab.consumer_dead_letters'::regclass
      and conname = 'consumer_dead_letters_consumer_id_event_id_key'
  ) then
    -- 回滚时若已有重复 (consumer_id, event_id) 会失败，需人工清理后再降级。
    alter table control_lab.consumer_dead_letters
      add constraint consumer_dead_letters_consumer_id_event_id_key
      unique (consumer_id, event_id);
  end if;
end $$;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
