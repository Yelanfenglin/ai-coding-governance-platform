import { objectValue, readableOutput, toolLabel, verificationLabel } from "../utils/presentation";
import type { TimelineEvent } from "./api";

type Outcome = "passed" | "failed" | "unverified";

interface CheckRun {
  label: string;
  outcome: Outcome;
  exitCode?: number;
  output: string;
}

interface EventDetails {
  label: string;
  step?: number;
  status?: string;
  outcome?: Outcome;
  output?: string;
  checks?: CheckRun[];
}

const incrementalEvents = new Set(["AssistantTextDelta", "AssistantReasoningDelta"]);

export function runtimeEventType(event: TimelineEvent): string | undefined {
  if (event.type !== "daemon.event") return undefined;
  const { type } = objectValue(event.payload);
  return typeof type === "string" ? type : undefined;
}

function checkRun(run: Record<string, unknown>): CheckRun {
  return {
    label: run.phase === "delivery" ? "最终交付检查" : "开发过程检查",
    outcome: run.passed === true ? "passed" : run.passed === false ? "failed" : "unverified",
    exitCode: typeof run.exit_code === "number" ? run.exit_code : undefined,
    output: [run.error, run.source_error, run.output]
      .filter((value): value is string => typeof value === "string" && value.length > 0)
      .join("\n"),
  };
}

export function ticketEventDetails(event: TimelineEvent): EventDetails | null {
  const kind = runtimeEventType(event) ?? event.type;
  if (incrementalEvents.has(kind)) return null;
  const payload = objectValue(event.payload);
  const step = typeof payload.step === "number" ? payload.step : undefined;

  if (kind === "ToolStarted" || kind === "ToolFinished") {
    const { name } = objectValue(payload.call);
    if (typeof name !== "string") return { label: kind, step };
    const label = toolLabel(name);
    if (kind === "ToolStarted") return { label, step, status: "开始" };

    const result = objectValue(payload.result);
    const content = typeof result.content === "string" ? result.content : "";
    if (name === "verify_project") {
      const check = objectValue(content);
      if (typeof check.passed === "boolean") {
        const run = checkRun(check);
        return { label, step, outcome: run.outcome, status: check.passed ? "通过" : "失败", checks: [run] };
      }
    }
    const outcome = result.is_error === true ? "failed" : result.is_error === false ? "passed" : undefined;
    return {
      label, step, outcome,
      status: outcome === "failed" ? "失败" : outcome === "passed" ? "已返回" : undefined,
      output: readableOutput(content),
    };
  }

  if (kind === "TaskFinished") {
    const response = objectValue(payload.response);
    const verification = objectValue(response.verification);
    const { status, runs } = verification;
    const outcome = status === "passed" || status === "failed" ? status : "unverified";
    return {
      label: "设备执行结束", outcome,
      status: typeof status === "string" ? verificationLabel(outcome) : "未记录宿主验收",
      checks: Array.isArray(runs) ? runs.map((run) => checkRun(objectValue(run))) : [],
      output: typeof response.error === "string" ? response.error : undefined,
    };
  }

  if (kind === "ticket.failed") {
    const { problems } = objectValue(payload.summary);
    return {
      label: kind,
      output: Array.isArray(problems) ? problems.filter((value) => typeof value === "string").join("\n") : undefined,
    };
  }

  if (kind === "RunError" && typeof payload.error === "string") {
    return { label: "运行错误", outcome: "failed", status: "失败", output: payload.error };
  }

  return { label: kind, step };
}
