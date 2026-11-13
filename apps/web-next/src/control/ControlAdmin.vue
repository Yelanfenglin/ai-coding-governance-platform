<script setup lang="ts">
import { onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import {
  decideApproval,
  getTeamUsage,
  listDevices,
  listTeamApprovals,
  listTeamAudit,
  me,
  type AuditEvent,
  type DeviceItem,
  type TeamApproval,
  type TeamUsage,
} from "./api";

const router = useRouter();
const teamId = ref("");
const teamName = ref("");
const devices = ref<DeviceItem[]>([]);
const approvals = ref<TeamApproval[]>([]);
const events = ref<AuditEvent[]>([]);
const usage = ref<TeamUsage | null>(null);
const error = ref("");
const busy = ref(false);

async function load(): Promise<void> {
  if (!teamId.value) return;
  const [deviceResult, approvalResult, auditResult] = await Promise.all([
    listDevices(teamId.value),
    listTeamApprovals(teamId.value),
    listTeamAudit(teamId.value),
  ]);
  devices.value = deviceResult.devices;
  approvals.value = approvalResult.approvals;
  events.value = auditResult.events;
  usage.value = await getTeamUsage(teamId.value);
}

async function decide(item: TeamApproval, decision: "approved" | "rejected"): Promise<void> {
  busy.value = true;
  error.value = "";
  try {
    await decideApproval(teamId.value, item.id, decision);
    await load();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}

onMounted(async () => {
  try {
    const identity = await me();
    teamId.value = identity.teams[0]?.id ?? "";
    teamName.value = identity.teams[0]?.name ?? "";
    await load();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  }
});
</script>

<template>
  <main class="control-admin">
    <header>
      <button class="back" @click="router.push('/control/projects')">← 返回</button>
      <h1>管理台</h1>
      <span class="team">{{ teamName }}</span>
      <button class="refresh" :disabled="busy" @click="load">刷新</button>
    </header>
    <p v-if="error" class="error">{{ error }}</p>

    <section class="grid">
      <div class="card">
        <h2>设备</h2>
        <ul>
          <li v-for="device in devices" :key="device.id">
            <strong>{{ device.machine_label }}</strong>
            <span class="muted">{{ device.status }}</span>
            <time>{{ device.last_seen_at ?? "从未连接" }}</time>
          </li>
          <li v-if="!devices.length" class="empty">暂无已授权设备</li>
        </ul>
      </div>

      <div class="card">
        <h2>审批</h2>
        <ul>
          <li v-for="item in approvals" :key="item.id">
            <strong>{{ item.action }}</strong>
            <span class="muted">{{ item.status }}</span>
            <span class="ticket">{{ item.ticket_id.slice(0, 8) }}</span>
            <template v-if="item.status === 'pending'">
              <button class="ok" :disabled="busy" @click="decide(item, 'approved')">批准</button>
              <button class="reject" :disabled="busy" @click="decide(item, 'rejected')">驳回</button>
            </template>
          </li>
          <li v-if="!approvals.length" class="empty">暂无审批</li>
        </ul>
      </div>
      <div class="card">
        <h2>用量</h2>
        <dl v-if="usage" class="usage">
          <div><dt>工单</dt><dd>{{ usage.tickets }}</dd></div>
          <div><dt>排队</dt><dd>{{ usage.queued }}</dd></div>
          <div><dt>进行中</dt><dd>{{ usage.running }}</dd></div>
          <div><dt>待审批</dt><dd>{{ usage.pending_approvals }}</dd></div>
          <div><dt>设备</dt><dd>{{ usage.devices }}</dd></div>
          <div><dt>工件</dt><dd>{{ usage.artifacts }}</dd></div>
        </dl>
        <p v-else class="empty">加载中…</p>
      </div>
    </section>

    <section class="card audit">
      <h2>审计</h2>
      <ol>
        <li v-for="(event, index) in events" :key="`${event.created_at}-${index}`">
          <strong>{{ event.action }}</strong>
          <span class="muted">{{ event.resource_type }} {{ event.resource_id.slice(0, 8) }}</span>
          <span class="muted">{{ event.result }}</span>
          <time>{{ event.created_at }}</time>
        </li>
        <li v-if="!events.length" class="empty">暂无审计记录</li>
      </ol>
    </section>
  </main>
</template>

<style scoped>
.control-admin {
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
.team {
  background: #f3f4f6;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
}
.refresh {
  margin-left: auto;
  border: 0;
  border-radius: 6px;
  padding: 6px 14px;
  background: #1f6feb;
  color: #fff;
  cursor: pointer;
}
.back {
  border: 0;
  border-radius: 6px;
  padding: 6px 12px;
  background: #f3f4f6;
  cursor: pointer;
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
.audit {
  margin-top: 20px;
}
ul,
ol {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 8px;
  max-height: 40vh;
  overflow: auto;
}
li {
  display: flex;
  gap: 8px;
  align-items: baseline;
}
.muted {
  color: #888;
  font-size: 12px;
}
.ticket {
  color: #888;
  font-size: 12px;
}
time {
  margin-left: auto;
  color: #999;
  font-size: 11px;
}
.empty {
  color: #999;
}
.ok,
.reject {
  border: 0;
  border-radius: 6px;
  padding: 2px 8px;
  cursor: pointer;
  font-size: 12px;
}
.ok {
  background: #ecfdf3;
  color: #067647;
}
.reject {
  background: #fef3f2;
  color: #b42318;
}
.error {
  color: #b42318;
}
.usage {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
  margin: 0;
}
.usage div {
  background: #f9fafb;
  border-radius: 8px;
  padding: 8px;
}
.usage dt {
  color: #888;
  font-size: 12px;
}
.usage dd {
  margin: 4px 0 0;
  font-size: 20px;
  font-weight: 600;
}
</style>
