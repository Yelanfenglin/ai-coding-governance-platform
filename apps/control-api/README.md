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

- `0001_a0a_control`：执行 `infra/control/schema-a0a.sql`，**冻结为 24 表快照**，不再修改。
  否则重放 0001 会得到漂移后的 schema、0002 变成空操作。
- `0002_pairing_codes`：纯增量，执行 `infra/control/schema-0002-pairing.sql`，
  补 `control.pairing_codes`，并修复 0001 漏掉的 `device_credentials` 授权。
- `0003_assignment_lease_grants`：纯增量，补 `control_api` 对 `assignment_leases`
  的读写授权（claim 写 execution lease 需要；0001 只授权给了 dispatcher）。
- `0004_org_team_grants`：纯增量，补 `organizations` / `teams` 的写权限。
  这两张表是在 `59bbba1` 之后才加进 0001 的 GRANT 的，已执行 0001 的库不会重跑——
  `verify_grants_matrix.sql` 就是为抓这类「改了已发布迁移却没加增量」而加的。
- 容器里由 compose 把 `infra/control` 只读挂载到 `/srv/infra/control`；0002 优先复用
  `CONTROL_SCHEMA_SQL` 同目录，找不到再按仓库路径推导（容器内没有仓库路径）。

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

## Prompt 三态（已落地）

- `app/crypto.py`：AES-GCM、12B 随机 nonce、`prompt_hash`；密钥缺失 / 版本不符 /
  密文篡改一律 `PromptCipherError`，**不回退明文**。密钥来自 `CONTROL_PROMPT_KEY`
  （base64url 32B）；compose 默认给本地全零占位值，生产必须由密钥管理覆盖。
- `POST /api/v1/teams/{team_id}/projects/{project_id}/tickets`：
  - `mode=inline`：加密写 `prompt_ciphertext / prompt_nonce / prompt_key_version`，
    `prompt_hash = sha256(明文)`，`prompt_expires_at = now() + 30d`（绝对上限）。
  - `mode=artifact`：`prompt_artifact_ref` 必须指向 **active** 工件。
    `POST /artifacts` 预分配 ID 落 `staging`，`POST /artifacts/{id}/activate` 做 CAS 激活；
    staging 既不能建票，也不能派工（transitions 409）。
  - `(team_id, owner_id, idempotency_key)` 幂等：重放 200 且同一个 id；
    同键不同 `request_hash` 返回 409。
  - 工单、`event_stream_cursors` 行、`ticket.created` 事件**同事务**提交，序号从 1 开始。
  - `purged` 工单的派工类流转返回 410（上一批已实现）。
- 可复现负测：`python scripts/verify_d4_prompts.py`（12 项，含 staging 拒建票/拒派工、
  幂等重放、跨团队 404、inline 首事件 seq=1）。

## Prompt 保留期清理（已落地）

- `python -m app.retention --once`：平台级后台任务，cron 友好；`--interval` 可常驻轮询。
  它**必须用迁移连接（rag）跨团队扫描**——清理要越过 FORCE RLS，不能用
  `control_api_app`。
- 两条规则（§3.1 / §5 默认值，可配）：
  - `prompt_expires_at <= now()`：30 天绝对上限（`CONTROL_PROMPT_ABSOLUTE_RETENTION_DAYS`）。
  - 终态（COMPLETED / CANCELLED / FAILED）且最后一条终态事件（无事件时回落到
    `updated_at`）早于 `CONTROL_PROMPT_DELIVERY_RETENTION_DAYS`（默认 7 天）。
- 副作用：`prompt_storage='purged'` 并清空 ciphertext / nonce / key_version /
  artifact_ref（满足 DDL 的 CHECK）；仍未派工（QUEUED / BLOCKED / DISPATCHING /
  CANCELLING）的工单转 `CANCELLED` 并追加 `ticket.prompt_purged` 事件。
- 幂等：处理过的工单不再被候选查询命中；`FOR UPDATE SKIP LOCKED` 支持多 worker 并发。
- 可复现负测：`python scripts/verify_retention.py`（10 项，覆盖四条分支 + 第二次幂等）。

## 设备配对（D5-1）

- `POST /api/v1/teams/{team_id}/devices/pairing-codes`（`admin`）：生成一次性码，
  **只存 sha256**，明文仅在该响应出现一次；TTL 默认 10 分钟
  （`CONTROL_PAIRING_CODE_TTL_MINUTES`，也可用请求里的 `ttl_minutes` 覆盖）。
- `POST /api/v1/devices/pair`（未认证）：凭码换设备 + 凭据 + 团队授权。消费是
  CAS（`consumed_at is null`），并发只有一个成功；设备、凭据、授权、消费标记同事务提交。
- `DELETE /api/v1/teams/{team_id}/devices/{device_id}`（`admin`）：设备、团队授权、
  未过期凭据一起撤销。设备表没有 `team_id`，归属只经 `device_team_grants` 判定，
  非本团队一律 404。
- 可复现负测：`python scripts/verify_d5_pairing.py`（10 项：401/404、哈希落库、
  一次性重放 401、过期 401、跨团队撤销 404、级联撤销）。
- WSS 连接、PoP 签名、心跳见下一节（D5-2）；offer/claim 仍待 D5-3。

## 设备 WSS（D5-2）

- `/ws/devices`。帧序：`challenge`（server_nonce，10s TTL）→ `hello`
  （device_id + client_nonce + Ed25519 签名）→ `hello_ack`（deployment_generation /
  incarnation_id / dispatch_enabled / heartbeat_interval / capabilities）→
  应用层 `heartbeat` / `heartbeat_ack`。
- 签名载荷是 **80 字节二进制**：`server_nonce(32B) || client_nonce(32B) ||
  device_id(UUID 16B)`。**不要按字符串直接拼**——client_nonce 客户端可控，边界会歧义。
- 公钥与签名统一 base64url（raw 32B Ed25519，不用 PEM）。
- 关闭码：**4401** 签名或 nonce 失败、**4403** 设备未配对/已撤销/无团队授权、
  **4408** 未按时 hello 或心跳超时、**4001** 被同设备的新连接替换。
- nonce 一次性：hello 到达即消费；同一连接重复 hello 直接 4401。
- 注册表是**进程内** `device_id -> WebSocket`；单副本够用，多副本必须换 Redis 路由。
  断开只影响在线状态，不改变 ticket / assignment 真相。
- 可复现负测（宿主机需临时装客户端，服务端容器自带）：

  ```bash
  pip install --target output/wsdeps "websockets>=13,<16"
  PYTHONPATH=output/wsdeps python scripts/verify_d5_ws.py
  ```

## 派工 / claim / ack（D5-3）

- `POST /api/v1/teams/{team_id}/tickets/{ticket_id}/dispatch`（`admin`）：
  先过 §3.4 门禁（不通过 → **409 `dispatch_blocked`** + reason），再校验 Prompt 未
  `purged`、`workspace_binding` 属于该 device + project。同一 ticket 已有活跃 assignment
  时直接复用（**200 `reused=true`**，不新建 attempt、不递增 epoch）。
  新建路径在同一事务写 `domain_event` → `assignment(OFFERED)` → `dispatch_command(offer)`
  → ticket 置 `DISPATCHING` → `ticket.dispatched` 事件。
- WSS `claim`：CAS（`state='OFFERED' AND lease_epoch=:epoch`）。重复 claim 返回
  `claim_ack(already=true)`，**不新建 execution lease**；旧 epoch → error **409**；
  claim 同样要过门禁（**4409**）。
- WSS `ack`：command 置 acked，daemon 事件按服务端 `ticket_sequence` 落库；
  `source_sequence` 只用于缺口检测，不替代服务端序号。
- 重连补偿：`hello_ack` 之后按 device 重发未过期的 pending/sent offer（同一
  `command_key`，daemon 自行去重）。
- 可复现负测：`PYTHONPATH=output/wsdeps python scripts/verify_d5_dispatch.py`
  （临时开闸 → dispatch/重复 dispatch/补偿 offer/旧 epoch/claim/重复 claim/ack 序号 →
  关闸 409 → 恢复）。

## 重排与旧 epoch 拒绝（D5-4 第一批）

- `POST /api/v1/teams/{team_id}/tickets/{ticket_id}/retry`（`admin`）：只允许
  `FAILED` / `INTERRUPTED` 的 attempt 重排；新 attempt **`attempt_no+1` 且
  `lease_epoch+1`**，状态回到 `OFFERED` 并新建 offer command。
- `effect_status='unknown'` 时**禁止自动重派**（409，需人工对账）；
  `OFFERED/CLAIMED/RUNNING/INTERRUPTED/RECONCILING` 的 attempt 不能重排。
- 旧 attempt 的 `claim` 直接 409（状态不再是 OFFERED）；旧 epoch 的 `ack` 也被拒
  （只接受 `lease_epoch` 匹配且状态为 CLAIMED/RUNNING 的上报）。
- dispatch 侧补了 `assignments_active_binding_uniq` 的语义：同 device + workspace
  已有活跃 attempt 时返回 **409 `device_workspace_busy`**，并在并发撞索引时兜底。
- 可复现负测：`PYTHONPATH=output/wsdeps python scripts/verify_d5_retry.py`（9 项）。

## 取消与租约对账（D5-4 第二批）

- `POST /api/v1/teams/{team_id}/tickets/{ticket_id}/cancel`（`admin`）：
  - `QUEUED`/`BLOCKED` 且无活跃 attempt → ticket 直接 `CANCELLED`；
  - attempt 还没 claim（`OFFERED`/`INTERRUPTED`/`RECONCILING`）→ assignment + ticket
    一起 `CANCELLED`，**不发命令**；
  - 已 `CLAIMED`/`RUNNING` → assignment 置 `INTERRUPTED`、发 `cancel` 命令、ticket 进
    `CANCELLING`，等 daemon `cancel_ack` 再收口——服务端不单方面宣告「已停」。
- WSS `cancel_ack`：CAS（epoch 匹配且状态为 `INTERRUPTED`/`RUNNING`/`CLAIMED`）→
  assignment/ticket `CANCELLED`、cancel 命令 acked、追加 `ticket.cancelled`。
- `python -m app.reconcile --once`：扫描过期 execution lease，把 assignment/ticket 置
  `INTERRUPTED`、删除租约、追加 `ticket.assignment_interrupted`。**不自动重排**：
  `effect_status='unknown'` 必须人工对账，自动重派会重复副作用。
- 注意 `assignments` 表没有 `updated_at` 列（只有 `created_at/claimed_at/finished_at`），
  状态更新不要带它。
- 可复现负测：`PYTHONPATH=output/wsdeps python scripts/verify_d5_cancel.py`（9 项）。

## 仍需后续补的

- `control_api_app` 的占位密码、Prompt 占位密钥都不能用于生产。
- `decrypt_prompt` 已由 `pending_offers` 在 offer 下发时调用；`artifact` 工单的正文
  分发仍待 D7。
- **D6 第一步已落地**：`apps/agent-runtime/app/daemon/{config,journal,executor}.py`。
  journal 先 fsync 再允许 claim、只落 prompt_hash（白名单字段，绝不写明文）；
  executor 复用 `cli.build_parser` + `cli.run_once`，不重写执行循环；
  重复 offer 由 journal 幂等挡掉。11 个本地单测。
- **D6 第二步已落地**：`apps/agent-runtime/app/daemon/ws_client.py`。
  状态机 `connect → challenge → hello(PoP) → hello_ack → heartbeat → 收帧循环`；
  offer 严格按 `record_offer(fsync) → claim → execute → 事件 ack → assignment.final`；
  收帧循环只做分发（执行放独立 task，否则执行期间收不到 `cancel.request`）；
  重连按 outbox 顺序重发未 ack 事件。
  control-api 侧新增 `assignment.final` 帧与 `finalize_assignment`
  （assignment → FINISHED/FAILED、ticket → COMPLETED/FAILED）。
- **Prompt 随 offer 下发**：`pending_offers` 在服务端解密 inline Prompt 后放进帧；
  解密失败（密钥缺失 / 版本不符 / 篡改）**一律不发**，宁可让 daemon 重连重试。
  daemon 只落 `prompt_hash`（journal 白名单保证），事件与日志不落正文。
  `artifact` 工单暂不下发正文，待 D7 接工件分发。
- **在线推送**：`registry.send` 带 per-connection 锁（HTTP 路由与 WSS 收帧会并发写同一
  socket）；dispatch 后立即推给在线设备，离线返回 `delivered=false`，靠 hello 补偿。
- 端到端（**必须用 agent-runtime venv**，rag-api venv 缺 PyYAML）：

  ```bash
  PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
      scripts/verify_d6_e2e.py
  ```

  当前共 **16 项**（含在线 cancel、Diff 工件、审计时间线、`final_ack` 终态与卷清理）。
- **在线 cancel**：cancel 端点 commit 后向在线设备推 `cancel.request`（返回 `delivered`）；
  daemon 收到即 `cancel_event.set()`，执行结束后走 **`cancel_ack`** 而不是
  `assignment.final`——服务端此时已把 assignment 置 `INTERRUPTED`，发 final 会被 409。
  离线仍靠重连补偿。
- **审计时间线**：`GET /api/v1/teams/{team_id}/tickets/{ticket_id}/audit` 把
  `ticket_events`（带 `ticket_sequence`）与 `audit_events`（`metadata`/`result`）
  合并按时间排序，跨团队 404。注意 `audit_events` 的列是 `metadata` 不是 `payload`。
  目前审计写入尚未接（timeline 主要来自 ticket_events）。
- **Diff 工件**：daemon 执行前后对 workspace 做文本快照（**排除 journal 目录**），
  `collect_diff` 生成 unified diff；通过 WSS `artifact.upload` 上传——连接已 PoP 认证，
  不为 daemon 再造一套 HTTP 凭据。服务端落本地持久卷（`CONTROL_ARTIFACT_DIR`），
  DB 只存 `storage_ref/sha256/size_bytes`。
  下载 `GET /teams/{team_id}/artifacts/{id}` 校验团队后返回内容并写
  `artifact.downloaded` 审计；列表里的 `available=false` 表示元数据在但内容不在
  （未上传或已清理）——前端据此显示「暂不可查看」，不伪造内容。

## D6 工件安全加固与生命周期

外部复验发现 12 项问题，另有 1 项同类缺陷（`final_ack` 缺 `assignment_id`），已全部修复：

- **服务端写入**：上传 kind 白名单只允许 `diff`；`artifact_path` 做 UUID 规范化 +
  `resolve()/relative_to()` containment；大小与 sha256 一律以 `content.encode('utf-8')`
  的实际字节为准，客户端声明值只做一致性核对；**先 INSERT 再写盘**——DB 约束失败
  不落文件，写盘/commit 失败则 rollback 并清理已写文件。
- **帧协议**：所有 `error` 帧与 `final_ack` 都带 `assignment_id`。缺了它 daemon 的
  `_pending` future 会挂到 30s 超时，把「明确失败」退化成「无响应」。daemon 侧 diff
  上传失败重试一次，仍失败则 `succeeded=false`（禁止虚假成功 final）；事件 ack 失败同样
  标失败。
- **diff 生成**：不跟随 symlink、`resolve()` 后拒绝 workspace 外路径；文件数/单文件大小
  超限与读取失败都写 `# [snapshot]` 标记，并把路径记入 `omitted`，避免把「没采到」误报
  成删除；非法 UTF-8 输出 `# [binary]` + sha256 标记块（不同非法字节不会生成空 diff）；
  缺尾换行补换行以免 `-old+new` 粘连；截断**总长**不超过 `limit_bytes`（含标记后缀）。
- **生命周期**：`python -m app.artifact_retention --once` 按 `retention_until` 删除到期
  工件内容并置 `purged`（下载端 410，元数据保留供审计）；`--purge-orphans` 清理卷里
  DB 无记录的文件与残留 `.tmp`，`--orphan-age-seconds` 防误删正在上传的文件。
  E2E 的 finally 会调用它清卷，清理失败则脚本非零退出。
- **镜像**：Dockerfile 不再 `pip install --no-deps .`（build isolation 会让构建卡死，
  且把 `app` 复制进 site-packages 形成两份代码）；构建期强制导入
  `app.main / app.artifact_store / app.artifact_retention / app.routes.artifacts`，
  漏文件直接构建失败。**验证一律只用镜像，禁止 `docker cp` 热修**。

验收命令（都用 agent-runtime venv）：

```bash
PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_d6_e2e.py
PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_d6_artifact_negatives.py
```

新增负测：穿越 kind、声明大小撒谎、上传失败仍 final、无尾换行、非法 UTF-8、symlink
越界；前两条与「失败帧带 assignment_id」另有真实容器 WSS 负测（9 项）覆盖。
Windows 上「真实 symlink」用例会 skip（需开发者模式），逻辑分支由 monkeypatch 用例覆盖。

## A0a SSE 事件流

`GET /api/v1/teams/{team_id}/tickets/{ticket_id}/events`（`text/event-stream`，
cookie 会话 + `require_team_role("member")`）：

- `id` 复用 `ticket_events.ticket_sequence`，`event` 是事件 type，`data` 是 JSON。
- 首连（无 `Last-Event-ID`）回放全部历史再持续推送；重连带 `Last-Event-ID`，
  或 query `last_event_id`（query 优先），只发 `ticket_sequence > last`，不丢不重。
  非法头按 0 处理——宁可重放让客户端按 id 去重，也不能丢事件。
- 无新事件时每秒发 `: keep-alive` 注释心跳，不带 id、不推进游标。
- 每个轮询周期**新开 session 并重设租户上下文**：不开长事务、连接池不串租户，
  且 READ COMMITTED 下能看到刚提交的事件。
- 跨团队 / 同团队不存在工单一律 404；未认证 401。

前端用原生 `EventSource(url, {withCredentials: true})` 即可，同源 cookie 自动携带，
浏览器重连会自动带 `Last-Event-ID`。

```bash
PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_sse.py
```

9 项真实容器验收：首连回放、重连不重、断线期间新事件不丢、非法头回退、
query 优先级、401 / 跨团队 404 / 不存在工单 404。

## 工件保留期常驻 worker

`compose.yaml` 新增 `artifact-retention` service：与 control-api **共用镜像**并共享
`artifact-data` 卷，每小时跑 `app.artifact_retention --interval 3600 --purge-orphans
--orphan-age-seconds 3600`；不跑迁移、不暴露端口。这是配置变更，**需下次
`docker compose up -d` 才会启动**——本轮验证只启动 control-api，未擅自拉起 worker。

`verify_d6_e2e.py` 的审计时间线断言已改成按 `source` 统计 + 重试查询，不再硬编码
timeline 总条数（事件/审计落库有毫秒级竞态，旧写法偶发失败）。

## A0a 展示层（已完成，`bea1526`）

登录 / 项目·工单列表 / 工单详情（SSE 时间线 + Diff 面板 + 取消）已由 web 前端实现，
`e2e/control-flow.spec.ts` 用真实 Chrome → Vite 代理 → control-api → PG 跑通全链路。
**边界**：浏览器 E2E 未驱动真实设备进程；「派工 → daemon 执行 → Diff 内容」仍由
`verify_d6_e2e.py` 覆盖。要在浏览器里看到真实 Diff，需再加测试专用 daemon harness。

## A0b 可靠执行

### 协议 N-1 兼容

`app/protocol.py`（control-api）与 `app/daemon/protocol.py`：`PROTOCOL_VERSION=2`、
`MIN_SUPPORTED=1`。老 daemon 不带 `protocol_version` 仍按 v1 接受；过老/过新/非法值
一律 4409（在 PoP 验签之后才拒，避免未认证探测）。`BASELINE_CAPABILITIES` 是 v1 依赖的
最小能力集合，只能新增不能删；`scripts/check_protocol_sync.py` 在 CI 里钉住两端版本一致。
`hello_ack` 下发 `protocol_version / min_supported / negotiated / capabilities`（新增 `goaway`）。

### goaway + drain（滚动发布）

- **0006** 给 `cluster_meta` 加 `draining`。放在库内而不是进程内存：多副本必须看到
  同一个「停止派工」事实。
- `POST /api/v1/admin/drain`（团队 admin + CSRF）→ 落库 → 广播 `goaway`；`DELETE` 解除。
  状态写入复用 retention 的平台级连接，**不给最小权限角色开 `cluster_meta` UPDATE**
  （否则应用角色就能改 `dispatch_enabled`/`incarnation_id`，门禁形同虚设）。
- drain 期间：`dispatch_gate` reason=`draining`、`/health/ready` 返回 `ready:false`（摘流量）、
  新 WSS 连接收到 `goaway` 而不是 `hello_ack`、lifespan shutdown 兜底广播 goaway 再关连接。
- daemon 收到 `goaway`：停止接新 offer → 等在途任务收口（`drain_timeout_seconds`）→
  主动关连接 → 按 `reconnect_after_ms` 退避重连。

### PITR 演练与 incarnation 外部配置

`CONTROL_EXPECTED_INCARNATION` 必须由部署侧**从库外注入**（KMS / 环境变量），绝不存 PG
或镜像：PITR 会把库内 `incarnation_id` 一起回滚，只有库外值能证明「这是恢复后的新实例」。
首次部署取 `select incarnation_id from control.cluster_meta where id` 写入外部；恢复后不要
跟着更新——门禁会自动拒绝，人工确认后再轮换。`scripts/verify_a0b_pitr.py` 8 项覆盖：
库内回滚 → `ready=false/incarnation_mismatch`、gate 拒绝、claim 4409、HTTP dispatch 409；
恢复后门禁放行；外部期望值全程未写入 PG。

### canonical realpath 工作区锁

`app/daemon/workspace_guard.py`：`resolve(strict=True)` 固化 canonical 路径，
`sha256(canonical|device_id)` 作为身份，与 `workspace_bindings.workspace_identity_hash` 比对。
`pending_offers` 随 offer 下发该值；不匹配时 daemon **绝不碰本地代码**，但仍走
`claim → final(failed)` 让服务端收敛，不留 OFFERED 僵尸；执行前后再校验一次，防 symlink
掉包。不做 OS 文件锁——崩溃残留的锁文件会永久阻塞设备，得不偿失。

A0b 验收（agent-runtime venv）：

```bash
PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_a0b.py
PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_a0b_pitr.py
```

## A1a 模型网关（第一批：配额 + 调用记录）

rag-api 侧 `app/model_ai/gateway.py` 包一层 `LLMProvider`，不改 provider、不改
`rag_service` 调用签名：

- `RAG_LLM_TOKEN_QUOTA=0`（默认）时**不包装**，行为与旧版完全一致；
- `>0` 时按 `scope` 固定窗口计 token（当前 `global`；将来把 team_id 传进 scope 即按团队）。
  超限抛 `QuotaExceeded`，调用方应按 429 处理，**不要**当成 provider 故障走 retrieval-only 降级；
- provider 失败**不扣配额**（避免一次故障把窗口烧光、放大成长期不可用），并记录
  `model_call` 日志：scope/model/outcome/latency/tokens/error，**不含 prompt/answer 正文**；
- 后端 `memory`（默认）或 `redis`；Redis 未安装/连不上自动回退 memory，不拖垮主链路。

单测 8 条：透传与记录、超限不调用 provider、故障回退配额、degraded 记录、配额边界、
后端回退、Redis 缺配置报错、token 估算。

**A1a 待办**：RAG ACL 需要先给 rag-api 引入 team 维度（当前 `QueryRequest` 只有
product/version）；审批流需要新表 + 状态机 + 端点。两者都依赖 control-api 的团队模型，
建议各自单独一批，不要和网关混在一起。

## 一次性验收

```bash
python scripts/verify_all.py            # 三个 app pytest + ruff + SQL 守卫 + compose/协议守卫
python scripts/verify_all.py --with-e2e # 追加 E2E/SSE/工件负测/A0b/PITR 五个真实容器脚本
python scripts/verify_all.py --only control-api   # 按标签筛选
```

`verify_all.py` 统一超时、失败打印命令与输出尾部、最后给 PASS/FAIL 汇总并非零退出。

## A1a 审批（Approvals）

- `POST/GET /api/v1/teams/{team}/tickets/{ticket}/approvals`：成员发起/查看审批请求。
- `POST /api/v1/teams/{team}/approvals/{id}/decide`：管理员裁决（approved/rejected，重复裁决 409）。
- 迁移 `0007_approvals`；审批表不做 FORCE RLS，API 层强制 `team_id` 过滤，跨团队 404。

## A1b 自动化规则（Automation）

触发器是归一化事件入口，`Issue/PR/CI`（后续由 Git webhook 喂入）与 `manual` 共用同一接口；
`manual` 允许显式 `rule_id` 直接跑，便于无外部依赖自测与演示。

- `POST/GET/PUT/DELETE /api/v1/teams/{team}/automation/rules`：规则 CRUD（admin 写、member 读）。
  - `trigger_source` 限定合法源；`action.project_slug` 必填（建单目标项目）。
  - `match` 支持 `repo`/`author` 精确、`labels_include` 全包含、`title_contains` 子串；空匹配则恒命中。
- `POST /api/v1/teams/{team}/automation/triggers`：归一化事件触发器（member）。
  - 按源 + 条件筛选启用规则，对能解析到项目的规则建**待确认工单**；`rule_id` 显式指定时强制只跑该规则（忽略 source/match）。
  - 「待确认」复用 A1a 审批门禁：自动化工单默认 `requires_approval=true`，写入 pending 审批；
    `dispatch` 入口的 `_ensure_no_pending_approval` 因此阻断派工，直到管理员裁决。
  - 幂等：`auto:{team}:{source}:{external_id}` 作 idempotency_key，webhook 重投不重复建单。
- `tickets.auto_created` 标志：列表/详情接口透出，便于管理台筛选「自动化生成的待确认工单」。
- 迁移 `0008_automation`；`automation_rules` 不做 FORCE RLS（与 projects/conversations/approvals 一致），API 层强制 `team_id`。
- 单测 11 条覆盖匹配引擎/模板/路由契约；真实容器 E2E `scripts/verify_a1b_automation.py` 14/14
  覆盖 CRUD + 触发器建单 + 审批门禁阻断/放行 + 幂等 + 不匹配 + 跨团队 404 + 清理。

**A1b 待办（非阻塞）**：知识空间细分（team 以下按 project/space）、审批策略引擎
（目前「任何 pending 审批都阻断派工」，还不是「按动作/风险决定是否需要审批」）。
Git webhook（Gitea/GitHub 验签、delivery 去重、PR 链接→建单）与管理台前端按既定顺序排后。

