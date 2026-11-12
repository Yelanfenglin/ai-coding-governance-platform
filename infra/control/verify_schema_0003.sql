-- A0a 0003 验证：control_api 必须能写 assignment_leases（claim 的 execution lease）
-- 运行：psql -v ON_ERROR_STOP=1 -f infra/control/verify_schema_0003.sql

\echo '=== A0a 0003 summary ==='
select
  has_table_privilege('control_api', 'control.assignment_leases', 'SELECT') as can_select,
  has_table_privilege('control_api', 'control.assignment_leases', 'INSERT') as can_insert,
  has_table_privilege('control_api', 'control.assignment_leases', 'UPDATE') as can_update;

do $$
begin
  if not has_table_privilege('control_api', 'control.assignment_leases', 'INSERT')
     or not has_table_privilege('control_api', 'control.assignment_leases', 'UPDATE')
     or not has_table_privilege('control_api', 'control.assignment_leases', 'SELECT') then
    raise exception 'control_api lacks read/write on assignment_leases';
  end if;
  raise notice 'assignment_leases grant assertions passed';
end $$;

\echo '=== A0a 0003 verification PASSED ==='
