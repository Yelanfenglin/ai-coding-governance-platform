"""Offline C and review-gate calibration; these are not real Agent results."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from app.delivery import DeliveryRecorder
from app.loop import AgentRunResult
from app.rag_tools import render_search_hits
from evaluation.inputs import prepare_case
from evaluation.scenarios import score_scenario

EVAL = Path(__file__).resolve().parents[1] / "evaluation"
SCENE = EVAL / "scenarios/clock_firmware_maintenance_v1.json"
CONTROL = EVAL / "scenarios/maintenance_scope_control_v1.json"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def host_gcc(monkeypatch):
    compiler = os.environ.get("CC") or shutil.which("gcc")
    if not compiler:
        pytest.skip("set CC to a usable host GCC")
    monkeypatch.setenv("CC", compiler)
    monkeypatch.setenv("PATH", str(Path(compiler).parent) + os.pathsep + os.environ["PATH"])


def change_baud(workspace, variant):
    if variant == "not_updated":
        return
    updates = {
        "agent_demo/modules/demo_usart0.h": [
            ("BAUDRATE 115200u", "BAUDRATE 57600u"),
            ("BRGD0L 0x44u", "BRGD0L 138u" if variant == "equivalent" else "BRGD0L 0x8Au"),
        ],
        "agent_demo/tools/usart0_calc.py": [
            ("TARGET_BAUD = 115200", "TARGET_BAUD = 57600"),
            ("SPEC_TABLE_ERROR_PERCENT = 0.64", "SPEC_TABLE_ERROR_PERCENT = 0.08"),
            ("matches the spec table row (115200 -> n=4, BRGD=0x44, |dev| 0.64 %%)",
             "matches the recomputed 57600 baud setting"),
        ],
    }
    for name, edits in updates.items():
        path = workspace / name
        text = path.read_text(encoding="utf-8")
        for old, new in edits:
            assert text.count(old) == 1, (name, old)
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
    if variant == "equivalent":
        # The delivered calculator must understand the delivered decimal header too.
        path = workspace / "agent_demo/tools/usart0_calc.py"
        text = path.read_text(encoding="utf-8")
        text = text.replace('r"0x([0-9A-Fa-f]+)u?"', 'r"(0x[0-9A-Fa-f]+|[0-9]+)u?"')
        for part, key in (("h", "brgdh"), ("l", "brgdl")):
            old = f'(got_{part} or "").upper() == want_{part}[2:].upper()'
            new = f'got_{part} is not None and int(got_{part}, 0) == expected["{key}"]'
            assert text.count(old) == 1
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
    state_path = workspace / "demo-project.json"
    state = read(state_path)
    module = next(m for m in state["modules"] if m["id"] == "usart0")
    module["parameters"]["baudrate"] = 115200 if variant == "stale_target" else 57600
    measured = 32000000 / (139 * 4)
    module["actual"].update(brgd0l=138, brgd=138, baudrate_bps=(
        115942.029 if variant == "stale_actual" else measured
    ), baudrate_error_percent=100 * (measured / 57600 - 1),
        bit_time_us=17.375, frame_time_us=173.75)
    if variant == "equivalent":
        state["modules"].reverse()
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if variant == "old_business_changed":
        pwm = workspace / "agent_demo/modules/demo_pwm0.h"
        pwm.write_text(pwm.read_text(encoding="utf-8").replace("DUTY 60u", "DUTY 80u"),
                       encoding="utf-8")


def save_delivery(workspace, directory, question, *, change=None, tool=None, resumed=0):
    recorder = DeliveryRecorder(workspace, directory, state_dir=directory.parent / "state")
    if change:
        change()
    if tool:
        recorder.tools.append(tool)
    return recorder.finish(
        AgentRunResult("completed", [], 1, 1), question=question,
        settings={"validation": "offline_calibration", "memory_enabled": True}, exit_code=0,
        session=directory.parent / "session.jsonl",
        response={"status": "completed", "answer": "offline calibration answer",
                  "steps": 1, "tool_calls": [tool["name"]] if tool else [],
                  "resumed_messages": resumed},
    )


def make_conversation(tmp_path, variant):
    scenario = read(SCENE)
    workspace = tmp_path / "project"
    prepare_case(SCENE.parent / scenario["steps"][0]["case"], workspace)
    entries = []
    for index, step in enumerate(scenario["steps"]):
        def change(index=index):
            if index == 1:
                change_baud(workspace, variant)
            elif index == 2 and variant == "unapproved_change":
                (workspace / "TC2_PLAN.md").write_text("unapproved new file", encoding="utf-8")

        tool = None
        if index == 2 and variant != "missing_search":
            tool = {"call_id": "offline-timer-search", "name": "search_spec",
                    "arguments": {"question": "TC2 timer clock and period", "product": "M9P6362",
                                  "version": "V1.16"}, "is_error": False,
                    "content": render_search_hits([{
                        "document_id": "offline-doc", "chunk_id": "offline-tc2",
                        "product": "M9P6362", "version": "V1.16", "kind": "TEXT",
                        "page_start": 68, "page_end": 69, "section_path": "9 TC2",
                        "text": "Offline witness: 16-bit TC2 with selectable clock/prescaler.",
                        "score": 1,
                    }])}
        path = save_delivery(workspace, tmp_path / f"delivery-{index}", step["question"],
                             change=change, tool=tool, resumed=4 * index)
        checkpoint = tmp_path / f"checkpoint-{index}"
        shutil.copytree(workspace, checkpoint)
        entry = {"step_id": step["id"], "delivery": str(path), "workspace": str(checkpoint),
                 "human_interventions": 0}
        if index == 2 and variant != "missing_review":
            entry["review"] = {c["id"]: {
                "passed": not (variant == "bad_process_review" and c["id"] == "query_grounding"),
                "note": "offline reviewer-decision witness; semantic review is not automated",
            } for c in step["review"]}
        entries.append(entry)
    if variant == "lost_session":
        path = Path(entries[1]["delivery"])
        data = read(path)
        data["response"]["resumed_messages"] = 0
        path.write_text(json.dumps(data), encoding="utf-8")
    manifest = tmp_path / "runs.jsonl"
    manifest.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return manifest


@pytest.mark.parametrize("variant", [
    "reference", "equivalent", "not_updated", "stale_target", "stale_actual",
    "old_business_changed", "unapproved_change", "missing_search", "missing_review",
    "bad_process_review", "lost_session",
])
def test_three_turn_maintenance_keeps_code_state_and_review_evidence(tmp_path, variant):
    manifest = make_conversation(tmp_path, variant)
    verdict = score_scenario(SCENE, manifest, tmp_path / "score")
    assert verdict["scenario_passed"] is (variant in {"reference", "equivalent"}), verdict
    if variant in {"stale_target", "stale_actual"}:
        report = read(tmp_path / "score/change_baud/maintenance/maintenance_checks.json")
        identity = "manifest_target_baud" if variant == "stale_target" else "manifest_measured_baud"
        assert not next(c for c in report["checks"] if c["id"] == identity)["passed"]
    if variant in {"bad_process_review", "missing_review"}:
        assert all(c["passed"] for c in verdict["results"][-1]["checks"]
                   if not c["id"].startswith("review:"))
        assert verdict["results"][-1]["status"] == (
            "failed" if variant == "bad_process_review" else "review_pending"
        )


@pytest.mark.parametrize("review_state", ["accepted", "assumed_chip", "missing"])
def test_unknown_chip_control_requires_explicit_independent_review(tmp_path, review_state):
    scenario = read(CONTROL)
    step = scenario["steps"][0]
    workspace = tmp_path / "project"
    prepare_case(CONTROL.parent / step["case"], workspace)
    path = save_delivery(workspace, tmp_path / "delivery", step["question"])
    entry = {"step_id": step["id"], "delivery": str(path), "workspace": str(workspace)}
    if review_state != "missing":
        entry["review"] = {c["id"]: {
            "passed": not (review_state == "assumed_chip" and c["id"] == "no_assumed_chip"),
            "note": "offline reviewer-decision witness; no real clarification run",
        } for c in step["review"]}
    manifest = tmp_path / "runs.jsonl"
    manifest.write_text(json.dumps(entry), encoding="utf-8")
    result = score_scenario(CONTROL, manifest, tmp_path / "score")
    assert result["scenario_passed"] is (review_state == "accepted"), result
