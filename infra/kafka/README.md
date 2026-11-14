# Kafka 实验栈（K0）

独立 Kafka/PG/API 实验环境，用于事务 Outbox → Kafka → 两个消费组的演进。
**不共享**演示栈的网络、卷、端口。

## 固定版本（K0 §3.1-1）

| 组件 | 版本 | 备注 |
|---|---|---|
| Broker | `apache/kafka:4.4.0` | digest `sha256:833b867a9585a141da455dc2b57431c65cbccb27f11c91f694444cca9f777e0f` |
| PG | `postgres:17-alpine` | 独立容器/卷/账号 |
| 客户端 | `aiokafka==0.12.0` | 见 `requirements.txt`；实测 Python 3.12.4 |

## 启动 / 停止

```bash
# 启动（独立 project）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml up -d

# 查看
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml ps
curl -s http://127.0.0.1:18090/health/ready

# 停止并删除实验卷（仅本 project；演示栈不受影响）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml down -v
```

端口：API `127.0.0.1:18090`，Kafka 宿主 `127.0.0.1:19092`；PG 不暴露宿主端口。

## Listener（K0 §3.1-2）

| 客户端位置 | bootstrap | 说明 |
|---|---|---|
| 容器内 | `kafka:9092` | `PLAINTEXT` |
| 宿主机 | `127.0.0.1:19092` | `EXTERNAL`，advertised 为 `127.0.0.1:19092` |

注意：**容器客户端不要用 `127.0.0.1:19092`**——advertised 地址会指回客户端自身。

## Topic（`topics.sh`）

| Topic | 分区 | 保留 |
|---|---:|---:|
| `lab.ticket-events.v1` | 6 | 7 天 |
| `lab.ticket-events.stats.dlq.v1` | 1 | 14 天 |
| `lab.ticket-events.activity.dlq.v1` | 1 | 14 天 |
| `lab.ticket-events.stats.replay.v1` | 1 | 7 天 |
| `lab.ticket-events.activity.replay.v1` | 1 | 7 天 |

`KAFKA_AUTO_CREATE_TOPICS_ENABLE=false`，Topic 由 `topic-init` 一次性创建。

## K0 前置检查结果（2026-11-14 实测）

1. 镜像 tag + digest 固定 ✅（见上表）。
2. 容器 `PLAINTEXT` 与宿主 `EXTERNAL` 均真实 produce/consume ✅
   （容器 console 1 条；宿主 aiokafka 12/12）。
3. `aiokafka==0.12.0` 连接/发布/消费/重平衡冒烟 ✅；
   **`auto_offset_reset='none'` 新组首次 poll 抛出 `NoOffsetForPartitionError`**
   （注意：不是部分文档写的 `NoOffsetError`，K3 的初始化逻辑按此异常处理）。
4. `down -v` 后重建：Topic 由 `topic-init` 重建、consumer group 清空、
   PG 迁移回到 `0010_platform_admin` / `control` 29 表 / `cluster_meta` 1 行 ✅。
5. 隔离：网络 `governance-kafka-lab-net`、卷 `governance-kafka-lab-{pg-data,broker-data}`、
   端口 18090/19092；与演示栈（`embedded-*`, 8090）无重叠 ✅。
   实测量级：Kafka ≈ 369 MiB、API ≈ 66 MiB、PG ≈ 40 MiB（空载）。

## 冒烟脚本

```bash
# 需要 aiokafka==0.12.0（可用独立 venv，避免污染应用 venv）
python scripts/verify_kafka_k0.py --bootstrap 127.0.0.1:19092
```

覆盖：宿主 EXTERNAL 生产/消费、分区分布、`auto_offset_reset='none'` 行为、
两消费者重平衡（分区不重叠且覆盖全部 6 分区、双方均有消费）。

## 实现备注（踩过的坑）

- `apache/kafka` 镜像的 CLI 在 `/opt/kafka/bin/`，**不在 PATH**；healthcheck 与
  `topics.sh` 都用绝对路径，healthcheck 用 `127.0.0.1:9092`。
- 实验栈 API 使用占位密钥/口令，需显式 `CONTROL_ALLOW_INSECURE_DEFAULTS=true`
  （仅隔离实验栈；演示/生产默认 false）。
- Windows + Git Bash 调 `docker exec ... /opt/...` 会被 MSYS 改写为宿主路径，
  需 `export MSYS_NO_PATHCONV=1`。
- 单节点 KRaft、`replication.factor=1`；`acks=all` 在本栈不代表跨节点容灾。

## K1：同事务集成事件与 Outbox

- 开关：`CONTROL_KAFKA_EVENTS_ENABLED`（settings 统一 `CONTROL_` 前缀；默认 false）。
  实验栈 compose 已设为 true。
- 接入点：`append_ticket_event` 在写入 `ticket_events` 后，对受支持类型调用
  `app.kafka.outbox.enqueue_integration_event`，在同一 PG 事务写 `domain_events` +
  `outbox_events`（destination `kafka.ticket-events.v1`）。
- `event_id` 是 UUIDv5（`team+ticket+ticket_sequence+event_type`），两张表
  `on conflict do nothing`，ack 重投/重放不会产生重复事件或 Outbox。
- 契约：`app/kafka/contracts.py` 只放行 UUID/序号/状态/布尔/短串；`reason` 自由文本、
  Prompt、Diff、工具输出、绝对路径一律不进消息；信封上限 32 KiB。
- 迁移 `0011_kafka_outbox`：Outbox 认领索引（供 K2 Relay）。

```bash
# 重建实验 API 并跑 K1 真实验证（HTTP 建单 -> Outbox；回滚无残留；重复入队幂等）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml build control-api
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml up -d control-api
python scripts/verify_kafka_k1.py --base-url http://127.0.0.1:18090
```

K1 实测：6/6（`ticket.created` 写 domain/outbox；payload 不含 prompt；rollback 三表无
残留；重复入队同一 event_id 且各 1 行）。control-api 单测 218 passed。

## K2：Outbox Relay

- `app/kafka/relay.py`：短事务 `FOR UPDATE SKIP LOCKED` 认领 pending（到期）或
  processing（租约过期）行，写 `claim_token`/`locked_until`/`attempts` 后提交；
  锁释放后发送，ACK 后只更新 `id + claim_token + state='processing'` 匹配的行。
- **发送正文 = `domain_events.payload` 里的完整信封**，不重新生成 event_id/时间/正文。
- `enable_idempotence=True` + `acks=all`；发送超时视为「可能已送达」：重建 Producer、
  回到 pending（有界指数退避 1/2/4…封顶 30s），允许重复，消费者按 event_id 去重。
- 旧 `claim_token` 晚到更新 0 行，不能覆盖新认领者；合约/序列化错误标 `dead`。
- 配置：`CONTROL_KAFKA_BOOTSTRAP_SERVERS`（容器 `kafka:9092`，宿主 `127.0.0.1:19092`）、
  `CONTROL_KAFKA_RELAY_{CLAIM_LEASE_SECONDS,POLL_SECONDS,SEND_TIMEOUT_SECONDS,MAX_BACKOFF_SECONDS}`。

```bash
# 一次性发布（验证/排障）
docker exec governance-kafka-lab-control-api-1 python -m app.kafka.relay --once

# 常驻 Relay（compose profile，默认不启动）
docker compose -p governance-kafka-lab -f infra/kafka/compose.yaml --profile relay up -d relay
```

K2 实测 `scripts/verify_kafka_k2.py` **7/7**：建单+取消两条 Outbox 被发送并标 done；
Kafka 消息正文与 `domain_events.payload` 完全一致；Broker 不可用时回到 pending 且
`attempts` 递增、**不误标 done**；Broker 恢复后发送成功；processing 租约过期的行可
被重新认领并发送（模拟 Relay 发完未标 done 即退出）。

## 下一步

K3：两个消费组（`lab-ticket-stats-v1` / `lab-ticket-activity-v1`）、`processed_events`
幂等投影、只读查询 API，以及 `auto_offset_reset='none'` 下的位点初始化。
