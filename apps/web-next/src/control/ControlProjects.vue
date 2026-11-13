<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRouter } from "vue-router";
import {
  createProject,
  createTicket,
  listProjects,
  listTickets,
  me,
  type Project,
  type Team,
  type TicketSummary,
} from "./api";

const router = useRouter();
const teams = ref<Team[]>([]);
const activeTeamId = ref("");
const projects = ref<Project[]>([]);
const activeProjectId = ref("");
const tickets = ref<TicketSummary[]>([]);
const newSlug = ref("");
const newName = ref("");
const prompt = ref("");
const error = ref("");
const busy = ref(false);

const activeTeam = computed(() => teams.value.find((team) => team.id === activeTeamId.value));
const activeProject = computed(() =>
  projects.value.find((project) => project.id === activeProjectId.value),
);

async function loadProjects(): Promise<void> {
  if (!activeTeamId.value) return;
  const result = await listProjects(activeTeamId.value);
  projects.value = result.projects;
  activeProjectId.value = result.projects[0]?.id ?? "";
  await loadTickets();
}

async function loadTickets(): Promise<void> {
  if (!activeTeamId.value || !activeProjectId.value) {
    tickets.value = [];
    return;
  }
  tickets.value = (await listTickets(activeTeamId.value, activeProjectId.value)).tickets;
}

async function onProjectChange(): Promise<void> {
  await loadTickets();
}

async function onCreateProject(): Promise<void> {
  busy.value = true;
  error.value = "";
  try {
    await createProject(activeTeamId.value, newSlug.value.trim(), newName.value.trim());
    newSlug.value = "";
    newName.value = "";
    await loadProjects();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}

async function onCreateTicket(): Promise<void> {
  if (!activeProjectId.value) return;
  busy.value = true;
  error.value = "";
  try {
    const ticket = await createTicket(activeTeamId.value, activeProjectId.value, {
      prompt: prompt.value,
      title: activeProject.value ? `${activeProject.value.name} UI` : "UI conversation",
    });
    prompt.value = "";
    await loadTickets();
    await router.push(`/control/tickets/${activeTeamId.value}/${ticket.id}`);
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  } finally {
    busy.value = false;
  }
}

function openTicket(ticket: TicketSummary): void {
  void router.push(`/control/tickets/${activeTeamId.value}/${ticket.id}`);
}

onMounted(async () => {
  try {
    const identity = await me();
    teams.value = identity.teams;
    activeTeamId.value = identity.teams[0]?.id ?? "";
    await loadProjects();
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc);
  }
});
</script>

<template>
  <main class="control-projects">
    <header>
      <h1>项目与工单</h1>
      <p v-if="activeTeam" class="hint">当前团队：{{ activeTeam.name }}（{{ activeTeam.role }}） · <router-link to="/control/admin">管理台</router-link></p>
    </header>

    <p v-if="error" class="error">{{ error }}</p>

    <section class="grid">
      <div class="card">
        <h2>项目</h2>
        <ul>
          <li
            v-for="project in projects"
            :key="project.id"
            :class="{ active: project.id === activeProjectId }"
            @click="activeProjectId = project.id; onProjectChange()"
          >
            <strong>{{ project.name }}</strong>
            <span class="slug">{{ project.slug }}</span>
          </li>
          <li v-if="!projects.length" class="empty">还没有项目</li>
        </ul>
        <form @submit.prevent="onCreateProject">
          <input v-model="newSlug" placeholder="slug（小写字母/数字/-）" required />
          <input v-model="newName" placeholder="项目名称" required />
          <button type="submit" :disabled="busy">新建项目</button>
        </form>
      </div>

      <div class="card">
        <h2>工单</h2>
        <ul>
          <li v-for="ticket in tickets" :key="ticket.id" @click="openTicket(ticket)">
            <code>{{ ticket.id.slice(0, 8) }}</code>
            <span class="status">{{ ticket.status }}</span>
            <time>{{ ticket.created_at }}</time>
          </li>
          <li v-if="!tickets.length" class="empty">该还没有工单</li>
        </ul>
        <form @submit.prevent="onCreateTicket">
          <textarea v-model="prompt" rows="4" placeholder="工单 Prompt" required />
          <button type="submit" :disabled="busy || !activeProjectId">新建工单</button>
        </form>
      </div>
    </section>
  </main>
</template>

<style scoped>
.control-projects {
  max-width: 960px;
  margin: 40px auto;
  padding: 0 20px;
  font-family: system-ui, sans-serif;
}
.hint {
  color: #666;
  font-size: 13px;
}
.grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 20px;
}
.card {
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  padding: 16px;
}
ul {
  list-style: none;
  margin: 0 0 12px;
  padding: 0;
}
li {
  display: flex;
  gap: 8px;
  align-items: center;
  padding: 8px;
  border-radius: 6px;
  cursor: pointer;
}
li:hover,
li.active {
  background: #eef4ff;
}
.slug,
time {
  color: #888;
  font-size: 12px;
}
.status {
  margin-left: auto;
  font-size: 12px;
  background: #f3f4f6;
  padding: 2px 8px;
  border-radius: 999px;
}
.empty {
  color: #999;
  cursor: default;
}
form {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
input,
textarea {
  padding: 8px;
  border: 1px solid #ccc;
  border-radius: 6px;
  flex: 1 1 140px;
}
textarea {
  flex-basis: 100%;
}
button {
  padding: 8px 14px;
  border: 0;
  border-radius: 6px;
  background: #1f6feb;
  color: #fff;
  cursor: pointer;
}
button:disabled {
  opacity: 0.5;
}
.error {
  color: #b42318;
}
</style>
