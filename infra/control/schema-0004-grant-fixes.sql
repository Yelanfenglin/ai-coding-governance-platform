-- A0a 迁移 0004：补 organizations / teams 的写权限。
--
-- 背景：59bbba1（D3-0）才把这两张表加进 0001 的 GRANT，但已执行过 0001 的库
-- 不会重跑；全新库幂等，已部署库靠本迁移补齐。
-- 这是「改了已发布的迁移文件」的反例，由 verify_grants_matrix.sql 抓出。

grant select, insert, update on control.organizations, control.teams to control_api;
