-- CI：0006 必须真的给 cluster_meta 加上 draining，且默认 false。
do $$
begin
  if not exists (
    select 1 from information_schema.columns
    where table_schema = 'control' and table_name = 'cluster_meta'
      and column_name = 'draining'
  ) then
    raise exception '0006 missing: control.cluster_meta.draining';
  end if;
  if (select draining from control.cluster_meta where id) is distinct from false then
    raise exception '0006: draining must default to false';
  end if;
end $$;
