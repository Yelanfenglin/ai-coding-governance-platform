# Control API

FastAPI 控制面：管理团队身份、项目、工单、审批、设备派工、事件时间线、Diff 工件与 Git 自动化。设备上的代码执行由 Agent daemon 完成，控制面不持有模型凭据，也不直接运行工程工具。

[项目首页](../../README.md) · [系统架构与任务时序](../../docs/architecture.md) · [安装与验证](../../docs/development.md)

## 运行

PostgreSQL 使用独立 `control` 数据库。全新数据卷由 `infra/control/init-control-db.sql` 初始化，已有卷需先创建该库。容器启动时执行 Alembic 迁移，DDL 文件通过只读挂载提供。

```powershell
# 从仓库根目录启动 API 与后台任务。
docker compose up -d --build control-api reconcile-worker artifact-retention

# 或使用已安装 control-api 依赖的 RAG 虚拟环境在本机运行。
$env:PYTHONNOUSERSITE='1'
Push-Location apps/control-api
& ../rag-api/.venv/Scripts/python.exe -m alembic upgrade head
& ../rag-api/.venv/Scripts/python.exe -m app.run
```

本机运行需在进程环境或 Control API 配置中设置连接串与密钥。Windows 使用 `app.run` 的 SelectorEventLoop，避免 psycopg 异步连接与默认 ProactorEventLoop 不兼容。API 默认端口 `8090`，接口定义可在 `/docs` 查看。

## 身份、隔离与配置

| 配置或机制 | 行为 |
|---|---|
| `CONTROL_DATABASE_URL` | 迁移和平台级维护连接，需要 DDL / 跨团队维护权限 |
| `CONTROL_APP_DATABASE_URL` | 应用运行时连接，使用非超级用户、非 BYPASSRLS 的 `control_api_app` |
| `SET LOCAL ROLE control_api` | 每个应用事务降权，事务结束后清除角色设置 |
| 团队上下文 | `SET LOCAL` 绑定 `app.team_id` / `app.user_id`；核心表 FORCE RLS，其余团队表显式过滤 |
| Cookie / CSRF / RBAC | 登录获得会话与 `csrf_token`，受保护的写请求携带 `X-CSRF-Token`；按团队角色授权 |
| `CONTROL_PROMPT_KEY` | base64url 编码的 32 字节 AES-GCM 密钥；用于 Prompt 与 webhook secret 加密 |
| `CONTROL_ALLOW_INSECURE_DEFAULTS` | 本地 compose 允许占位配置；部署时关闭并注入实际密钥、密码 |
| `CONTROL_EXPECTED_INCARNATION` | 库外注入的实例身份，配合 `dispatch_enabled` 和 drain 状态控制派工 |
| `CONTROL_COOKIE_SECURE` | 通过 HTTPS 部署时启用 Secure Cookie |

`control-local-dev` 和 compose 的全零 Prompt key 是开发占位值。修改应用角色密码时，需同时更新 PostgreSQL 角色与连接配置。完整配置见 [settings.py](app/settings.py)。

`GET /health/live` 检查进程；`GET /health/ready` 检查数据库、应用角色与实例身份，并返回派工门禁状态。门禁未配置或未开启时，API 可以就绪，但 offer/claim 仍拒绝。PITR 恢复后的实例身份需由部署者核对，不能随数据库一起回滚或自动覆盖外部期望值。

## 业务接口

| 入口 | 用途 |
|---|---|
| `/api/v1/auth/*` | 登录、会话、退出 |
| `/api/v1/teams/{team}/projects` | 团队项目管理 |
| `/api/v1/teams/{team}/projects/{project}/conversations` | 项目会话 |
| `/api/v1/teams/{team}/projects/{project}/tickets` | 工单创建与列表，Prompt 加密存储 |
| `/api/v1/teams/{team}/tickets/{ticket}/dispatch`、`retry`、`cancel` | 派工、重排和取消 |
| `/api/v1/teams/{team}/tickets/{ticket}/events` | SSE 时间线，按 `ticket_sequence` 续读 |
| `/api/v1/teams/{team}/tickets/{ticket}/approvals` | 发起与查询审批；裁决走团队 approvals 端点 |
| `/api/v1/teams/{team}/automation/*` | 规则 CRUD 与归一化触发器 |
| `/api/v1/teams/{team}/git-integrations` | 注册 GitHub/Gitea 仓库与 webhook secret |
| `/api/v1/webhooks/git/{provider}` | PR webhook 验签、delivery 去重、规则触发 |
| `/api/v1/devices/pair`、`/ws/devices` | 一次性配对与设备 WebSocket 协议 |

首次用户和团队由部署者初始化，当前没有自助注册向导。自动化生成的工单带 pending 审批；审批门禁阻止直接派工。当前 Git webhook 接收 PR 事件，复用自动化服务，不自动推送代码或发布 PR。

## 派工与交付约束

- 工单与一次执行尝试分开：Ticket 成功为 `COMPLETED`，Assignment 成功为 `FINISHED`。重排递增 attempt 和 epoch，拒绝旧控制帧。
- 设备公钥通过一次性配对登记，握手用 Ed25519 挑战签名验证。工作区绑定使用 canonical 路径与设备 ID 的哈希核对身份，数据库部分唯一索引限制活跃工作区占用。
- 设备心跳续期 execution lease。对账 Worker 将失联执行标为 `INTERRUPTED`，回收从未领取且已过期的 offer；对账不等于自动重派。
- 事件按 `source_event_id` 去重，游标分配与事件写入同一事务。未被新 attempt 取代的终态 attempt 可以补发迟到事件；事件 ACK 只确认 offer 命令。
- Diff 元数据在 PostgreSQL，内容在 `artifact-data` 卷；下载检查团队权限。保留期 Worker 清理到期内容，元数据继续用于审计。
- daemon 本地先持久化事件和控制 outbox，收到 ACK 后清理。执行后交付中断时，保守 final 可在重连后将服务端收口为 `FAILED`。

## 验证

```powershell
$env:PYTHONNOUSERSITE='1'
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py --with-e2e
```

基础检查执行三端 pytest、Ruff、协议/Compose 检查及 SQL 守卫。CI 使用 PostgreSQL 校验迁移、RLS 与权限矩阵。真实服务脚本使用临时 fixture，并可能开关派工门禁或运行对账，需使用独立验证栈。

[verify_recovery.py](../../scripts/verify_recovery.py) 覆盖取消命令重连送达、过期 offer 回收、执行后断线终态补发。

## 源码导航

- [routes/](app/routes/)：鉴权、团队、项目、工单、审批、Git 和管理端点。
- [dispatch_service.py](app/dispatch_service.py)、[ws.py](app/ws.py)：派工状态推进与设备消息。
- [db.py](app/db.py)、[events.py](app/events.py)：应用角色、租户上下文、事件事务与游标。
- [dispatch_gate.py](app/dispatch_gate.py)、[startup_checks.py](app/startup_checks.py)：恢复门禁与配置检查。
- [reconcile.py](app/reconcile.py)、[artifact_retention.py](app/artifact_retention.py)：独立后台维护进程。
- [infra/control/](../../infra/control/)：DDL、角色与 SQL 守卫；[tests/](tests/)：模块单测。
