-- K1 守卫：Outbox 认领索引必须存在。
do $$
begin
  assert exists(
    select 1 from pg_indexes
    where schemaname = 'control' and indexname = 'outbox_claim_pending_idx'
  ), 'outbox_claim_pending_idx missing';
  assert exists(
    select 1 from pg_indexes
    where schemaname = 'control' and indexname = 'outbox_claim_processing_idx'
  ), 'outbox_claim_processing_idx missing';
end $$;
