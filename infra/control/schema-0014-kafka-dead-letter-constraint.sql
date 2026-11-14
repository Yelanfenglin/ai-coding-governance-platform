-- K4 修复：同一 event_id 的多条死信（不同源 offset）必须能共存。
alter table control_lab.consumer_dead_letters
  drop constraint if exists consumer_dead_letters_consumer_id_event_id_key;
