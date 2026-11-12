-- A0a 角色-表权限矩阵断言。
-- 目的：把「按表授权」从人工清单变成 CI 断言，避免再出现 assignment_leases /
-- device_credentials / cluster_meta 这类「迁移漏了一行 GRANT」的第四次事故。
--
-- 期望矩阵是**当前 DDL 的实际契约**，调整授权时必须同步这里，否则 CI 会红。

\echo '=== A0a grants matrix ==='
select
  (select count(*) from pg_tables where schemaname = 'control') as tables,
  has_table_privilege('control_api', 'control.assignment_leases', 'INSERT') as api_lease_insert,
  has_table_privilege('dispatcher', 'control.outbox_events', 'UPDATE')          as dispatcher_outbox_update;

do $$
declare
  t text;
  -- control_api 必须能读写的业务表
  rw text[] := array[
    'tickets', 'conversations', 'projects', 'devices', 'device_team_grants',
    'workspace_bindings', 'assignments', 'assignment_leases', 'dispatch_commands',
    'ticket_events', 'artifacts', 'domain_events', 'outbox_events',
    'organizations', 'teams', 'users', 'user_identities', 'team_memberships',
    'auth_sessions', 'event_stream_cursors', 'pairing_codes', 'device_credentials'
  ];
  -- control_api 只读的表（调度门禁与幂等消费）
  ro text[] := array['cluster_meta', 'processed_events'];
  -- dispatcher 只读的表
  dispatcher_ro text[] := array[
    'assignment_leases', 'domain_events', 'tickets', 'projects', 'devices',
    'device_team_grants', 'workspace_bindings', 'cluster_meta'
  ];
begin
  foreach t in array rw loop
    if not has_table_privilege('control_api', 'control.' || t, 'SELECT')
       or not has_table_privilege('control_api', 'control.' || t, 'INSERT')
       or not has_table_privilege('control_api', 'control.' || t, 'UPDATE') then
      raise exception 'control_api missing SELECT/INSERT/UPDATE on control.%', t;
    end if;
  end loop;

  foreach t in array ro loop
    if not has_table_privilege('control_api', 'control.' || t, 'SELECT') then
      raise exception 'control_api missing SELECT on control.%', t;
    end if;
  end loop;

  foreach t in array dispatcher_ro loop
    if not has_table_privilege('dispatcher', 'control.' || t, 'SELECT') then
      raise exception 'dispatcher missing SELECT on control.%', t;
    end if;
  end loop;

  -- dispatcher 必须能推进派工状态
  if not has_table_privilege('dispatcher', 'control.assignments', 'UPDATE')
     or not has_table_privilege('dispatcher', 'control.dispatch_commands', 'UPDATE')
     or not has_table_privilege('dispatcher', 'control.outbox_events', 'UPDATE') then
    raise exception 'dispatcher missing UPDATE on assignments/dispatch_commands/outbox_events';
  end if;

  -- 审计表：只能追加，不能改删
  if not has_table_privilege('control_api', 'control.audit_events', 'INSERT')
     or not has_table_privilege('audit_writer', 'control.audit_events', 'INSERT') then
    raise exception 'audit_events INSERT grants are missing';
  end if;
  if has_table_privilege('control_api', 'control.audit_events', 'UPDATE')
     or has_table_privilege('control_api', 'control.audit_events', 'DELETE')
     or has_table_privilege('dispatcher', 'control.audit_events', 'UPDATE')
     or has_table_privilege('dispatcher', 'control.audit_events', 'DELETE') then
    raise exception 'audit_events must not be mutable by control_api/dispatcher';
  end if;

  raise notice 'grants matrix passed (% read/write tables)', array_length(rw, 1);
end $$;

\echo '=== A0a grants matrix PASSED ==='
