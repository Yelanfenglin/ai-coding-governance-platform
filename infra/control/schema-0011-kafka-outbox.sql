-- K1：Kafka Outbox 认领索引（供 K2 Relay 使用）。
create index if not exists outbox_claim_pending_idx
  on control.outbox_events (destination, next_attempt_at)
  where state = 'pending';

create index if not exists outbox_claim_processing_idx
  on control.outbox_events (destination, locked_until)
  where state = 'processing';
