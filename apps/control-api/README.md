# control-api（A0a）

A0a 控制平面骨架：身份、租户、项目、设备、工单、派工、事件、审计。
当前只实现健康检查与数据库/迁移契约；业务端点从 D3 开始按 `A0a-可实施方案.md` 增加。

## 运行前置

- PostgreSQL 里已有 `control` 库：全新数据卷由 compose 自动执行
  `infra/control/init-control-db.sql`；已有实例需手动执行该脚本。
- 已执行迁移 `alembic upgrade head`（会一并创建 `control_api_app` 角色）。
- `CONTROL_DATABASE_URL` / `CONTROL_APP_DATABASE_URL` 两条连接串分别配置。

## 运行

```powershell
# 随整套 compose 启动（推荐；自动迁移 + 健康检查 + 就绪门禁）
docker compose up -d --build control-api

# 或本机单独跑（Windows）
cd apps/control-api
python -m alembic -c alembic.ini upgrade head
python -m app.run
```

`app.run` 在 Windows 上显式使用 `SelectorEventLoop`：psycopg 的异步模式不支持默认的
`ProactorEventLoop`，直接用 `uvicorn app.main:app` 会在首次查库时报
`InterfaceError: Psycopg cannot use the 'ProactorEventLoop'`。

## 健康检查

- `GET /health/live`：进程存活，不碰数据库
- `GET /health/ready`：DB 可用 + 登录角色非 BYPASSRLS + `cluster_meta` 可读；
  展示 `incarnation_id` / `dispatch_enabled`，并在配置了
  `CONTROL_EXPECTED_INCARNATION` 时比对。双重门禁本身要在 offer/claim 路径实现。

## 迁移

`alembic/versions/0001_a0a_control.py` 执行 `infra/control/schema-a0a.sql`（DDL 唯一来源）；
可用 `CONTROL_SCHEMA_SQL` 覆盖路径。容器里由 compose 把 `infra/control` 只读挂载到
`/srv/infra/control`，镜像内不复制第二份 DDL。

## D3-0：应用连接的最小权限角色（已落地并实测）

早期版本用 `rag`（超级用户 + `BYPASSRLS`）连库，会**绕过 control schema 的全部 FORCE RLS**。
现在拆成两条连接：

| 变量 | 用途 | 角色 |
|---|---|---|
| `CONTROL_DATABASE_URL` | Alembic 迁移（需要建 schema/role 的 DDL 权限） | `rag` |
| `CONTROL_APP_DATABASE_URL` | 应用运行时（`app/db.py` 的 engine） | `control_api_app` |

- `control_api_app` 由 `infra/control/schema-a0a.sql` 幂等创建：非超级用户、非
  BYPASSRLS、且为 `control_api` 成员。密码 `control-local-dev` **仅为本地占位**，
  生产必须 `ALTER ROLE` 覆盖并同步环境变量。
- 每个请求事务在 `get_session` 里执行 `SET LOCAL ROLE control_api`；`SET LOCAL`
  随事务结束复位，连接池复用不会串角色。
- `/health/ready` 检查 `session_user` 是否超级用户/BYPASSRLS，若是则返回
  `ready=false, reason=rls_bypass_risk`，配置回退不会被静默忽略。
- `infra/control/verify_rls.sql` 用真实应用角色跑 T1–T3（无上下文 0 行、跨团队
  0 行、同连接切换 + 异常回滚无残留）；CI 每次在 `postgres:17` 上复验。
  本机也已在本机 PostgreSQL 18.4 上跑通。

## 配置

| 变量 | 含义 |
|---|---|
| `CONTROL_DATABASE_URL` | 迁移连接串，独立 `control` 库 |
| `CONTROL_APP_DATABASE_URL` | 应用连接串，必须用 `control_api_app` |
| `CONTROL_EXPECTED_INCARNATION` | PITR 恢复门禁的外部期望值；不能存 PG 或镜像 |
| `CONTROL_COOKIE_SECURE` | 生产 true |

## 仍需 D3 后续补的

- `/health/ready` 只展示 `dispatch_enabled`，**不参与 ready 判定**；§3.4 的
  `dispatch_enabled AND DB.incarnation_id = env.expected` 双重门禁要在 offer/claim 路径实现。
- `control_api_app` 的占位密码不能用于生产；登录/CSRF/RBAC 尚未实现。
