# 本机 kind 监控接入

复用 `infra/monitoring` 的 Prometheus、Grafana 和 Loki。集群内仅增加 Alloy 与 kube-state-metrics，均用实验命名空间内的只读 Role；不挂节点文件系统或管理员 kubeconfig。

Alloy 自动发现标注的 Pod，分别抓取两个 API、两个 Worker 与状态 exporter，并把该命名空间的容器日志送入现有 Loki。指标中的 `scrape_pod` 表示采集来源；kube-state-metrics 自带的 `pod` 保留其原始含义，避免把被观测 Pod 覆盖成 exporter 自己。

## 部署

先按上级 README 启动 API、数据库和 Redis，并让现有 Grafana、Loki 运行。下方沿用已设置的独立 `$Kubeconfig`；从仓库根执行。

```powershell
# 构建本轮 API / Worker 代码并使用同一个镜像。
docker build -t embedded-control-k8s:local apps/control-api
docker pull registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.20.0
docker image save --platform linux/amd64 --output output/k8s-control/monitoring.tar embedded-control-k8s:local grafana/alloy:v1.21.2 registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.20.0
kind load image-archive output/k8s-control/monitoring.tar --name embedded-lab

kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/control-api.yaml -f infra/k8s/workers.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-api
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/reconcile-worker
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/artifact-retention-worker

& infra/k8s/monitoring/connect.ps1 -Kubeconfig $Kubeconfig
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create configmap control-alloy --from-file=config.alloy=infra/k8s/monitoring/config.alloy --dry-run=client -o yaml |
    kubectl --kubeconfig $Kubeconfig apply -f -
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/monitoring/collector.yaml -f infra/k8s/monitoring/state-metrics.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-monitor
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-state-metrics
& infra/k8s/monitoring/reload-grafana.ps1
```

镜像需先在本机缓存；网络受限时沿用 Docker 的代理或镜像源。重新使用 `local` 标签构建已有部署时，还需 `rollout restart`，或按主文档改用唯一发布标签；`apply` 不会因同标签内容改变而自动重启 Pod。

`connect.ps1` 启动原 Prometheus 并启用 remote-write 接收，把 Prometheus 与现有 Loki 接到 kind 的 Docker 网络，再按实际地址生成两个 Service / EndpointSlice。它不重启 Grafana 或 Loki；若上游容器重建，重跑脚本更新桥接地址。该桥接用于本机 kind，Pod 采集目标仍由 Kubernetes 动态发现。

Alloy 配置修改后更新 ConfigMap，并执行 `rollout restart deployment/control-monitor` 载入。采样间隔 5 秒。采集器使用临时 WAL，面向开发观测，不保证采集器重启期间的遥测数据不丢失。

## 看板与告警

看板：`http://127.0.0.1:3000/d/embedded-k8s-control`，包含 API 可用副本、WS 连接、路由状态、Worker 成功时间、批次统计、Pod 重启、HTTP 请求和进程 CPU / RSS，以及命名空间日志。

四条告警覆盖 API 路由不可用、API 副本不足、对账 Worker 停滞和工件 Worker 停滞。评估间隔 10 秒，持续异常 10 秒进入告警；Worker 以最近一次完整成功批次超过 30 秒或指标缺失为异常。文件级清理失败不会刷新成功时间。沿用现有 dashboard-only 通知策略，只在本机展示，不发送外部通知。

Worker 的 Pod Ready 只证明指标 HTTP 进程可达；业务是否持续成功需要看 `control_worker_last_success_timestamp_seconds`、`control_worker_cycles_total` 和批次指标。API 与 Worker 使用独立指标注册表，Worker 不导出 API 路由的默认零值。

HTTP 标签使用路由模板与状态码，不包含用户、设备、工单、请求体或密钥。API RSS/CPU 是进程指标，不能当作容器或节点峰值。

故障验证应先确认四条规则均正常，再只操作实验命名空间里的 Redis，观察指标、告警和日志，最后恢复到一个 Redis 副本。执行期间不应有真实任务；对演示 Compose 栈的 Redis 不做故障注入。
