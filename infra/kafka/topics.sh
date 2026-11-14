#!/usr/bin/env bash
# K0 Topic 初始化：显式创建，禁止自动建 Topic。
set -euo pipefail
B="${KAFKA_BOOTSTRAP:-kafka:9092}"
KT="/opt/kafka/bin/kafka-topics.sh"

create() {
  local topic="$1" partitions="$2" retention_ms="$3"
  "$KT" --bootstrap-server "$B" --create --if-not-exists \
    --topic "$topic" --partitions "$partitions" --replication-factor 1 \
    --config cleanup.policy=delete --config "retention.ms=$retention_ms"
}

# 主 Topic：6 分区，7 天。
create "lab.ticket-events.v1" 6 604800000

# 每组 DLQ（14 天）与 replay（7 天），各 1 分区。
for group in stats activity; do
  create "lab.ticket-events.${group}.dlq.v1" 1 1209600000
  create "lab.ticket-events.${group}.replay.v1" 1 604800000
done

echo "--- topics ---"
"$KT" --bootstrap-server "$B" --list
echo "--- describe main ---"
"$KT" --bootstrap-server "$B" --describe --topic "lab.ticket-events.v1"
