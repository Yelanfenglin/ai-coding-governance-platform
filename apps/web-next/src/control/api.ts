const configuredBase = import.meta.env.VITE_CONTROL_API_BASE_URL ?? "/api/control";
export const controlBase = configuredBase.replace(/\/$/, "");

export interface ControlUser {
  id: string;
  email: string;
  display_name: string;
}

export interface Team {
  id: string;
  slug: string;
  name: string;
  role: string;
}

export interface Project {
  id: string;
  slug: string;
  name: string;
  created_at?: string;
}

export interface TicketSummary {
  id: string;
  status: string;
  prompt_storage: string;
  prompt_hash: string;
  idempotency_key: string;
  created_at: string;
}

export interface TimelineEvent {
  ticket_sequence: number;
  type: string;
  payload: unknown;
  emitted_at: string;
  assignment_id?: string | null;
  source_sequence?: number | null;
}

export interface TicketDetail {
  id: string;
  project_id: string;
  conversation_id: string;
  status: string;
  prompt_storage: string;
  prompt_expires_at: string;
  prompt_purged_at: string | null;
  idempotency_key: string;
  created_at: string;
  updated_at: string;
  events: TimelineEvent[];
}

export interface Artifact {
  id: string;
  ticket_id: string | null;
  kind: string;
  sha256: string;
  size_bytes: number;
  state: string;
  created_at: string;
  available: boolean;
}

export class ControlApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly detail: unknown,
    message: string,
  ) {
    super(message);
  }
}

const CSRF_KEY = "control.csrf_token";
let csrfToken: string | null = sessionStorage.getItem(CSRF_KEY);

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
  if (token) sessionStorage.setItem(CSRF_KEY, token);
  else sessionStorage.removeItem(CSRF_KEY);
}

export function currentCsrfToken(): string | null {
  return csrfToken;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("content-type")) {
    headers.set("content-type", "application/json");
  }
  const method = (init.method ?? "GET").toUpperCase();
  if (csrfToken && method !== "GET" && method !== "HEAD") {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const response = await fetch(`${controlBase}${path}`, {
    ...init,
    headers,
    credentials: "include",
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new ControlApiError(
      response.status,
      payload,
      `请求失败（${response.status}）`,
    );
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export async function login(email: string, password: string): Promise<ControlUser> {
  const result = await request<{ user: ControlUser; csrf_token: string }>(
    "/api/v1/auth/login",
    { method: "POST", body: JSON.stringify({ email, password }) },
  );
  setCsrfToken(result.csrf_token);
  return result.user;
}

export async function logout(): Promise<void> {
  await request("/api/v1/auth/logout", { method: "POST" });
  setCsrfToken(null);
}

export function me(): Promise<{ user: ControlUser; teams: Team[] }> {
  return request("/api/v1/auth/me");
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

export function listProjects(teamId: string): Promise<{ projects: Project[] }> {
  return request(`/api/v1/teams/${teamId}/projects`);
}

export function createProject(
  teamId: string,
  slug: string,
  name: string,
): Promise<Project> {
  return request(`/api/v1/teams/${teamId}/projects`, {
    method: "POST",
    body: JSON.stringify({ slug, name }),
  });
}

export function listTickets(
  teamId: string,
  projectId: string,
): Promise<{ tickets: TicketSummary[] }> {
  return request(`/api/v1/teams/${teamId}/projects/${projectId}/tickets`);
}

export interface CreateTicketInput {
  conversationId?: string;
  title?: string;
  prompt: string;
}

export async function createTicket(
  teamId: string,
  projectId: string,
  input: CreateTicketInput,
): Promise<{ id: string; idempotent?: boolean }> {
  let conversationId = input.conversationId;
  if (!conversationId) {
    const conversation = await request<{ id: string }>(
      `/api/v1/teams/${teamId}/projects/${projectId}/conversations`,
      {
        method: "POST",
        body: JSON.stringify({ title: input.title || "UI conversation" }),
      },
    );
    conversationId = conversation.id;
  }
  const requestHash = await sha256Hex(input.prompt);
  return request(`/api/v1/teams/${teamId}/projects/${projectId}/tickets`, {
    method: "POST",
    body: JSON.stringify({
      conversation_id: conversationId,
      idempotency_key: crypto.randomUUID(),
      request_hash: requestHash,
      policy_version: "a0a-ui-1",
      mode: "inline",
      prompt: input.prompt,
    }),
  });
}

export function getTicket(teamId: string, ticketId: string): Promise<TicketDetail> {
  return request(`/api/v1/teams/${teamId}/tickets/${ticketId}`);
}

export function listArtifacts(
  teamId: string,
  ticketId: string,
): Promise<{ artifacts: Artifact[] }> {
  return request(`/api/v1/teams/${teamId}/artifacts?ticket_id=${ticketId}`);
}

export async function downloadArtifact(teamId: string, artifactId: string): Promise<string> {
  const response = await fetch(
    `${controlBase}/api/v1/teams/${teamId}/artifacts/${artifactId}`,
    { credentials: "include" },
  );
  if (!response.ok) {
    throw new ControlApiError(response.status, null, `工件下载失败（${response.status}）`);
  }
  return response.text();
}

export function cancelTicket(
  teamId: string,
  ticketId: string,
  reason: string,
): Promise<{ delivered?: boolean }> {
  return request(`/api/v1/teams/${teamId}/tickets/${ticketId}/cancel`, {
    method: "POST",
    body: JSON.stringify({ reason }),
  });
}

export function ticketEventsUrl(teamId: string, ticketId: string, lastEventId?: number): string {
  const query = lastEventId && lastEventId > 0 ? `?last_event_id=${lastEventId}` : "";
  return `${controlBase}/api/v1/teams/${teamId}/tickets/${ticketId}/events${query}`;
}

export interface DeviceItem {
  id: string;
  machine_label: string;
  status: string;
  last_seen_at: string | null;
  granted_at: string | null;
}

export interface TeamApproval {
  id: string;
  ticket_id: string;
  action: string;
  reason: string | null;
  status: string;
  requested_by: string;
  decided_at: string | null;
  created_at: string;
}

export interface AuditEvent {
  action: string;
  resource_type: string;
  resource_id: string;
  result: string;
  metadata: unknown;
  created_at: string;
}

export function listDevices(teamId: string): Promise<{ devices: DeviceItem[] }> {
  return request(`/api/v1/teams/${teamId}/devices`);
}

export function listTeamApprovals(
  teamId: string,
  status?: string,
): Promise<{ approvals: TeamApproval[] }> {
  const query = status ? `?status=${status}` : "";
  return request(`/api/v1/teams/${teamId}/approvals${query}`);
}

export function decideApproval(
  teamId: string,
  approvalId: string,
  decision: "approved" | "rejected",
): Promise<{ id: string; status: string }> {
  return request(`/api/v1/teams/${teamId}/approvals/${approvalId}/decide`, {
    method: "POST",
    body: JSON.stringify({ decision }),
  });
}

export function listTeamAudit(teamId: string): Promise<{ events: AuditEvent[] }> {
  return request(`/api/v1/teams/${teamId}/audit?limit=100`);
}
export interface TeamUsage {
  tickets: number;
  queued: number;
  active_tickets: number;
  running: number;
  pending_approvals: number;
  devices: number;
  artifacts: number;
}

export function getTeamUsage(teamId: string): Promise<TeamUsage> {
  return request(`/api/v1/teams/${teamId}/usage`);
}