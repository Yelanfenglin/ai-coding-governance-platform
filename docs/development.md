# 运行与验证

[首页](../README.md) · [原理](architecture.md) · [监控](observability.md)

## 后端控制面与管理台

下方命令面向 Windows / PowerShell。需要 Docker、Python 3.12+、Node.js 22+；宿主 C 检查另需可用的 GCC。

### 首次配置

```powershell
$env:PYTHONNOUSERSITE='1'
npm install
py -3.12 -m venv apps/agent-runtime/.venv
& apps/agent-runtime/.venv/Scripts/python.exe -m pip install -e "./apps/agent-runtime[web,dev,evaluation]"
py -3.12 -m venv apps/rag-api/.venv
& apps/rag-api/.venv/Scripts/python.exe -m pip install -e "./apps/rag-api[dev]" -e "./apps/control-api[dev]"
Copy-Item .env.example .env
Copy-Item apps/rag-api/.env.example apps/rag-api/.env
```

编辑根 `.env` 中的数据库密码、Prompt 加密密钥和 RAG key，并按 RAG 配置填写检索供应商。当前统一验证脚本使用 RAG 虚拟环境运行 Control API 测试；两个模块通过独立工作目录解析各自的 `app` 包。

### 启动服务

```powershell
# 先启动规格检索使用的 Milvus；该 compose 同时创建 rag-milvus-net。
docker compose -f apps/rag-api/infra/milvus/compose.yaml up -d
docker compose up -d --build postgres redis rag-api control-api reconcile-worker artifact-retention

# 另开终端启动前端。
npm run dev -w @platform/web-next
```

Vue 入口为 `http://127.0.0.1:5174/control/login`；Vite 将 `/api/control` 转发到 `127.0.0.1:8090`，保留 Cookie 与 SSE。同源访问的原本地 Agent 工作台位于 `/`，其启动方式见下节。

首次迁移后，由部署者创建组织、团队和首个管理员；密码通过交互输入，不放在命令参数中：

```powershell
docker compose exec control-api python -m app.bootstrap --email admin@example.local
```

命令返回组织、团队、用户 ID 和 `incarnation_id`。使用相同标识和密码重跑会复用记录；密码不符或既有成员不是有效管理员时失败并回滚。只有显式添加 `--platform-admin` 才授予平台管理权限。

确认这是首次创建的数据库后，将返回的实例 ID 保存在库外 `.env` 的 `CONTROL_EXPECTED_INCARNATION`，再开启派工：

```powershell
docker compose up -d --force-recreate control-api
docker compose exec -T postgres psql -U rag -d control -v ON_ERROR_STOP=1 -c "update control.cluster_meta set dispatch_enabled=true where id;"
```

PITR 恢复后需人工确认新实例身份，不能自动覆盖库外期望值。就绪检查可通过并不代表派工门禁已开启。启动 Control API 会执行 `alembic upgrade head`；Kafka relay/消费者属于可选实验，不是控制面启动依赖。

项目、会话和工单使用现有 HTTP API 创建。管理员通过 `POST /api/v1/teams/{team}/devices/pairing-codes` 获取一次性码，设备以 Ed25519 公钥调用 `/api/v1/devices/pair`。随后调用 `POST /api/v1/teams/{team}/devices/{device}/workspace-bindings`，提交 `project_id`、`workspace_ref` 和宿主计算的 `workspace_identity_hash`。哈希使用 `app.daemon.workspace_guard.identity_hash(Path(workspace).resolve(), device_id)`；绑定接口检查设备和项目同属当前团队，相同身份重复提交会复用，冲突返回 409。设备私钥保留在宿主。

### 启动设备执行端

在 `apps/agent-runtime` 的虚拟环境中运行 `python -m app.daemon`。按 [config.py](../apps/agent-runtime/app/daemon/config.py) 配置以下变量：

| 变量 | 用途 |
|---|---|
| `AGENT_DAEMON_WS_URL` | 本地示例 `ws://127.0.0.1:8090/ws/devices`；通过 TLS 代理部署时使用 `wss://` |
| `AGENT_DAEMON_DEVICE_ID` | 配对得到的设备 ID |
| `CONTROL_DEVICE_KEY_PATH` / `AGENT_DAEMON_KEY_PATH` | 本机私钥文件；也可通过 `AGENT_DAEMON_PRIVATE_KEY` 注入 |
| `AGENT_DAEMON_WORKSPACE` | 已绑定的宿主工程目录 |
| `AGENT_DAEMON_JOURNAL_DIR` | 工程外的本地状态目录 |
| `AGENT_DAEMON_VERIFICATION` | 可选的宿主检查 JSON 路径，格式见下方 `--verification` 示例 |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | 模型端点、凭据与模型；默认模型 `deepseek-flash` |
| `RAG_API_URL` / `RAG_API_KEY` | 规格服务地址与对应团队的 key |

daemon 直接读取进程环境，不会自动载入 `.env` 文件。私钥、模型凭据和 journal 目录均不提交仓库。

daemon 为每个任务在 journal 的 `deliveries/{assignment_id}` 下记录交付；有宿主检查时，在最终版本复验、记录交付后回传 `TaskFinished`。未配置检查时结果标为 `unverified`，不能当成编译或硬件验收。RAG 团队 key 与文档 ACL 由 RAG 部署侧配置，见 [RAG 环境示例](../apps/rag-api/.env.example)；下面的温度解码任务只验证本地代码与控制面链路，不验证规格检索或硬件。

### 隔离环境复现完整交付

以下入口管理独立 Compose project `governance-control-verify`，使用 `127.0.0.1:28090` 和独立卷，包含 PostgreSQL、API、reconcile 与 retention Worker：

```powershell
$env:PYTHONNOUSERSITE='1'
$env:PYTHONPATH='apps/agent-runtime'
& apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_control_delivery.py
# 显式调用默认模型 deepseek-flash；读取 agent-runtime/.env 的凭据。
& apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_control_delivery.py --real-model
```

默认使用受控 runner，覆盖初始化及幂等重跑、登录、项目、设备配对和绑定、审批阻断与放行、宿主检查、SSE 回放、Diff 下载校验和服务端终态。随后检查执行中断线、离线取消确认、同一工作区再次派工、过期 offer 回收和终态补发。`--real-model` 将成功任务替换为真实 `cli.run_once`，恢复实验仍使用受控 runner。证据保存到忽略的 `output/control-delivery/`；默认结束时移除该验证栈及其卷，`--keep-stack` 可保留现场，派工门禁仍会关闭。该脚本中读取并信任新实例 ID 的做法仅用于一次性验证栈。

### 统一检查

```powershell
$env:PYTHONNOUSERSITE='1'
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py --with-e2e
npm run build
```

真实服务验证脚本通过 Docker 操作测试数据、调用后台对账，并可能开关派工门禁。旧脚本的默认容器名指向演示栈，应显式传入独立容器参数；上面的 `verify_control_delivery.py` 已固定隔离目标并自动调用恢复验证。GCC 可执行文件存在仍可能缺少运行依赖，宿主编译失败时应先验证最小 C 程序。

## 本地工作台启动顺序

**准备环境 → 配置模型和知识库 → 启动 RAG → 启动工作台**

需要 Python 3.12+、Node.js 22+、PowerShell 7；知识库使用 PostgreSQL 和 Milvus。

<details>
<summary>首次安装与服务启动命令</summary>

从仓库根目录执行：

```powershell
$env:PYTHONNOUSERSITE='1'
npm install
py -3.12 -m venv apps/agent-runtime/.venv
& apps/agent-runtime/.venv/Scripts/python.exe -m pip install -e "./apps/agent-runtime[web,dev]"
py -3.12 -m venv apps/rag-api/.venv
& apps/rag-api/.venv/Scripts/python.exe -m pip install -e "./apps/rag-api[dev]"
Copy-Item apps/agent-runtime/.env.example apps/agent-runtime/.env
Copy-Item apps/rag-api/.env.example apps/rag-api/.env
```

填写 [Agent 环境变量](../apps/agent-runtime/.env.example)中的工程目录与模型凭据，以及 [RAG 环境变量](../apps/rag-api/.env.example)中的数据库、向量库和 provider。向量模型、维度与 collection 保持一致。

在一个终端启动知识库服务：

```powershell
docker compose -f apps/rag-api/infra/milvus/compose.yaml up -d
Push-Location apps/rag-api
& .venv/Scripts/python.exe -m alembic upgrade head
& .venv/Scripts/python.exe -B scripts/serve.py
```

在另一个终端回到仓库根目录，执行下方启动命令。原始 PDF 和知识库数据由部署者准备；解析、入库分别使用 `python -m app.parser.parse --help`、`python -m app.ingest --help`，需在 RAG 项目环境中执行。

</details>

```powershell
npm run dev
```

开发入口：`http://127.0.0.1:5174`。构建后执行 `npm run build`、`npm start`，入口为 `http://127.0.0.1:8081`。

## 日常检查

```powershell
npm test
npm run build
npm run test:e2e
```

Python 检查使用各模块虚拟环境并设置 `PYTHONNOUSERSITE=1`；浏览器 E2E 使用隔离工程和脚本对端。

<details>
<summary>固定工程任务、验收与 ADC 反例</summary>

用例在 [Agent evaluation](../apps/agent-runtime/evaluation/cases/)，将对应 [fixture](../apps/agent-runtime/evaluation/fixtures/) 复制为独立工程后运行。主机行为检查需要 GCC，可通过 `CC` 指定编译器。

宿主通过 `--verification <配置.json>` 提供检查命令；开发中返回反馈，交付时复验最终版本。配置示例：

```json
{"command": ["{python}", "tests/check_firmware.py"], "cwd": "{workspace}", "timeout": 60}
```

在 `apps/agent-runtime` 的项目环境中，离线检查与评分：

```powershell
.venv/Scripts/python.exe -m evaluation.runner check --case evaluation/cases/multi_module_change.json --workspace <工程目录> --out <检查目录>
.venv/Scripts/python.exe -m evaluation.runner score --case evaluation/cases/multi_module_change.json --delivery <delivery.json> --workspace <工程目录> --out <评分目录>
```

ADC 迁移用例为 `chip_migration_adc.json`；保留 fixture 的 `source/target` 结构。安装 `.[evaluation]` 后开启序列探索，修复后可重放反例：

```powershell
.venv/Scripts/python.exe evaluation/checks/adc_migration.py --workspace <工程目录> --out <工程外目录> --explore-sequences --sequence-examples 300 --sequence-steps 30
.venv/Scripts/python.exe evaluation/checks/adc_sequences.py --workspace <工程目录> --out <工程外目录> --replay <counterexample.json>
```

检查产物写到状态目录或工程外，历史评分使用对应轮次的最终工程版本。

</details>

<details>
<summary>交付后复验与撤回</summary>

Web 的“工程审阅”提供重新验收和撤回入口。CLI 在 `apps/agent-runtime` 的项目环境执行：

```powershell
.venv/Scripts/python.exe -m app.reverification --workspace <工程目录> --delivery <delivery.json> --verification <配置.json>
.venv/Scripts/python.exe -m app.undo --workspace <工程目录> --delivery <delivery.json>
```

复验核对工程与宿主配置；撤回核对全部受影响文件。Web 在这些操作期间互斥执行，CLI 在工程空闲时使用。结果单独保存，原任务、diff 与验收记录继续保留；工程外命令副作用单独处理。

</details>

<details>
<summary>RAG 接口与离线评分</summary>

默认前缀 `/api/rag`。设置 `RAG_API_KEY` 后携带 `X-API-Key`；Agent 的 `RAG_API_URL` 包含完整前缀。

| 接口 | 用途 |
|---|---|
| `GET /health` | 知识库就绪状态 |
| `GET /search` | 按问题、型号、版本检索 |
| `GET /documents/{doc_id}/context/{chunk_id}` | 展开原文 |
| `POST /query` | 检索、生成与引用检查 |

`rerank=true` 需服务端启用重排；`candidate_k` 控制候选池，`top_k` 控制返回量。未配置返回 422，重排降级保留为空的重排分数与状态。

在 `apps/rag-api` 使用项目环境：

```powershell
$env:PYTHONNOUSERSITE='1'
.venv/Scripts/python.exe -m pytest -q -m "not integration"
.venv/Scripts/python.exe -B evaluation/runner.py validate --pdf-root <原始PDF目录>
.venv/Scripts/python.exe -B evaluation/runner.py score --run-dir <已有检索产物> --split development
```

[retrieval](../apps/rag-api/evaluation/retrieval/) 保存冻结题库、来源映射与评分程序。题库文件保留构建时记录；已有实测结果见[首页](../README.md#效果与验证)。评分只读取已有产物，原文校验需要本机 PDF 与 chunk 文件。

</details>
