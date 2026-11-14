-- K4：死信台账补 failure_id 与源位置（与 0013_kafka_dead_letters 迁移等价）。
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
