-- A0b 0006：滚动发布 drain 标志。
-- 放在 cluster_meta 而不是进程内存：多副本必须看到同一个「停止派工」事实，
-- 否则旧实例 drain 了、新实例仍在派工。0001 已冻结，本文件为纯增量迁移。
alter table control.cluster_meta
  add column if not exists draining boolean not null default false;
