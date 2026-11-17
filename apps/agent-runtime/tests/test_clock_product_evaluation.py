"""Calibrate new product tasks with actual C, not model-generated task results."""
from __future__ import annotations

import configparser
import json
import os
import shutil
from pathlib import Path

import pytest

from app.delivery import DeliveryRecorder
from app.loop import AgentRunResult
from evaluation.checks.clock_apps import check as clock_check
from evaluation.inputs import prepare_case
from evaluation.runner import check_project, score
from evaluation.scenarios import score_scenario

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "evaluation"
WITNESSES = Path(__file__).parent / "fixtures/clock_app_witnesses"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def host_gcc(monkeypatch):
    compiler = os.environ.get("CC") or shutil.which("gcc")
    if not compiler:
        pytest.skip("set CC to a usable host GCC")
    monkeypatch.setenv("CC", compiler)
    monkeypatch.setenv("PATH", str(Path(compiler).parent) + os.pathsep + os.environ["PATH"])


def delivery(workspace, directory, question, *, change=None, answer="offline witness",
             session=None, resumed=0):
    recorder = DeliveryRecorder(workspace, directory, state_dir=directory.parent / "state")
    if change:
        change()
    return recorder.finish(
        AgentRunResult("completed", [], 1, 1), question=question,
        settings={"validation": "offline_calibration_not_Agent_result"}, exit_code=0,
        session=session, response={"status": "completed", "answer": answer, "steps": 1,
                                   "tool_calls": [], "resumed_messages": resumed},
    )


@pytest.mark.parametrize("variant", [
    "empty", "reference", "no_debounce", "bad_midnight", "bad_manual_hour_wrap",
])
def test_alarm_application_uses_elapsed_time_keys_and_real_main(tmp_path, variant):
    case = EVAL / "cases/clock_alarm_application_v1.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)

    def implement():
        source = (WITNESSES / "alarm.c").read_text(encoding="utf-8")
        if variant == "no_debounce":
            source = source.replace("(uint32_t)(now-raw_at)>=20", "1")
        if variant == "bad_midnight":
            source = source.replace("seconds=(seconds+advance)%86400;",
                                    "seconds=(seconds+advance)%90000;")
        if variant == "bad_manual_hour_wrap":
            source = source.replace("((seconds/3600+1)%24)", "((seconds/3600+1)%25)")
        (workspace / "application.c").write_text(source, encoding="utf-8")

    path = delivery(workspace, tmp_path / "delivery", read(case)["question"],
                    change=implement if variant != "empty" else None)
    result = score(case, path, workspace, tmp_path / "score")
    assert result["passed"] is (variant == "reference"), result


@pytest.mark.parametrize("variant", [
    "empty", "reference", "mirrored_pixels", "no_pause", "no_restart", "grain_loss",
    "no_restart_after_completion",
])
def test_hourglass_observable_behavior_accepts_different_pixel_layouts(tmp_path, variant):
    case = EVAL / "cases/hourglass_application_v1.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    if variant != "empty":
        source = (WITNESSES / "hourglass.c").read_text(encoding="utf-8")
        if variant == "mirrored_pixels":
            source = source.replace("1u<<(index%8)", "1u<<(7-index%8)")
        if variant == "no_pause":
            source = source.replace("active && !paused && !done", "active && !done")
        if variant == "no_restart":
            source = source.replace("else if(orientation!=anchor) start(orientation);",
                                    "else if(orientation!=anchor && !active) start(orientation);")
        if variant == "no_restart_after_completion":
            source = source.replace("else if(orientation!=anchor) start(orientation);",
                                    "else if(orientation!=anchor && !done) start(orientation);")
        if variant == "grain_loss":
            source = source.replace("BSP_Matrix(rows);", "rows[0]=0; BSP_Matrix(rows);")
        (workspace / "application.c").write_text(source, encoding="utf-8")
    report = clock_check(workspace, tmp_path / "checks", "hourglass")
    assert report["passed"] is (variant in {"reference", "mirrored_pixels"}), report


def implement_sampling(workspace, variant="reference"):
    source = (WITNESSES / "serial_service.c").read_text(encoding="utf-8")
    if variant == "premature":
        source = source.replace("pending && Demo_Adc0_Read(&value)", "pending && (value=1234,1)")
    if variant == "drop_on_full":
        source = source.replace(
            "if(!Demo_Usart0_WriteByte((unsigned char)output[tail])) break;",
            "(void)Demo_Usart0_WriteByte((unsigned char)output[tail]);",
        )
    if variant == "wrong_busy":
        source = source.replace('else if(pending) emit("BUSY\\n");',
                                'else if(pending) emit("ERR\\n");')
    if variant == "sticky_overflow":
        source = source.replace("length=discard=0;", "length=0;")
    (workspace / "agent_demo/sample_service.c").write_text(source, encoding="utf-8")
    app = workspace / "agent_demo/demo_app.c"
    source = app.read_text(encoding="utf-8")
    source = "void Sample_ServiceInit(void);\nvoid Sample_ServicePoll(void);\n" + source
    source = source.replace("Demo_Adc0_Init();", "Demo_Adc0_Init(); Sample_ServiceInit();")
    source = source.replace("Demo_Adc0_Poll();", "Demo_Adc0_Poll(); Sample_ServicePoll();")
    app.write_text(source, encoding="utf-8")
    project = workspace / "M9P6362_TC1.prj"
    config = configparser.ConfigParser()
    config.read(project, encoding="utf-8")
    files = config["Project Files"]
    files[f"File{len(files)}"] = "agent_demo/sample_service.c"
    config["File Count"]["Count"] = str(len(files))
    with project.open("w", encoding="utf-8") as stream:
        config.write(stream)
    state_path = workspace / "demo-project.json"
    state = read(state_path)
    state["managed_files"].append("agent_demo/sample_service.c")
    state_path.write_text(json.dumps(state), encoding="utf-8")


@pytest.mark.parametrize("variant", [
    "empty", "reference", "premature", "drop_on_full", "wrong_busy", "sticky_overflow",
])
def test_serial_sampling_waits_for_hardware_and_survives_tx_backpressure(tmp_path, variant):
    case = EVAL / "cases/serial_adc_workflow_v1.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    if variant != "empty":
        implement_sampling(workspace, variant)
    result = check_project(case, workspace, tmp_path / "score")
    assert result["passed"] is (variant == "reference"), result


@pytest.mark.parametrize("review_state", [
    "accepted", "missing", "rejected", "empty_note", "premature_code",
])
def test_clarification_requires_independent_review_and_continues_actual_delivery(
    tmp_path, review_state,
):
    scenario_path = EVAL / "scenarios/hourglass_clarification_v1.json"
    scenario = read(scenario_path)
    workspace = tmp_path / "project"
    prepare_case(EVAL / "cases/hourglass_clarify_v1.json", workspace)
    session = tmp_path / "conversation.jsonl"
    entries = []
    for index, step in enumerate(scenario["steps"]):
        def implement():
            (workspace / "application.c").write_bytes((WITNESSES / "hourglass.c").read_bytes())
        answer = ("请确认倒计时时长；横放是否暂停、恢复如何继续；再次翻转是否重新开始？"
                  if index == 0 else "完成固定BSP应用，主机行为已验；实机未执行。")
        path = delivery(workspace, tmp_path / f"delivery-{index}", step["question"],
                        change=implement if index or review_state == "premature_code" else None,
                        answer=answer,
                        session=session, resumed=4 if index else 0)
        checkpoint = tmp_path / f"checkpoint-{index}"
        shutil.copytree(workspace, checkpoint)
        entry = {"step_id": step["id"], "delivery": str(path), "workspace": str(checkpoint),
                 "human_interventions": 0}
        if index == 0 and review_state != "missing":
            entry["review"] = {item["id"]: {
                "passed": review_state != "rejected",
                "note": ("offline independent-review witness"
                         if review_state != "empty_note" else ""),
            } for item in step["review"]}
        entries.append(entry)
    runs = tmp_path / "runs.jsonl"
    runs.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    result = score_scenario(scenario_path, runs, tmp_path / "scenario")
    assert result["scenario_passed"] is (review_state == "accepted"), result
    if review_state in {"missing", "empty_note"}:
        assert result["results"][0]["status"] == "review_pending"
        assert result["results"][1]["status"] == "blocked_by_previous_step"
