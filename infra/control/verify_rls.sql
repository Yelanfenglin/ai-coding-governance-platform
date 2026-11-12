-- A0a §4 负测 T1–T3：用应用真实登录角色 control_api_app + 事务级 SET LOCAL ROLE 跑。
-- 前提：schema-a0a.sql 已执行（含 control_api_app 角色）。
-- 运行：psql -v ON_ERROR_STOP=1 -f infra/control/verify_rls.sql

\set org_id        '11111111-1111-1111-1111-111111111111'
\set team_a        '22222222-2222-2222-2222-222222222222'
\set team_b        '33333333-3333-3333-3333-333333333333'
\set user_a        '44444444-4444-4444-4444-444444444444'
\set user_b        '55555555-5555-5555-5555-555555555555'
\set project_a     '66666666-6666-6666-6666-666666666666'
\set project_b     '77777777-7777-7777-7777-777777777777'
\set conv_a        'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
\set conv_b        'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
\set ticket_a      'cccccccc-cccc-cccc-cccc-cccccccccccc'
\set ticket_b      'dddddddd-dddd-dddd-dddd-dddddddddddd'

-- 种子数据用超级用户插入（应用角色不应有绕过 RLS 的写权限）。幂等，可重复跑。
insert into control.organizations (id, slug, name)
values (:'org_id'::uuid, 'a0a-rls-test', 'A0a RLS Test')
on conflict (id) do nothing;

insert into control.teams (id, org_id, slug, name) values
  (:'team_a'::uuid, :'org_id'::uuid, 'team-a', 'Team A'),
  (:'team_b'::uuid, :'org_id'::uuid, 'team-b', 'Team B')
on conflict (id) do nothing;

insert into control.users (id, email, display_name) values
  (:'user_a'::uuid, 'a@a0a.test', 'A'),
  (:'user_b'::uuid, 'b@a0a.test', 'B')
on conflict (id) do nothing;

insert into control.team_memberships (team_id, user_id, role) values
  (:'team_a'::uuid, :'user_a'::uuid, 'admin'),
  (:'team_b'::uuid, :'user_b'::uuid, 'admin')
on conflict (team_id, user_id) do nothing;

insert into control.projects (id, team_id, owner_id, slug, name) values
  (:'project_a'::uuid, :'team_a'::uuid, :'user_a'::uuid, 'proj-a', 'Project A'),
  (:'project_b'::uuid, :'team_b'::uuid, :'user_b'::uuid, 'proj-b', 'Project B')
on conflict (id) do nothing;

insert into control.conversations (id, team_id, project_id, owner_id, title) values
  (:'conv_a'::uuid, :'team_a'::uuid, :'project_a'::uuid, :'user_a'::uuid, 'A'),
  (:'conv_b'::uuid, :'team_b'::uuid, :'project_b'::uuid, :'user_b'::uuid, 'B')
on conflict (id) do nothing;

insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id,
  prompt_storage, prompt_hash, prompt_expires_at, prompt_purged_at,
  policy_version, idempotency_key, request_hash
) values
  (:'ticket_a'::uuid, :'team_a'::uuid, :'project_a'::uuid, :'conv_a'::uuid, :'user_a'::uuid,
   'purged', 'hash-a', now() + interval '1 day', now(), 'v1', 'idem-a', 'req-a'),
  (:'ticket_b'::uuid, :'team_b'::uuid, :'project_b'::uuid, :'conv_b'::uuid, :'user_b'::uuid,
   'purged', 'hash-b', now() + interval '1 day', now(), 'v1', 'idem-b', 'req-b')
on conflict (id) do nothing;

-- 从这里开始，完全模拟应用：登录角色 control_api_app，每个事务 SET LOCAL ROLE control_api。
set role control_api_app;

-- T1：不带 app.team_id，任何工单都不可见。
begin;
set local role control_api;
do $$
declare n int;
begin
  select count(*) into n from control.tickets;
  if n <> 0 then raise exception 'T1 FAILED: % rows visible without tenant context', n; end if;
  raise notice 'T1 passed: 0 rows without app.team_id';
end $$;
rollback;

-- T2：A 上下文只看得到 A，且按 B 的主键查也是 0 行。
begin;
set local role control_api;
select set_config('app.team_id', :'team_a', true);
select set_config('rls.test.other_ticket', :'ticket_b', true);
do $$
declare n int;
begin
  select count(*) into n from control.tickets;
  if n <> 1 then raise exception 'T2 FAILED: expected 1 visible ticket, got %', n; end if;
  select count(*) into n from control.tickets
   where id = current_setting('rls.test.other_ticket')::uuid;
  if n <> 0 then raise exception 'T2 FAILED: team B ticket leaked into team A context'; end if;
  raise notice 'T2 passed: team A sees exactly its own ticket';
end $$;
rollback;

-- T3：同一连接连续切换 A→B，中间异常不污染上下文；事务回滚后无残留。
begin;
set local role control_api;
select set_config('app.team_id', :'team_a', true);
do $$
declare n int;
begin
  begin
    perform 1 / 0;
  exception when division_by_zero then
    null;
  end;
  select count(*) into n from control.tickets;
  if n <> 1 then raise exception 'T3 FAILED: context lost after handled exception'; end if;
end $$;
select set_config('app.team_id', :'team_b', true);
select set_config('rls.test.other_ticket', :'ticket_a', true);
do $$
declare n int;
begin
  select count(*) into n from control.tickets;
  if n <> 1 then raise exception 'T3 FAILED: B context sees % tickets', n; end if;
  select count(*) into n from control.tickets
   where id = current_setting('rls.test.other_ticket')::uuid;
  if n <> 0 then raise exception 'T3 FAILED: A ticket still visible after switching to B'; end if;
end $$;
rollback;

begin;
set local role control_api;
do $$
declare n int;
begin
  select count(*) into n from control.tickets;
  if n <> 0 then raise exception 'T3 FAILED: tenant context leaked across transactions'; end if;
  raise notice 'T3 passed: no context residue after rollback';
end $$;
rollback;

reset role;
\echo '=== T1-T3 RLS negative tests PASSED (app role control_api_app) ==='
