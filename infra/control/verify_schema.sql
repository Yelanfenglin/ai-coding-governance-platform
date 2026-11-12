-- A0a DDL 验证：24 张表 / RLS / 复合 FK / partial unique / 按表授权 / T1 负测
-- 注：方案正文标题写「23 张表」，但 §2 DDL 实际定义 24 张（含 cluster_meta 与
-- processed_events）。以 DDL 为准，2026-11-12 在 PostgreSQL 17.10 实测。
-- 运行：psql -v ON_ERROR_STOP=1 -f infra/control/verify_schema.sql

\echo '=== A0a control schema summary ==='
select
  (select count(*) from pg_tables where schemaname = 'control')                       as tables,
  (select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'control' and c.relkind = 'r' and c.relrowsecurity
      and c.relforcerowsecurity)                                                      as rls_forced_tables,
  (select count(*) from pg_policies where schemaname = 'control')                    as policies,
  (select count(*) from pg_constraint c join pg_class t on t.oid = c.conrelid
     join pg_namespace n on n.oid = t.relnamespace
    where n.nspname = 'control' and c.contype = 'f'
      and array_length(c.conkey, 1) >= 2)                                             as composite_fks,
  (select count(*) from pg_constraint c join pg_class t on t.oid = c.conrelid
     join pg_namespace n on n.oid = t.relnamespace
    where n.nspname = 'control' and c.condeferrable)                                 as deferrable_fks,
  (select count(*) from pg_index i join pg_class c on c.oid = i.indrelid
     join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'control' and i.indisunique and i.indpred is not null)         as partial_unique_indexes,
  (select count(*) from pg_roles
    where rolname in ('control_api', 'dispatcher', 'audit_writer', 'control_api_app')) as service_roles;

do $$
declare n int;
begin
  select count(*) into n from pg_tables where schemaname = 'control';
  if n <> 24 then raise exception 'expected 24 control tables, got %', n; end if;

  select count(*) into n from pg_class c join pg_namespace s on s.oid = c.relnamespace
   where s.nspname = 'control' and c.relkind = 'r'
     and c.relrowsecurity and c.relforcerowsecurity;
  if n <> 5 then raise exception 'expected 5 FORCE RLS tables, got %', n; end if;

  select count(*) into n from pg_policies where schemaname = 'control';
  if n <> 8 then raise exception 'expected 8 RLS policies, got %', n; end if;

  select count(*) into n from pg_constraint c join pg_class t on t.oid = c.conrelid
    join pg_namespace s on s.oid = t.relnamespace
   where s.nspname = 'control' and c.contype = 'f' and array_length(c.conkey, 1) >= 2;
  if n < 15 then raise exception 'expected >= 15 composite foreign keys, got %', n; end if;

  select count(*) into n from pg_constraint c join pg_class t on t.oid = c.conrelid
    join pg_namespace s on s.oid = t.relnamespace
   where s.nspname = 'control' and c.condeferrable;
  if n <> 2 then raise exception 'expected 2 deferrable FKs (artifact<->ticket), got %', n; end if;

  select count(*) into n from pg_index i join pg_class c on c.oid = i.indrelid
    join pg_namespace s on s.oid = c.relnamespace
   where s.nspname = 'control' and i.indisunique and i.indpred is not null;
  if n <> 5 then raise exception 'expected 5 partial UNIQUE indexes, got %', n; end if;

  select count(*) into n from pg_roles
   where rolname in ('control_api', 'dispatcher', 'audit_writer', 'control_api_app');
  if n <> 4 then raise exception 'expected 4 service roles, got %', n; end if;

  -- D3-0：应用 login 角色不得是超级用户 / BYPASSRLS，且必须是 control_api 成员。
  if exists (select from pg_roles
              where rolname = 'control_api_app' and (rolsuper or rolbypassrls)) then
    raise exception 'control_api_app must not be superuser or BYPASSRLS';
  end if;
  if not pg_has_role('control_api_app', 'control_api', 'MEMBER') then
    raise exception 'control_api_app must inherit the control_api role';
  end if;

  -- 恢复门禁默认必须是关闭派工 + 已生成 incarnation。
  select count(*) into n from control.cluster_meta
   where dispatch_enabled = false and incarnation_id is not null;
  if n <> 1 then raise exception 'cluster_meta gate not initialised correctly (n=%)', n; end if;

  -- 按表授权：审计表对 API/dispatcher 只读不可改；audit_writer 可写平台级。
  if has_table_privilege('control_api', 'control.audit_events', 'UPDATE')
     or has_table_privilege('control_api', 'control.audit_events', 'DELETE')
     or has_table_privilege('dispatcher', 'control.audit_events', 'UPDATE') then
    raise exception 'audit_events must not be mutable by control_api/dispatcher';
  end if;
  if not has_table_privilege('control_api', 'control.audit_events', 'INSERT')
     or not has_table_privilege('audit_writer', 'control.audit_events', 'INSERT') then
    raise exception 'tenant/platform INSERT grants on audit_events are missing';
  end if;
  -- §3.4：应用必须能读恢复门禁；dispatcher 也必须能读，否则 offer/claim 无法校验。
  if not has_table_privilege('control_api', 'control.cluster_meta', 'SELECT')
     or not has_table_privilege('dispatcher', 'control.cluster_meta', 'SELECT') then
    raise exception 'cluster_meta SELECT grants are missing (recovery gate unreadable)';
  end if;

  raise notice 'structural assertions passed';
end $$;

-- T1（负测 §4）：不带 app.team_id 上下文时，control_api 读不到任何工单。
set role control_api;
do $$
declare n int;
begin
  select count(*) into n from control.tickets;
  if n <> 0 then
    raise exception 'T1 FAILED: % ticket rows visible without tenant context', n;
  end if;
  raise notice 'T1 passed: 0 rows without app.team_id';
end $$;
reset role;

\echo '=== A0a schema verification PASSED ==='
