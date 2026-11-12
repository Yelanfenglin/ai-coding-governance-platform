-- 在已初始化的 Postgres 实例中创建 control 库（幂等）。
-- 用法（本机现有容器）：
--   docker exec -i embedded-ai-coding-postgres-1 psql -U rag -d postgres -v ON_ERROR_STOP=1 -f - < infra/control/init-control-db.sql
-- 注意：CREATE DATABASE 不能在事务块中执行；本文件用 psql \gexec 实现幂等。
-- control_api_app 等角色由 infra/control/schema-a0a.sql 在 alembic upgrade 时创建，
-- 因为角色是实例级对象、且依赖 control schema 的授权，放在 DDL 里才能保证顺序。
select 'create database control owner rag'
where not exists (select from pg_database where datname = 'control')\gexec
