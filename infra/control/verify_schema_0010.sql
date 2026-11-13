-- A1b 0010 结构守卫。
do $$
begin
  if not exists (
    select 1 from information_schema.columns
    where table_schema = 'control' and table_name = 'users'
      and column_name = 'is_platform_admin' and data_type = 'boolean'
  ) then
    raise exception 'users.is_platform_admin missing';
  end if;
  raise notice 'platform admin column ok';
end $$;
