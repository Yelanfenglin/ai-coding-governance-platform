# Kafka 统计消费者自动扩缩容

在已有的 `embedded-control-lab` 中部署单节点 Kafka、Outbox relay 和 stats 消费组，使用 KEDA 按积压在 1–3 个消费者之间扩缩容。API 保持两个副本，设备执行仍在宿主；本入口不部署 activity 消费组。

消息、收件去重与统计投影复用 `app.kafka`。Kafka 使用独立 PVC，数据库复用本集群已迁移到 head 的 `control_lab`。这是单节点本机实验部署，Kafka 副本因子为 1。

## 安装 KEDA 与镜像

从仓库根目录运行；`$Kubeconfig` 指向现有实验集群，`kind` 已在 PATH。与基础部署保持相同的 Control 镜像。

```powershell
$Kubeconfig = 'output/k8s-control/kubeconfig'
$State = 'output/k8s-kafka'
New-Item -ItemType Directory -Force $State | Out-Null

docker pull apache/kafka:4.4.0
docker pull ghcr.io/kedacore/keda:2.21.0
docker pull ghcr.io/kedacore/keda-metrics-apiserver:2.21.0
docker image save --platform linux/amd64 --output "$State/images.tar" apache/kafka:4.4.0 ghcr.io/kedacore/keda:2.21.0 ghcr.io/kedacore/keda-metrics-apiserver:2.21.0
kind load image-archive "$State/images.tar" --name embedded-lab

./infra/k8s/kafka/install-keda.ps1 -Kubeconfig $Kubeconfig -StateDirectory $State
kubectl --kubeconfig $Kubeconfig -n keda rollout status deployment/keda-operator --timeout=120s
kubectl --kubeconfig $Kubeconfig -n keda rollout status deployment/keda-metrics-apiserver --timeout=120s
kubectl --kubeconfig $Kubeconfig get apiservice v1beta1.external.metrics.k8s.io
```

逐条确认命令成功再继续，外部指标 API 的 `AVAILABLE` 应为 `True`。`install-keda.ps1` 下载并保留官方 2.21.0 core 清单，使用其中的 CRD、控制器与指标服务，不安装 admission webhook；两个服务只观察本实验 namespace，各限制 256Mi 内存，并使用已载入的镜像。需要代理下载时给脚本传 `-Proxy http://127.0.0.1:实际端口`，不更改系统代理。Docker 拉取使用 Docker Desktop 已配置的网络。

KEDA 的证书初始化可能主动退出一次以加载新 Secret，应以随后 Pod 就绪、指标 API 可用为准。安装与参数语义见 [KEDA 部署文档](https://keda.sh/docs/2.21/deploy/)。

## 启动消息链路

```powershell
./infra/k8s/kafka/init-secrets.ps1 -Kubeconfig $Kubeconfig -StateDirectory $State
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/kafka/kafka.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status statefulset/kafka --timeout=180s

kubectl --kubeconfig $Kubeconfig -n embedded-control-lab create configmap kafka-topics --from-file=topics.sh=infra/kafka/topics.sh --dry-run=client -o yaml |
    kubectl --kubeconfig $Kubeconfig apply -f -
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/kafka/topic-init.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab wait --for=condition=complete job/kafka-topic-init --timeout=240s

kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/kafka/workers.yaml
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/kafka-relay --timeout=120s
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/consumer-stats --timeout=120s
kubectl --kubeconfig $Kubeconfig apply -f infra/k8s/kafka/scaledobject.yaml

kubectl --kubeconfig $Kubeconfig -n embedded-control-lab set env deployment/control-api CONTROL_KAFKA_EVENTS_ENABLED=true CONTROL_KAFKA_BOOTSTRAP_SERVERS=kafka:9092
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/control-api --timeout=120s
```

初始化脚本为已有的 `control_relay`、`kafka_stats` 角色生成随机口令，保存到 ignored 输出目录并建立 `kafka-workers` Secret；已有 Secret 时保留原凭据。relay 与消费者只获取自己的连接串，不能获得数据库管理 Secret。API 的事件开关只影响之后发生的事件，不补发启用前的历史记录；重新应用基础 `control-api.yaml` 会将开关恢复为关闭，需要时重新执行上面的 `set env`。

Topic 初始化直接挂载 `infra/kafka/topics.sh`：主 Topic 六分区，两组 DLQ/replay 各一分区。Kafka 仅通过集群内 DNS 访问，不发布宿主端口。

## 扩缩容与核验

`ticket-stats` 对应 `lab-ticket-stats-v1` 消费组，每副本目标 lag 为 50，最少 1、最多 3 个副本。触发器不指定单个 Topic，以合计组内订阅的主 Topic 与 replay Topic；最少一个消费者使新消费组能够建立订阅和初始位点。详见 [Kafka scaler](https://keda.sh/docs/2.21/scalers/apache-kafka/)。

KEDA 建立外部指标与 HPA，1–3 副本间的扩缩由 HPA 执行；HPA 回缩稳定窗口为 60 秒。`cooldownPeriod` 控制缩到 0，不用于本配置的回缩。消费者清单省略 `replicas`，避免重新 apply 时覆盖 HPA 的副本数。

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab get scaledobject,hpa
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab get hpa keda-hpa-ticket-stats -w
```

通过 HTTP 创建工单即可驱动真实 Outbox 和 relay。常规处理很快，小批量不一定积压；验证扩缩时可临时使用已有的测试延迟：

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab set env deployment/consumer-stats CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS=200
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/consumer-stats --timeout=120s
```

以 600 条建票事件为例，保留副本数与 lag 的时间序列，确认扩到三个就绪副本，并从逐 Pod 的 `kafka_events_handled_total{outcome="applied"}` 证明每个副本都处理过事件。完成后确认 Outbox 全部 done、收件记录与源事件对应、统计增量恰为 600、无死信；重复发送已处理信封后，收件数与统计量不增加。使用 `app.kafka.metrics` 独立检查实际 Kafka lag，最终观察 HPA 缩回一个就绪副本。

已安装的 Alloy 按 Pod 注解发现 relay 和消费者，扩容后逐副本采集，无需写入 Pod IP；`/metrics` 探针证明进程可响应，消息处理进度由上述计数与 lag 验证。验证结束将延迟恢复为 0：

```powershell
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab set env deployment/consumer-stats CONTROL_KAFKA_CONSUMER_HANDLER_DELAY_MS=0
kubectl --kubeconfig $Kubeconfig -n embedded-control-lab rollout status deployment/consumer-stats --timeout=120s
```

只停止消息实验时，先关闭 API 的事件开关并等当前 Outbox 与消费积压清空，再删除 `scaledobject.yaml` 和 `workers.yaml` 中的对象，最后把 Kafka StatefulSet 缩为 0；PVC 保留。不要只停 relay 后继续建票，否则 Outbox 会持续累积。
