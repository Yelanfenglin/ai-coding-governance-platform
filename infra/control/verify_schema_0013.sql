-- K4 守卫：死信台账的 failure_id / 源位置列与唯一索引必须存在。
do $$
begin
  assert exists(
    select 1 from information_schema.columns
    where table_schema = 'control_lab' and table_name = 'consumer_dead_letters'
      and column_name = 'failure_id'
  ), 'consumer_dead_letters.failure_id missing';
  assert exists(
    select 1 from information_schema.columns
    where table_schema = 'control_lab' and table_name = 'consumer_dead_letters'
      and column_name = 'source_offset'
  ), 'consumer_dead_letters.source_offset missing';
  assert exists(
    select 1 from pg_indexes
    where schemaname = 'control_lab' and indexname = 'consumer_dead_letters_failure_uniq'
  ), 'consumer_dead_letters_failure_uniq missing';
  assert exists(
    select 1 from pg_indexes
    where schemaname = 'control_lab' and indexname = 'consumer_dead_letters_source_idx'
  ), 'consumer_dead_letters_source_idx missing';

  -- 同一消费组的同一 failure_id 只能有一行（重复死信可由重放工具识别后忽略）
  assert exists(
    select 1 from pg_indexes
    where schemaname = 'control_lab' and indexname = 'consumer_dead_letters_failure_uniq'
      and indexdef like '%UNIQUE%'
  ), 'failure_id index must be unique';
end $$;
