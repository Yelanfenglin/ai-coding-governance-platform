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

首次迁移后，读取 `control.cluster_meta.incarnation_id`，将它配置为库外的 `CONTROL_EXPECTED_INCARNATION`，重新创建 Control API 容器，再按部署流程开启 `dispatch_enabled`。PITR 恢复后需人工确认新实例身份，不能把恢复出的值自动当成库外期望值。就绪检查可通过并不代表派工门禁已开启。

当前没有自助注册与初始化管理员向导；首次组织、团队和用户需由部署者初始化。验证脚本会创建并清理自己的 fixture，不提供长期演示账号。设备通过管理员生成的一次性配对码登记，再创建工作区绑定。

### 启动设备执行端

在 `apps/agent-runtime` 的虚拟环境中运行 `python -m app.daemon`。按 [config.py](../apps/agent-runtime/app/daemon/config.py) 配置以下变量：

| 变量 | 用途 |
|---|---|
| `AGENT_DAEMON_WS_URL` | 本地示例 `ws://127.0.0.1:8090/ws/devices`；通过 TLS 代理部署时使用 `wss://` |
| `AGENT_DAEMON_DEVICE_ID` | 配对得到的设备 ID |
| `CONTROL_DEVICE_KEY_PATH` / `AGENT_DAEMON_KEY_PATH` | 本机私钥文件；也可通过 `AGENT_DAEMON_PRIVATE_KEY` 注入 |
| `AGENT_DAEMON_WORKSPACE` | 已绑定的宿主工程目录 |
| `AGENT_DAEMON_JOURNAL_DIR` | 工程外的本地状态目录 |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | 模型端点、凭据与模型；默认模型 `deepseek-flash` |
| `RAG_API_URL` / `RAG_API_KEY` | 规格服务地址与对应团队的 key |

daemon 直接读取进程环境，不会自动载入 `.env` 文件。私钥、模型凭据和 journal 目录均不提交仓库。

### 统一检查

```powershell
$env:PYTHONNOUSERSITE='1'
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py
& apps/rag-api/.venv/Scripts/python.exe scripts/verify_all.py --with-e2e
npm run build
```

真实服务验证脚本通过 Docker 操作测试数据、调用后台对账，并可能开关派工门禁，使用独立验证栈。`verify_recovery.py` 覆盖取消命令重连送达、过期 offer 回收、执行后断线的终态补发。GCC 可执行文件存在仍可能缺少运行依赖，宿主编译失败时应先验证最小 C 程序。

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
