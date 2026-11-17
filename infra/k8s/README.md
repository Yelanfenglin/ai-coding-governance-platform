# Control API 本机 Kubernetes 部署

面向 Windows / PowerShell 7 与 kind 单节点集群，部署独立 PostgreSQL、Redis、迁移 Job、初始化 Job 和双副本 Control API。数据库和工件各用一个 PVC，使用集群的默认 StorageClass；kind 提供本机存储。

WebSocket 保留在所属 API 进程；Redis 保存有过期时间的连接 token，并向所属进程转发帧。发布者等待实际 WebSocket 写入确认后才返回 `delivered=true`。连接替换与清理比较完整 token，旧连接不能删除新归属；WS 应答只发回原连接。

任务、命令、租约和终态仍以 PostgreSQL 为准。Redis Pub/Sub 不持久化消息，订阅失联会摘掉对应 API 的 readiness 并关闭本地 WS，重订阅后由 daemon 重连和现有 PG / journal 补发机制恢复。Redis 是可重建的路由状态，不配置持久卷。不同部署必须使用不同的 `CONTROL_DEVICE_ROUTING_NAMESPACE`；Pub/Sub 的 channel 不按 Redis DB 编号隔离，见 [Redis 说明](https://redis.io/docs/latest/develop/pubsub/#database--scoping)。

设备执行端、工作区、检查命令和模型凭据仍留在宿主。突然断线会停止本机当前执行、回传失败终态；正常 SIGTERM 则先通知 daemon，允许在途交付在排空预算内完成。需要重试时创建新 attempt，不将中断伪装为成功。`workers.yaml` 补充对账与工件保留 Worker；Kafka、relay 与 stats 消费者可按[自动扩缩容入口](kafka/README.md)单独接入。Prompt 保留期清理与 RAG 尚未部署进本集群。

## 准备集群和镜像

从仓库根目录执行。需要 Docker Linux 容器、kind、kubectl，以及本机已有的 `postgres:17-alpine`、`redis:7-alpine` 镜像。集群已存在时使用它的独立 kubeconfig，跳过创建步骤。

```powershell
$State = 'output/k8s-control'
$Kubeconfig = "$State/kubeconfig"
New-Item -ItemType Directory -Force $State | Out-Null
kind create cluster --name embedded-lab --image kindest/node:v1.37.0 --kubeconfig $Kubeconfig --wait 180s

docker build -t embedded-control-k8s:local apps/control-api
docker image save --platform linux/amd64 --output "$State/images.tar" postgres:17-alpine redis:7-alpine embedded-control-k8s:local
kind load image-archive "$State/images.tar" --name embedded-lab
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/namespace.yaml
```

单平台归档用于兼容 Docker containerd 存储，见 [kind 官方说明](https://kind.sigs.k8s.io/docs/user/known-issues/#unable-to-kind-load-docker-images)。所有 kubectl 命令显式指定 kubeconfig，不切换默认上下文。

## 首次生成凭据

以下步骤仅用于全新实验数据库。后续发布复用原有凭据；已有数据时不要重新生成密码或 Prompt 密钥。文件留在忽略的 output 目录，不提交 `.env` 或 Secret 导出。

```powershell
$dbPassword = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
$appPassword = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
$loginPassword = [guid]::NewGuid().ToString('N')
$promptKey = [Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).TrimEnd('=').Replace('+','-').Replace('/','_')
@("POSTGRES_PASSWORD=$dbPassword", "CONTROL_DATABASE_URL=postgresql+psycopg://control_owner:${dbPassword}@postgres:5432/control_lab") |
    Set-Content "$State/db-admin.env" -Encoding utf8NoBOM
@("CONTROL_APP_DATABASE_URL=postgresql+psycopg://control_api_app:${appPassword}@postgres:5432/control_lab", "CONTROL_PROMPT_KEY=$promptKey") |
    Set-Content "$State/api.env" -Encoding utf8NoBOM
@('CONTROL_BOOTSTRAP_EMAIL=admin@example.local', "CONTROL_BOOTSTRAP_PASSWORD=$loginPassword") |
    Set-Content "$State/bootstrap.env" -Encoding utf8NoBOM

kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create secret generic control-db-admin --from-env-file="$State/db-admin.env"
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create secret generic control-api-secrets --from-env-file="$State/api.env"
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create secret generic control-bootstrap --from-env-file="$State/bootstrap.env"
```

平台连接只交给迁移、初始化与跨团队维护 Worker。API 使用独立的 `control_api_app` 登录角色，按请求降权，不能获得管理 Secret。迁移 Job 在 Alembic 完成后把应用登录密码设置为 Secret 中的值。

## 初始化并启动

SQL 复用 `infra/control` 的现有文件，通过 ConfigMap 只读挂载；不维护第二份 DDL。

```powershell
$schemaArgs = Get-ChildItem infra/control/schema*.sql | ForEach-Object { "--from-file=$($_.Name)=$($_.FullName)" }
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create configmap control-schema @schemaArgs --dry-run=client -o yaml |
    kubectl --kubeconfig $Kubeconfig apply -f -

kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/postgres.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status statefulset/postgres --timeout=90s
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/redis.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/redis --timeout=60s
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/migrate.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab wait --for=condition=complete job/control-migrate --timeout=180s
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/bootstrap.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab wait --for=condition=complete job/control-bootstrap --timeout=120s
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/control-api.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-api --timeout=120s
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab get pods,pvc,jobs
```

先确认每个等待命令成功，再执行后一步；Job 失败时查看 `kubectl ... logs job/control-migrate` 或 `job/control-bootstrap`。已完成的 Job 不随 API 的滚动发布重跑。

API 的 startup / liveness 使用 `/health/live`，readiness 使用 `/health/ready`。未就绪返回 HTTP 503，使 Kubernetes 能摘除对应实例；[探针语义](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/)与数据库业务门禁分开。未注入 `CONTROL_EXPECTED_INCARNATION` 时，HTTP 可就绪，派工仍因实例身份未确认而关闭。

## 本机访问与发布

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab port-forward service/control-api 28091:8090 --address=127.0.0.1
```

保持终端开启，访问 `http://127.0.0.1:28091/docs`；登录信息来自本地 `bootstrap.env`。port-forward 绑定某个 Pod，不能用来证明升级期间 Service 的持续可用性；发布测试应从集群内通过 Service DNS 发请求。

升级使用不同镜像标签。存在 DDL 变化时，先用同一待发布镜像运行一次迁移 Job并确认成功：更新 `migrate.yaml` 的镜像，删除已完成的旧 `control-migrate` Job 后重建。应用 Pod 不自行迁移。

```powershell
$Image = 'embedded-control-k8s:release-2'
docker build -t $Image apps/control-api
docker image save --platform linux/amd64 --output "$State/release.tar" $Image
kind load image-archive "$State/release.tar" --name embedded-lab
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab set image deployment/control-api "control-api=$Image"
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-api --timeout=120s
```

需要回退时再执行：

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout undo deployment/control-api
```

发布采用 `maxUnavailable: 0`、`maxSurge: 1`：新实例须就绪才能替换旧实例。[滚动更新说明](https://kubernetes.io/docs/tutorials/kubernetes-basics/update/update-intro/)。API 回退不会撤销数据库迁移，DDL 需兼容前后两个版本。镜像回退到未启用 Redis 路由的版本时，需同时把副本数恢复为 1。

## 后台维护与监控

`workers.yaml` 使用相同的 Control 镜像部署 `reconcile-worker` 与 `artifact-retention-worker`，实验轮询间隔均为 5 秒。前者回收过期 offer、对账到期执行租约；后者处理到期工件，使用与 API 相同的工件 PVC。两者都是单副本 Recreate 发布，不自行迁移；平台数据库连接仅用于实验库的跨团队扫描。

Worker 指标由 `CONTROL_WORKER_METRICS_PORT=9400` 开启，默认 0 保留原有 CLI 行为。API 的 `/metrics` 与 Worker 的指标均经 Pod 自动发现采集。部署步骤、看板与故障告警见 [监控接入](monitoring/README.md)。

## SIGTERM 与在途交付

镜像通过 `python -m app.run` 启动。`ControlServer.shutdown` 在 Uvicorn 关闭现有 WS 之前排空设备；FastAPI lifespan 只做幂等兜底和资源释放。直接运行通用 `uvicorn app.main:app` 会绕过这一步，不能替代镜像入口。Uvicorn 的原生停机顺序见 [服务器实现](https://github.com/Kludex/uvicorn/blob/main/uvicorn/server.py)。

收到 SIGTERM 后，本实例 readiness 返回 503、拒绝新 WS 与 offer，向自己的设备发 goaway。daemon 收帧即停接新任务，保留在途任务的事件、工件和 final/ack 通路；完成后主动关 WS 并重连。其他副本继续就绪，库内全局 draining 不变。

默认设备排空预算 30 秒，连接关闭清理另留 2 秒；随后 Uvicorn 对剩余请求设 5 秒优雅退出等待。清单的 `terminationGracePeriodSeconds` 为 45 秒，为整个进程退出留出余量。排空到期后关闭剩余连接，本机任务停止并可靠补报 FAILED，重连后可以显式重试，不会报告为成功。

排空日志走已配置的 Uvicorn 日志通道，可看到开始、到期与结束；观察旧 Pod 的退出状态时应同时检查任务终态和待确认 journal，进程正常退出不等于任务交付成功。

## 路由集成测试

`CONTROL_DEVICE_ROUTING_REDIS_URL` 留空时保留单实例本地行为；启用时 Redis 订阅必须建立后 API 才能就绪。本实例关闭只向自己的设备发 goaway；显式集群 drain 使用跨实例广播。

路由测试连接独立实验 Redis，验证跨实例写入确认、离线/过期归属、无确认超时、连接替换、旧连接清理、广播范围和订阅重连。在一个终端建立本地转发：

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab port-forward service/redis 26379:6379 --address=127.0.0.1
```

另一个终端运行：

```powershell
$env:PYTHONNOUSERSITE = '1'
$env:CONTROL_TEST_REDIS_URL = 'redis://127.0.0.1:26379/0'
Push-Location apps/control-api
try { & ../rag-api/.venv/Scripts/python.exe -m pytest -q } finally { Pop-Location }
Remove-Item Env:CONTROL_TEST_REDIS_URL
```

测试使用独立随机 namespace，不清空 Redis；其中订阅断线测试仅关闭自己命名的连接。未设置测试 URL 时这些 Redis 集成项会跳过，其余单元测试照常执行。

kind 的本地 PVC 随实验集群删除而丢失；集群删除前另行备份需要保留的数据。两个 API 副本共用同一节点上的 RWO 工件卷；这验证进程级故障恢复，不提供节点容灾。本入口没有部署公网入口、TLS、集群外存储或数据库高可用。

## 一次性验收与 CI

`scripts/verify_k8s.py` 每次创建随机命名的独立 kind 集群，使用本目录清单、随机凭据、全新数据库和单独 kubeconfig；既有实验集群与默认 kubectl 上下文不参与验收。需要 Docker Linux 容器、kind 0.33.0、kubectl、PowerShell 7，以及安装了 `[dev,web]` 依赖的 Agent Python 环境。

```powershell
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONPATH = 'apps/agent-runtime'
& apps/agent-runtime/.venv/Scripts/python.exe scripts/verify_k8s.py
```

`--kind`、`--kubectl` 可指定可执行文件路径，`--output` 指定一个尚不存在的输出目录。已有官方 KEDA 2.21.0 core 清单时可用 `--keda-manifest` 复用下载文件。构建上下文仅复制 Control 源码、依赖声明与迁移文件，不包含 `.env` 或本机虚拟环境。

验收依次验证新库迁移与初始化、两个 API 副本及维护 Worker 就绪、跨副本派工与取消、重复 offer 只执行一次、持有 WS 的容器崩溃后的失败补报与显式重试，以及 SIGTERM 排空中完成和超时两条路径。硬崩溃通过 kind 节点的 containerd 向目标容器发送 SIGKILL，并确认退出码 137；SIGTERM 检查包含 goaway、就绪摘除、拒绝新 offer、真实容器退出状态与 journal ACK。

最后通过 600 条 HTTP 建票请求验证 Outbox、Kafka 和统计投影，临时注入每条 200ms 处理延迟形成积压，观察 KEDA/HPA 1→3→1、三个副本实际消费、20 次重复投递不增加计数、最终 lag 为 0。结束时恢复延迟并删除本次临时集群。受控任务执行真实宿主检查和工件交付，不调用模型。

CI 的 `k8s-control` Job 调用同一入口。成功与失败都保留 `report.json`、`logs/`、`diagnostics/` 七天；`private/` 中的 kubeconfig、镜像归档、工作区与 journal 不上传。失败后先收集 Pod 状态、事件及当前/上次容器日志，再删除本次集群，工作流还有同名清理步骤。Control 单测 Job 使用独立 Redis，确保路由集成项实际执行。
