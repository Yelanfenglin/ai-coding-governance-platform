-- A1b 0009 结构/授权守卫。
do $$
declare
  missing text;
begin
  select string_agg(name, ', ') into missing
  from (values ('git_integrations'), ('git_deliveries')) as t(name)
  where not exists (
    select 1 from pg_tables where schemaname = 'control' and tablename = t.name
  );
  if missing is not null then
    raise exception 'missing tables: %', missing;
  end if;
  if not exists (
    select 1 from information_schema.columns
    where table_schema = 'control' and table_name = 'git_integrations'
      and column_name = 'webhook_secret_ct' and data_type = 'bytea'
  ) then
    raise exception 'git_integrations.webhook_secret_ct must be bytea';
  end if;
  if not exists (
    select 1 from pg_indexes
    where schemaname = 'control' and indexname = 'git_integrations_provider_external_repo_id_key'
  ) and not exists (
    select 1 from pg_constraint
    where conname = 'git_integrations_provider_external_repo_id_key'
  ) then
    raise exception 'missing unique constraint on (provider, external_repo_id)';
  end if;
  if not has_table_privilege('control_api', 'control.git_integrations', 'SELECT')
     or not has_table_privilege('control_api', 'control.git_integrations', 'INSERT')
     or not has_table_privilege('control_api', 'control.git_deliveries', 'INSERT') then
    raise exception 'control_api lacks required privileges on git tables';
  end if;
  raise notice 'git integrations schema ok';
end $$;
