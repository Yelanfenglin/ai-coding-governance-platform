import { describe, expect, it } from "vitest";
import type { TimelineEvent } from "./api";
import { ticketEventDetails } from "./ticket-timeline";

function daemonEvent(type: string, payload: Record<string, unknown> = {}): TimelineEvent {
  return {
    ticket_sequence: 1,
    type: "daemon.event",
    payload: { type, ...payload },
    emitted_at: "2026-11-26T08:00:00Z",
  };
}

describe("ticket timeline details", () => {
  it("shows a failed host check on the step that produced it", () => {
    const row = ticketEventDetails(daemonEvent("ToolFinished", {
      step: 1,
      call: { name: "verify_project" },
      result: { is_error: true, content: JSON.stringify({
        phase: "development", passed: false, exit_code: 1, output: "AssertionError",
      }) },
    }));
    expect(row).toMatchObject({ step: 1, outcome: "failed", checks: [{
      outcome: "failed", exitCode: 1, output: "AssertionError",
    }] });
  });

  it("shows the actual delivery check and keeps earlier failures available", () => {
    const row = ticketEventDetails(daemonEvent("TaskFinished", { response: {
      answer: "No checks were run.",
      verification: { status: "passed", runs: [
        { phase: "development", passed: false },
        { phase: "delivery", passed: true, exit_code: 0, output: "OK" },
      ] },
    } }));
    expect(row).toMatchObject({ outcome: "passed", checks: [
      { label: "开发过程检查", outcome: "failed" },
      { label: "最终交付检查", outcome: "passed", exitCode: 0, output: "OK" },
    ] });
  });

  it("keeps old completion events distinct from a passed check and omits text deltas", () => {
    expect(ticketEventDetails(daemonEvent("TaskFinished", { status: "finished" })))
      .toMatchObject({ status: "未记录宿主验收", outcome: "unverified" });
    expect(ticketEventDetails(daemonEvent("AssistantTextDelta"))).toBeNull();
    expect(ticketEventDetails(daemonEvent("AssistantReasoningDelta"))).toBeNull();
  });
});
