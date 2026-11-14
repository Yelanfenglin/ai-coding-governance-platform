-- K3 守卫：投影表结构、无 RLS、以及「最小权限」正/负授权。
do $$
begin
  -- 1. 表与主键
  assert exists(
    select 1 from pg_tables where schemaname = 'control_lab' and tablename = 'ticket_event_stats'
  ), 'control_lab.ticket_event_stats missing';
  assert exists(
    select 1 from pg_tables where schemaname = 'control_lab' and tablename = 'ticket_activity'
  ), 'control_lab.ticket_activity missing';
  assert exists(
    select 1 from pg_tables where schemaname = 'control_lab'
      and tablename = 'consumer_dead_letters'
  ), 'control_lab.consumer_dead_letters missing';

  -- 2. 投影表不启用 RLS（普通角色 ENABLE 后仍受策略限制，NO FORCE ≠ 关闭）
  assert not (select relrowsecurity from pg_class
               where oid = 'control_lab.ticket_event_stats'::regclass),
    'ticket_event_stats must not enable RLS';
  assert not (select relrowsecurity from pg_class
               where oid = 'control_lab.ticket_activity'::regclass),
    'ticket_activity must not enable RLS';

  -- 3. 最小权限账号存在
  assert exists(select 1 from pg_roles where rolname = 'control_relay'), 'control_relay missing';
  assert exists(select 1 from pg_roles where rolname = 'kafka_stats'), 'kafka_stats missing';
  assert exists(select 1 from pg_roles where rolname = 'kafka_activity'), 'kafka_activity missing';

  -- 4. 消费者必须有 processed_events 的 SELECT + INSERT（ON CONFLICT + 哈希核对）
  assert has_table_privilege('kafka_stats', 'control.processed_events', 'select'),
    'kafka_stats needs SELECT on processed_events';
  assert has_table_privilege('kafka_stats', 'control.processed_events', 'insert'),
    'kafka_stats needs INSERT on processed_events';
  assert has_table_privilege('kafka_activity', 'control.processed_events', 'select'),
    'kafka_activity needs SELECT on processed_events';
  assert has_table_privilege('kafka_activity', 'control.processed_events', 'insert'),
    'kafka_activity needs INSERT on processed_events';

  -- 5. 组间不得越权写对方的投影
  assert not has_table_privilege('kafka_stats', 'control_lab.ticket_activity', 'insert'),
    'kafka_stats must not write ticket_activity';
  assert not has_table_privilege('kafka_activity', 'control_lab.ticket_event_stats', 'insert'),
    'kafka_activity must not write ticket_event_stats';

  -- 6. API 角色对投影只有只读
  if exists (select 1 from pg_roles where rolname = 'control_api') then
    assert has_table_privilege('control_api', 'control_lab.ticket_event_stats', 'select'),
      'control_api needs SELECT on ticket_event_stats';
    assert not has_table_privilege('control_api', 'control_lab.ticket_event_stats', 'insert'),
      'control_api must not write ticket_event_stats';
    assert not has_table_privilege('control_api', 'control_lab.ticket_activity', 'update'),
      'control_api must not update ticket_activity';
  end if;

  -- 7. 工作账号不能碰用户凭据 / 会话 / 工单正文
  assert not has_table_privilege('kafka_stats', 'control.users', 'select'),
    'kafka_stats must not read control.users';
  assert not has_table_privilege('kafka_activity', 'control.users', 'select'),
    'kafka_activity must not read control.users';
  assert not has_table_privilege('kafka_stats', 'control.auth_sessions', 'select'),
    'kafka_stats must not read control.auth_sessions';
  assert not has_table_privilege('control_relay', 'control.auth_sessions', 'select'),
    'control_relay must not read control.auth_sessions';
  assert not has_table_privilege('control_relay', 'control.tickets', 'update'),
    'control_relay must not update control.tickets';
  assert not has_table_privilege('control_relay', 'control.outbox_events', 'insert'),
    'control_relay must not insert outbox rows';
end $$;
