-- K4 修复守卫：旧 (consumer_id, event_id) 唯一约束已移除，failure_id 幂等仍然生效。
do $$
declare
  event uuid := gen_random_uuid();
  first_failure uuid := gen_random_uuid();
  second_failure uuid := gen_random_uuid();
begin
  assert not exists (
    select 1 from pg_constraint
    where conrelid = 'control_lab.consumer_dead_letters'::regclass
      and conname = 'consumer_dead_letters_consumer_id_event_id_key'
  ), 'stale unique(consumer_id, event_id) constraint must be dropped';

  assert exists (
    select 1 from pg_indexes
    where schemaname = 'control_lab' and indexname = 'consumer_dead_letters_failure_uniq'
  ), 'consumer_dead_letters_failure_uniq missing';

  -- 同一 event_id、不同源位置（不同 failure_id）必须可以共存
  insert into control_lab.consumer_dead_letters
      (consumer_id, event_id, failure_id, source_topic, source_partition, source_offset,
       reason, payload)
  values ('verify-0014', event, first_failure, 'lab.ticket-events.v1', 0, 1, 'PayloadConflict', '{}'),
         ('verify-0014', event, second_failure, 'lab.ticket-events.v1', 0, 2, 'PayloadConflict', '{}');

  assert (select count(*) from control_lab.consumer_dead_letters
           where consumer_id = 'verify-0014' and event_id = event) = 2,
    'two dead letters for the same event_id must coexist';

  -- 同一 failure_id 重复写仍然幂等（一行）
  insert into control_lab.consumer_dead_letters
      (consumer_id, event_id, failure_id, source_topic, source_partition, source_offset,
       reason, payload)
  values ('verify-0014', event, first_failure, 'lab.ticket-events.v1', 0, 1, 'PayloadConflict', '{}')
  on conflict (consumer_id, failure_id) where failure_id is not null do update
    set reason = excluded.reason, payload = excluded.payload;

  assert (select count(*) from control_lab.consumer_dead_letters
           where consumer_id = 'verify-0014') = 2,
    'same failure_id must stay one row';

  delete from control_lab.consumer_dead_letters where consumer_id = 'verify-0014';
end $$;
