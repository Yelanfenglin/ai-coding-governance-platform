<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import {
  cancelTicket,
  downloadArtifact,
  getTicket,
  listArtifacts,
  ticketEventsUrl,
  type Artifact,
  type TicketDetail,
  type TimelineEvent,
} from "./api";

const route = useRoute();
const router = useRouter();
const teamId = String(route.params.teamId ?? "");
const ticketId = String(route.params.ticketId ?? "");

const detail = ref<TicketDetail | null>(null);
const events = ref<TimelineEvent[]>([]);
const artifacts = ref<Artifact[]>([]);
const diffText = ref("");
const error = ref("");
const sseState = ref("连接中…");
const busy = ref(false);
let source: EventSource | null = null;

// EventSource 不会把命名事件交给 onmessage，按服务端可能发出的事件类型注册。
const EVENT_TYPES = [
  "ticket.created",
  "ticket.dispatched",
  "ticket.assignment_claimed",
  "ticket.completed",
  "ticket.cancelled",
  "ticket.cancel_requested",
  "ticket.prompt_purged",
  "ticket.transitioned",
  "ticket.failed",
  "daemon.event",
];

const diffArtifact = computed(
  () => artifacts.value.find((artifact) => artifact.kind === "diff") ?? null,
);

function appendEvent(event: TimelineEvent): void {
  if (events.value.some((row) => row.ticket_sequence === event.ticket_sequence)) return;
  events.value.push(event);
  events.value.sort((left, right) => left.ticket_sequence - right.ticket_sequence);
  void loadArtifacts();
}

function openStream(lastSequence: number): void {
  source?.close();
  source = new EventSource(ticketEventsUrl(teamId, ticketId, lastSequence));
  sseState.value = "已连接";
  for (const type of EVENT_TYPES) {
    source.addEventListener(type, (raw) => {
      try {
        appendEvent(JSON.parse((raw as MessageEvent).data) as TimelineEvent);
      } catch {
        /* 忽略坏帧 */
      }
    });
  }
  source.onerror = () => {
    sseState.value = "重连中…";
  };
  source.onopen = () => {
    sseState.value = "已连接";
  };
}

async function loadArtifacts(): Promise<void> {
  try {
    artifacts.value = (await listArtifacts(teamId, ticketId)).artifacts;
    const artifact = diffArtifact.value;
    if (artifact?.available && !diffText.value) {
      diffText.value = await downloadArtifact(teamId, artifact.id);
    }
  } catch {
    /* 工件列表失败不影响时间线 */
  }
}

async function load(): Promise<void> {
  detail.value = await getTicket(teamId, ticketId);
  events.value = [...detail.value.events];
  const last = events.value.at(-1)?.ticket_sequence ?? 0;
  await loadArtifacts();
  openStream(last);
}

async function onCancel(): Promise<void> {
  if (!window.confirm("确认取消该工单？")) return;
  busy.value = true;
  try {
    await cancelTicket(teamId, ticketId, "cancelled from control UI");
    detail.value = await getTicket(teamId, ticketId);
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  try {
    await load();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  }
});

onBeforeUnmount(() => {
  source?.close();
  source = null;
});
</script>

<template>
  <main class="control-ticket">
    <header>
      <button class="back" @click="router.push('/control/projects')">← 返回</button>
      <h1>工单详情</h1>
      <span v-if="detail" class="status">{{ detail.status }}</span>
      <span class="sse">SSE：{{ sseState }}</span>
      <button v-if="detail" class="cancel" :disabled="busy" @click="onCancel">取消工单</button>
    </header>

    <p v-if="error" class="error">{{ error }}</p>

    <section class="grid">
      <div class="card">
        <h2>事件时间线</h2>
        <ol>
          <li v-for="event in events" :key="event.ticket_sequence">
            <span class="seq">#{{ event.ticket_sequence }}</span>
            <strong>{{ event.type }}</strong>
            <time>{{ event.emitted_at }}</time>
          </li>
          <li v-if="!events.length" class="empty">暂无事件</li>
        </ol>
      </div>

      <div class="card">
        <h2>Diff</h2>
        <p v-if="!diffArtifact" class="empty">该工单还没有 Diff 工件</p>
        <p v-else-if="!diffArtifact.available" class="empty">
          工件元数据在，但内容暂不可用（设备未上传或已清理）
        </p>
        <pre v-else class="diff">{{ diffText || "加载中…" }}</pre>
      </div>
    </section>
  </main>
</template>

<style scoped>
.control-ticket {
  max-width: 1100px;
  margin: 32px auto;
  padding: 0 20px;
  font-family: system-ui, sans-serif;
}
header {
  display: flex;
  align-items: center;
  gap: 12px;
}
h1 {
  font-size: 20px;
  margin: 0;
}
.status {
  background: #f3f4f6;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
}
.sse {
  color: #888;
  font-size: 12px;
  margin-left: auto;
}
.back,
.cancel {
  border: 0;
  border-radius: 6px;
  padding: 6px 12px;
  cursor: pointer;
}
.back {
  background: #f3f4f6;
}
.cancel {
  background: #fef3f2;
  color: #b42318;
}
.grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 20px;
  margin-top: 20px;
}
.card {
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  padding: 16px;
}
ol {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
  max-height: 60vh;
  overflow: auto;
}
li {
  display: flex;
  gap: 8px;
  align-items: baseline;
}
.seq {
  color: #888;
  font-size: 12px;
  min-width: 36px;
}
time {
  margin-left: auto;
  color: #999;
  font-size: 11px;
}
.diff {
  background: #0d1117;
  color: #e6edf3;
  border-radius: 8px;
  padding: 12px;
  font-size: 12px;
  overflow: auto;
  max-height: 60vh;
  white-space: pre-wrap;
}
.empty {
  color: #999;
}
.error {
  color: #b42318;
}
</style>
