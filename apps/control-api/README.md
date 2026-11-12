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

## 团队作用域端点（D3）

- `GET /api/v1/teams/{team_id}/overview` 由 `Depends(require_team_role("member"))` 保护：
  匿名 **401**、非成员/跨团队 **404**、角色不足 **403**、member/admin **200**。
- 通过 RBAC 后调用 `set_tenant_context` 绑定 `app.team_id`，响应里返回
  `tenant_context` 与 `visible_tickets`（受 RLS 限制），可直接确认租户上下文接上了，
  而不只是看状态码。
- 可复现负测：`python scripts/verify_rbac.py`（真实容器 + 真实 PG，临时 fixture
  无论成败都在 finally 里清理）。`tests/test_team_overview.py` 覆盖 401 与角色判定单测。

## 恢复门禁（§3.4，已落地为可复用基础设施）

- `app/dispatch_gate.py`：`evaluate_dispatch_gate(session)` 返回 `allowed / reason`，
  `assert_dispatch_allowed(session)` 在拒绝时抛 `DispatchGateError`（调用方必须 fail-closed，
  不能吞异常）。检查顺序：cluster_meta 存在 → `dispatch_enabled` → 外部
  `CONTROL_EXPECTED_INCARNATION` 存在 → DB `incarnation_id` 等于外部值。
- 外部期望值**不能存 PG 或镜像**，否则 PITR 会把它一起回滚；未配置时一律拒绝派工。
- `/health/ready` 在 `checks.dispatch_gate` 暴露 `{allowed, reason}`，但**不改变 ready 语义**：
  D6 接 offer/claim 之前不派工，容器仍应 healthy。看到
  `allowed=false, reason=expected_incarnation_missing` 是预期状态，不是故障。
- 恢复/上线流程：`dispatch_enabled=false` → 生成新的库外 UUID → 恢复 PG →
  把 `cluster_meta.incarnation_id` 与外部值对齐 → 置 `dispatch_enabled=true`。
  compose 里 `CONTROL_EXPECTED_INCARNATION` 目前为空，D6 接入前必须填。
- 端点尚未接入：D6 在 offer/claim 入口调用 `assert_dispatch_allowed`。

## D4 第一批：项目端点

- `POST /api/v1/teams/{team_id}/projects`（`admin`）：按 `(team_id, slug)` 自然键幂等，
  首次 201、重复提交 200 且返回同一个 id，不会建第二行。
- `GET /api/v1/teams/{team_id}/projects`（`member`）：显式按 `team_id` 过滤。
- **`projects` 表没有 RLS**（只有 tickets / assignments / ticket_events / artifacts /
  audit_events 开了 FORCE RLS），所以每条 SQL 都必须带 `team_id`，不能指望租户上下文兜底。
  `scripts/verify_projects.py` 里的「Team B 列表只含 beta、看不到 Team A 的 alpha」
  就是这条约束的回归测试；`tests/test_projects.py` 也断言了 SQL 里必须有 `team_id = :t`。
- 可复现负测：`python scripts/verify_projects.py`（401 / 403 / 201 / 幂等 200 /
  跨团队 404 / 无跨团队泄露），临时 fixture 在 finally 里清理。

## D4 第二批：conversations / 事件游标 / 状态机

- `POST|GET /api/v1/teams/{team_id}/projects/{project_id}/conversations`（member）：
  先校验 project 归属该 team，SQL 全程显式带 `team_id`（该表没有 RLS）。
- `app/events.py`：`ensure_stream_cursor` / `allocate_ticket_sequence` /
  `append_ticket_event`。游标用 `UPDATE ... RETURNING next_sequence - 1` 行锁分配，
  必须与事件 INSERT 在**同一事务**，提交成功后才允许对外通知；
  `TICKET_TRANSITIONS` 是 A0a 最小合法流转白名单。
- `GET /api/v1/teams/{team_id}/projects/{project_id}/tickets`（列表）、
  `GET /api/v1/teams/{team_id}/tickets/{ticket_id}`（详情 + 有序事件）、
  `POST .../tickets/{ticket_id}/transitions`（CAS 状态转换）。
  tickets / ticket_events 有 FORCE RLS，仍额外显式带 `team_id` 做双保险。
  非法流转 **409**、`purged` 工单派工类流转 **410**、并发 CAS 失败 **409**。
- 可复现负测：`python scripts/verify_d4_batch2.py`（11 项，含事件序列 1,2 连续、
  跨团队 404、purged 410、非法 409），fixture 在 finally 清理。

**`POST /tickets` 尚未实现，是有意的**：`tickets` 的 CHECK 要求创建时必须落在
`inline / artifact / purged` 三态之一，而 `inline` 需要 AES-GCM 密文、`artifact`
需要 staging→active 与预分配 ID。创建接口必须和 Prompt 三态那一批一起做完，
不能先做半个。DDL 里的 `(team_id, owner_id, idempotency_key)` 唯一约束已就位，
幂等逻辑随 `POST /tickets` 一起落地。

## 仍需后续补的

- `control_api_app` 的占位密码不能用于生产。
- Prompt 三态（inline AES-GCM、artifact 的 staging→active + 预分配 ID + 可延迟 FK、
  purged 410）+ `POST /tickets` 幂等键 `(team_id, owner_id, idempotency_key)`；
  需要新增 `cryptography` 依赖，单独一批。
- D6：在 offer/claim 入口调用 `assert_dispatch_allowed`。
