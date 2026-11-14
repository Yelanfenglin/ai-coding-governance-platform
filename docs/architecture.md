# 系统架构

[首页](../README.md) · [运行](development.md) · [监控](observability.md)

## 控制面与本地执行

![系统架构](images/architecture.svg)

Control API 管理团队权限、工单、审批、派工、事件和工件。设备 daemon 主动建立 WebSocket 连接，使用 Ed25519 签名完成持钥证明，再在绑定工作区执行任务。模型凭据、工程工具和运行时会话由宿主管理；控制面会保存工单 Prompt 密文、回传事件和 Diff。

| 部件 | 职责与源码入口 |
|---|---|
| Vue 管理台 | 登录、项目/工单、SSE 时间线、Diff 与管理操作；[control/](../apps/web-next/src/control/) |
| Control API | HTTP 业务端点、CSRF/RBAC、事务与团队上下文；[main.py](../apps/control-api/app/main.py)、[routes/](../apps/control-api/app/routes/) |
| 设备协议与派工 | 签名握手、offer/claim、事件 ACK、final、cancel 与租约；[ws.py](../apps/control-api/app/ws.py)、[dispatch_service.py](../apps/control-api/app/dispatch_service.py) |
| 设备 daemon | 工作区身份检查、journal/outbox、执行与回传；[ws_client.py](../apps/agent-runtime/app/daemon/ws_client.py)、[executor.py](../apps/agent-runtime/app/daemon/executor.py) |
| Agent Runtime | `cli.run_once` 装配、`loop.run_agent` 执行，沿用本地工具、检查与交付逻辑 |
| RAG API | 团队 key 鉴权、文档范围解析、检索/重排/原文展开；[auth_scope.py](../apps/rag-api/app/auth_scope.py)、[rag_service.py](../apps/rag-api/app/rag_service.py) |
| 后台 Worker | [reconcile.py](../apps/control-api/app/reconcile.py) 处理过期租约与 offer；[artifact_retention.py](../apps/control-api/app/artifact_retention.py) 清理工件内容 |

图的可编辑源为 [backend-architecture.json](diagrams/backend-architecture.json)，使用 Archify 生成。PostgreSQL 的 `control` 与 `rag_kb` 为独立数据库；Diff 内容保存在 `artifact-data` 卷，元数据保存在控制库。Redis 当前用于 RAG 模型配额，未作为设备派工队列。

## 一次任务怎样执行

```mermaid
sequenceDiagram
    participant UI as Vue 管理台
    participant API as Control API
    participant DB as PostgreSQL
    participant D as 设备 Daemon
    participant J as 本地 Journal / Outbox
    participant A as Agent Runtime
    UI->>API: 创建工单 / 审批 / 派工
    API->>DB: 检查权限与门禁，事务写入 assignment + offer
    API-->>D: WebSocket offer
    D->>J: 先记录 offer
    D->>API: claim(assignment, epoch)
    API->>DB: CLAIMED + execution lease
    API-->>D: claim_ack
    D->>A: 复用 cli.run_once → loop.run_agent
    A->>A: 检索 / 本地工具 / 宿主检查 / 交付记录
    A-->>D: 执行结果
    D->>J: 网络交付前写入保守终态
    D->>API: Diff / events / assignment.final
    API->>DB: 事件去重、分配游标、提交终态
    API-->>D: 对应 ACK
    D->>J: 收到 ACK 后清理 outbox
    API-->>UI: SSE 按 ticket_sequence 回放与更新
```

daemon 与原本地 Web/CLI 共用 Agent 入口，不另建模型执行循环。`TaskFinished` 在宿主检查与交付记录之后发出，`TurnFinished` 仅代表一次 turn 结束。

## 状态与一致性

| 对象 | 含义与约束 |
|---|---|
| Ticket | 用户工单；成功终态为 `COMPLETED`，与 assignment 的 `FINISHED` 分开 |
| Assignment | 一次派工尝试；重排递增 `attempt_no` 和 `lease_epoch`，旧 epoch 的控制上报被拒绝 |
| Dispatch command | offer/cancel 的交付记录；事件 ACK 只确认 offer，停止确认由 `cancel_ack` 完成 |
| Execution lease | claim 时创建、设备心跳续期；过期对账将执行状态转为 `INTERRUPTED` |
| Ticket event | 按 `source_event_id` 去重；游标分配与事件写入同一事务，SSE 按游标续读 |
| Local outbox | 事件与 final/cancel_ack 持久化，收到服务端 ACK 才清理 |

工作区活跃 assignment 的部分唯一索引负责阻止并发占用；canonical 路径与设备 ID 的哈希负责核对本地工作区身份。工具沿用本地用户权限，不提供 OS 沙箱。

未领取且命令过期的 offer 由 reconcile 回收。执行结束后的网络断线已有保守 final 兜底，重连可能收口为 `FAILED` 并保留交付待完成原因。

## 身份与数据范围

- 浏览器请求使用会话 Cookie、CSRF 与团队 RBAC；应用连接使用非 BYPASSRLS 角色。核心业务表启用 FORCE RLS，未启用 RLS 的团队表在 SQL 中显式限定 `team_id`。
- 设备使用一次性配对码登记公钥，WebSocket 握手通过 Ed25519 挑战签名验证持钥。Prompt 和 webhook secret 使用配置密钥加密存储。
- RAG 单独验证 API key；团队 key 限定团队范围，平台 key 用于服务间调用。PostgreSQL 先解析允许检索的文档 ID，Milvus 再在该范围中搜索；去重、版本晋升与锁按团队和产品限定。
- GitHub/Gitea PR webhook 验证 HMAC 签名并按 delivery 去重，再交给自动化规则生成待审批工单；不会直接跳过审批派工。

控制面的数据库状态、设备本地执行、RAG 检索证据、宿主编译检查和硬件结果是不同层次，分别记录与验证。

## 证据怎样进入 Agent

![规格检索与按需补查](images/retrieval.svg)

普通检索按型号与版本召回证据，再展开原文。可选规格约束图把芯片依赖、已知配置和源码命名写入关联起来，只补读缺失的依据。

<details>
<summary>规格约束图的输入、状态与适用范围</summary>

启用参数：`--spec-relations <关系文件.json>` 或 `SPEC_RELATIONS_PATH`。[关系文件示例](../apps/agent-runtime/examples/spec-relations.example.json)使用虚构芯片与来源。

| 输入或状态 | 含义 |
|---|---|
| `facts` | 已知配置或模式 |
| `source={path,function}` | 宿主读取所选 C 函数的命名写入，保留文件、行号和语句 |
| `ready` | 所选关系的引文已取全，且无未知条件或展开边界 |
| `configuration_status` | 配置满足、不满足或未知，与证据取全分别判断 |

关系按型号、版本和适用条件展开。未解析的分支、调用、间接写入与未知位保留未知；不猜复位值。图内核查范围与实机验证分别报告。

未加载关系文件时，沿用 `search_spec/read_context`；它们默认返回命中原文与来源，显式 `max_chars` 才截取。重排由配置或调用参数启用，缺失依据由现有 Agent 循环补查。

</details>

## 检查反馈与交付

![检查、交付与撤回](images/workflow.svg)

- **开发中**：模型调用检查工具，读取真实诊断后继续修改。
- **交付时**：宿主复验最终文件，保存 diff、依据和检查状态，再结束任务。
- **撤回时**：先核对全部受影响文件；存在后续冲突就整轮拒绝，原验收记录保留。

ADC 序列检查比较源、目标 C 模块的 API 行为，缩减失败序列并保存重放输入。它补充固定检查，有限搜索与主机执行范围单独记录。

<details>
<summary>运行时和源码入口</summary>

| 机制 | 源码 |
|---|---|
| 装配与运行循环 | [cli.py](../apps/agent-runtime/app/cli.py)、[loop.py](../apps/agent-runtime/app/loop.py) |
| C 定义与引用定位 | [source_symbols.py](../apps/agent-runtime/app/source_symbols.py) |
| 规格取证与约束核查 | [rag_tools.py](../apps/agent-runtime/app/rag_tools.py)、[spec_evidence.py](../apps/agent-runtime/app/spec_evidence.py) |
| 独立检查与交付 | [project_verification.py](../apps/agent-runtime/app/project_verification.py)、[delivery.py](../apps/agent-runtime/app/delivery.py)、[undo.py](../apps/agent-runtime/app/undo.py) |
| ADC 反例生成与重放 | [adc_sequences.py](../apps/agent-runtime/evaluation/checks/adc_sequences.py) |

工具按可并行与独占模式调度。会话事件、项目事实和用户偏好分别持久化，历史通过 FTS5 按需检索；压缩保持工具调用与结果配对。

模型瞬时故障有限重试，已输出正文和已执行工具不自动重放。熔断状态在进程内共享，服务重启后的任务续接与运行中透明恢复分别处理。

</details>
