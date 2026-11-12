# control-api（A0a）

A0a 控制平面骨架：身份、租户、项目、设备、工单、派工、事件、审计。
当前只实现健康检查与数据库/迁移契约；业务端点从 D3 开始按 `A0a-可实施方案.md` 增加。

## 运行前置

- PostgreSQL 里已有 `control` 库（`infra/control/init-control-db.sql`）
- 已执行迁移：`alembic upgrade head`

## 本机运行（Windows）

```powershell
cd apps/control-api
python -m alembic -c alembic.ini upgrade head
python -m app.run
```

`app.run` 在 Windows 上显式使用 `SelectorEventLoop`：psycopg 的异步模式不支持默认的
`ProactorEventLoop`，直接用 `uvicorn app.main:app` 会在首次查库时报
`InterfaceError: Psycopg cannot use the 'ProactorEventLoop'`。

## 配置

| 变量 | 含义 |
|---|---|
| `CONTROL_DATABASE_URL` | 独立 `control` 库，不复用 `rag_kb` |
| `CONTROL_EXPECTED_INCARNATION` | PITR 恢复门禁的外部期望值；不能存 PG 或镜像 |
| `CONTROL_COOKIE_SECURE` | 生产 true |

## 健康检查

- `GET /health/live`：进程存活
- `GET /health/ready`：DB 可用 + `incarnation_id` 与外部期望一致 + `dispatch_enabled`

## 迁移

`alembic/versions/0001_a0a_control.py` 执行 `infra/control/schema-a0a.sql`（DDL 唯一来源）；
可用 `CONTROL_SCHEMA_SQL` 覆盖路径（镜像里需把 SQL 一并 COPY）。

## 已知限制：D3-0 必须先修（不要误以为隔离已生效）

- 当前 `CONTROL_DATABASE_URL` 用 `rag` 连接，而 `rag` 是 PostgreSQL 超级用户且
  `rolbypassrls = true`，**会绕过 control schema 的所有 FORCE RLS 策略**。§3.5 的按表
  GRANT 与 tenant policy 只有在应用以 `control_api`（非超级用户、非 BYPASSRLS）身份
  执行事务时才成立。D3 需建最小权限登录角色、在每个事务 `SET LOCAL ROLE control_api`，
  并用真实应用连接补跑 T1–T3 负测；在此之前不得把 DDL 的结构性验证当作隔离已验证。
- `/health/ready` 目前只把 `dispatch_enabled` 读出来展示，**不参与 ready 判定**；
  §3.4 的 `dispatch_enabled AND DB.incarnation_id = env.expected` 双重门禁必须在
  offer/claim 路径实现，health 端点不覆盖它。
- 默认 `CONTROL_DATABASE_URL` 里的 `change-me` 只是占位；本机需用根 `.env` 的
  `POSTGRES_PASSWORD` 组装，否则 `alembic current` 会报密码认证失败。
