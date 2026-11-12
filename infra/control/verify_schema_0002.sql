-- A0a 0002 验证：25 张表 + pairing_codes 结构 + 0001 漏掉的设备凭据授权
-- 运行：psql -v ON_ERROR_STOP=1 -f infra/control/verify_schema_0002.sql

\echo '=== A0a 0002 summary ==='
select
  (select count(*) from pg_tables where schemaname = 'control')                    as tables,
  (select count(*) from pg_tables
    where schemaname = 'control' and tablename = 'pairing_codes')                  as pairing_codes,
  (select count(*) from pg_indexes
    where schemaname = 'control' and tablename = 'pairing_codes')                  as pairing_indexes,
  has_table_privilege('control_api', 'control.pairing_codes', 'INSERT')            as can_insert_code,
  has_table_privilege('control_api', 'control.device_credentials', 'INSERT')       as can_insert_credential;

do $$
declare n int;
begin
  select count(*) into n from pg_tables where schemaname = 'control';
  if n <> 25 then raise exception 'expected 25 tables after 0002, got %', n; end if;

  if not exists (
    select from pg_tables where schemaname = 'control' and tablename = 'pairing_codes'
  ) then
    raise exception 'pairing_codes table is missing';
  end if;

  if not exists (
    select from pg_constraint c
    join pg_class t on t.oid = c.conrelid
    join pg_namespace s on s.oid = t.relnamespace
    where s.nspname = 'control' and t.relname = 'pairing_codes'
      and c.conname = 'pairing_codes_ttl_positive' and c.contype = 'c'
  ) then
    raise exception 'pairing_codes TTL check is missing';
  end if;

  if not exists (
    select from pg_index i
    join pg_class t on t.oid = i.indrelid
    join pg_namespace s on s.oid = t.relnamespace
    where s.nspname = 'control' and t.relname = 'pairing_codes' and i.indisunique
  ) then
    raise exception 'pairing_codes has no unique index on code_hash';
  end if;

  if not has_table_privilege('control_api', 'control.pairing_codes', 'INSERT')
     or not has_table_privilege('control_api', 'control.device_credentials', 'INSERT') then
    raise exception 'control_api lacks INSERT on pairing_codes / device_credentials';
  end if;

  raise notice 'pairing_codes assertions passed';
end $$;

\echo '=== A0a 0002 verification PASSED ==='
