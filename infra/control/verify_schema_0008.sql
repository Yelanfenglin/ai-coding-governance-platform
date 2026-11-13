-- A1b 0008 守卫：自动化规则表、tickets.auto_created 列、授权必须落库。
do $$
begin
  assert exists(
    select 1 from information_schema.tables
    where table_schema = 'control' and table_name = 'automation_rules'
  ), 'automation_rules table missing';
  assert exists(
    select 1 from information_schema.columns
    where table_schema = 'control' and table_name = 'tickets'
      and column_name = 'auto_created'
  ), 'tickets.auto_created column missing';
  assert exists(
    select 1 from information_schema.role_table_grants
    where table_name = 'automation_rules'
      and grantee = 'control_api' and privilege_type = 'SELECT'
  ), 'automation_rules grant to control_api missing';
end $$;
