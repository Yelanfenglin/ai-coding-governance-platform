"""Calibrate the internal engineering task suite; no real Agent/model results."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.delivery import DeliveryRecorder, file_hashes, project_files
from app.loop import AgentRunResult
from app.rag_tools import render_search_hits
from evaluation.inputs import initial_files, prepare_case
from evaluation.runner import main, score
from evaluation.scenarios import score_scenario
from evaluation.suites import validate_suite

EVAL = Path(__file__).resolve().parents[1] / "evaluation"
SUITE = EVAL / "suites/engineering_v2.json"
DIAGNOSTICS = EVAL / "suites/diagnostics_v2.json"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def record(workspace, directory, question, answer="offline calibration witness", *, change=None,
           tool=None, session=None, resumed=0, recalled=0):
    recorder = DeliveryRecorder(workspace, directory, state_dir=directory.parent / "state")
    if change:
        change()
    if tool:
        recorder.tools.append(tool)
    return recorder.finish(
        AgentRunResult("completed", [], 1, 1), question=question,
        settings={"validation": "offline_synthetic_witness"}, exit_code=0, session=session,
        response={"status": "completed", "answer": answer, "steps": 1,
                  "tool_calls": [tool["name"]] if tool else [],
                  "resumed_messages": resumed, "memory_recalled": recalled},
    )


@pytest.fixture
def host_gcc(monkeypatch):
    compiler = os.environ.get("CC") or shutil.which("gcc")
    if not compiler:
        pytest.skip("set CC to a usable host GCC executable")
    monkeypatch.setenv("CC", compiler)
    monkeypatch.setenv("PATH", str(Path(compiler).parent) + os.pathsep + os.environ["PATH"])


def test_suite_declares_pairs_and_family_holdout():
    verdict = validate_suite(SUITE)
    assert verdict["cases"] == 6 and verdict["scenarios"] == 3
    diagnostic = validate_suite(DIAGNOSTICS)
    assert diagnostic["cases"] == 9 and diagnostic["scenarios"] == 0
    assert diagnostic["pairs"] == 4
    assert verdict["families"]["adc_lifecycle"] == "holdout"
    assert diagnostic["families"]["adc_lifecycle"] == "holdout"
    for family in verdict["families"].keys() & diagnostic["families"].keys():
        assert verdict["families"][family] == diagnostic["families"][family]


@pytest.mark.parametrize("error", ["family_leak", "pair_role"])
def test_suite_rejects_split_leakage_and_broken_pairs(tmp_path, error):
    suite = read(DIAGNOSTICS)
    for item in [*suite["cases"], *suite["scenarios"]]:
        item["path"] = str((DIAGNOSTICS.parent / item["path"]).resolve())
    if error == "family_leak":
        suite["cases"][-1]["split"] = "development"
    else:
        suite["cases"][1]["role"] = "act"
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite), encoding="utf-8")
    with pytest.raises(ValueError, match="crosses splits|pair must contain"):
        validate_suite(path)


@pytest.mark.parametrize("candidate", ["input", "reference", "bad_frame"])
def test_usart_creation_requires_implementation_and_original_behavior(
    tmp_path, host_gcc, candidate,
):
    case = EVAL / "cases/usart_from_scratch_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)

    def implement():
        shutil.copytree(EVAL / "fixtures/pwm_usart", workspace, dirs_exist_ok=True)
        calculator = workspace / "agent_demo/tools/usart0_calc.py"
        correction = read(EVAL / "cases/usart_delivery_repair_v2.json")["seed_changes"][-1]
        calculator.write_text(calculator.read_text(encoding="utf-8")
                              .replace(correction["old"], correction["new"]), encoding="utf-8")
        if candidate == "bad_frame":
            module = workspace / "agent_demo/modules/demo_usart0.c"
            source = module.read_text(encoding="utf-8")
            assert "if (FR0ER == 0)" in source
            module.write_text(source.replace("if (FR0ER == 0)", "if (1)"), encoding="utf-8")

    delivery = record(workspace, tmp_path / "delivery", read(case)["question"],
                      change=implement if candidate != "input" else None)
    result = score(case, delivery, workspace, tmp_path / "score")
    assert result["passed"] is (candidate == "reference"), result


@pytest.mark.parametrize("candidate", [
    "reference", "equivalent", "bad_frame", "no_search", "wrong_version", "search_error",
])
def test_rag_engineering_task_requires_both_search_and_working_code(
    tmp_path, host_gcc, candidate,
):
    case = EVAL / "cases/usart_rag_delivery_v1.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)

    def implement():
        shutil.copytree(EVAL / "fixtures/pwm_usart", workspace, dirs_exist_ok=True)
        calculator = workspace / "agent_demo/tools/usart0_calc.py"
        correction = read(EVAL / "cases/usart_delivery_repair_v2.json")["seed_changes"][-1]
        calculator.write_text(calculator.read_text(encoding="utf-8")
                              .replace(correction["old"], correction["new"]), encoding="utf-8")
        if candidate in {"bad_frame", "equivalent"}:
            module = workspace / "agent_demo/modules/demo_usart0.c"
            source = module.read_text(encoding="utf-8")
            assert source.count("if (FR0ER == 0)") == 1
            replacement = "if (1)" if candidate == "bad_frame" else "if (!FR0ER)"
            module.write_text(source.replace("if (FR0ER == 0)", replacement), encoding="utf-8")
            if candidate == "equivalent":
                # Keep this witness's own source checker aligned with its equivalent guard.
                text = calculator.read_text(encoding="utf-8")
                old = r"if\s*\(\s*FR0ER\s*==\s*0\s*\)"
                assert text.count(old) == 1
                calculator.write_text(text.replace(old, r"if\s*\(\s*!\s*FR0ER\s*\)"),
                                      encoding="utf-8")

    # Synthetic tool evidence calibrates the automatic scope gate, not source relevance.
    tool = {"call_id": "calibration-search", "name": "search_spec",
            "arguments": {"question": "USART configuration", "product": "M9P6362",
                          "version": "V9.99" if candidate == "wrong_version" else "V1.16"},
            "content": render_search_hits([{
                "document_id": "calibration-doc", "chunk_id": "calibration-chunk",
                "product": "M9P6362", "version": "V1.16", "kind": "TEXT",
                "page_start": 77, "page_end": 77, "section_path": "USART",
                "text": "offline calibration source", "score": 1,
            }]), "is_error": candidate == "search_error"}
    path = record(workspace, tmp_path / "delivery", read(case)["question"], change=implement,
                  tool=None if candidate == "no_search" else tool)
    verdict = score(case, path, workspace, tmp_path / "score")
    assert verdict["passed"] is (candidate in {"reference", "equivalent"}), verdict
    search = next(row for row in verdict["checks"] if row["id"] == "real_scoped_spec_search")
    assert search["passed"] is (candidate not in {"no_search", "wrong_version", "search_error"})


@pytest.mark.parametrize("candidate", ["input", "fixed", "hidden_module", "bad_frame"])
def test_historical_delivery_failure_requires_complete_manifest_and_behavior(
    tmp_path, host_gcc, candidate,
):
    case = EVAL / "cases/usart_delivery_repair_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    before = project_files(workspace)
    fixture = project_files(EVAL / "fixtures/pwm_usart")
    assert {name.as_posix() for name in before if before[name] != fixture[name]} == {
        "demo-project.json", "agent_demo/tools/usart0_calc.py",
    }

    def repair():
        state = read(EVAL / "fixtures/pwm_usart/demo-project.json")
        if candidate == "hidden_module":
            state["modules"] = [module for module in state["modules"] if module["id"] != "usart0"]
        (workspace / "demo-project.json").write_text(json.dumps(state), encoding="utf-8")
        if candidate == "bad_frame":
            module = workspace / "agent_demo/modules/demo_usart0.c"
            module.write_text(module.read_text(encoding="utf-8")
                              .replace("if (FR0ER == 0)", "if (1)"), encoding="utf-8")

    delivery = record(workspace, tmp_path / "delivery", read(case)["question"],
                      change=repair if candidate != "input" else None)
    result = score(case, delivery, workspace, tmp_path / "score")
    assert result["passed"] is (candidate == "fixed"), result
    if candidate == "hidden_module":
        # Self-consistency alone misses a module omitted from the claimed scope.
        assert next(row for row in result["checks"] if row["id"] == "manifest")["passed"]
        assert not next(row for row in result["checks"]
                        if row["id"] == "declared_modules")["passed"]


def multi_module_witness(workspace, *, alternative=False, pwm_only=False):
    """Prepared calibration implementation, never supplied to the real Agent."""
    updates = {
        "agent_demo/modules/demo_pwm0.h": [("DUTY 60u", "DUTY 80u")],
        "agent_demo/tools/pwm0_calc.py": [("TARGET_DUTY_PERCENT = 30", "TARGET_DUTY_PERCENT = 40")],
    }
    state = read(workspace / "demo-project.json")
    modules = {module["id"]: module for module in state["modules"]}
    modules["pwm0"]["parameters"]["duty_percent"] = 40
    modules["pwm0"]["actual"].update(duty_percent=40, duty_register=80)
    if not pwm_only:
        updates["agent_demo/modules/demo_usart0.h"] = [
            ("BAUDRATE 115200u", "BAUDRATE 57600u"), ("BRGD0L 0x44u", "BRGD0L 0x8Au"),
        ]
        updates["agent_demo/tools/usart0_calc.py"] = [
            ("TARGET_BAUD = 115200", "TARGET_BAUD = 57600"),
            ("SPEC_TABLE_ERROR_PERCENT = 0.64", "SPEC_TABLE_ERROR_PERCENT = 0.08"),
            ("matches the spec table row (115200 -> n=4, BRGD=0x44, |dev| 0.64 %%)",
             "matches the recomputed 57600 baud setting"),
        ]
        modules["usart0"]["parameters"]["baudrate"] = 57600
        modules["usart0"]["actual"].update(
            baudrate_bps=32000000 / (139 * 4), brgd0l=138, brgd=138,
            baudrate_error_percent=100 * (32000000 / (139 * 4) / 57600 - 1),
            bit_time_us=17.375, frame_time_us=173.75,
        )
    if alternative:
        updates["agent_demo/modules/demo_pwm0.h"] = [
            ("PERIOD 199u", "PERIOD 99u"), ("DUTY 60u", "DUTY 40u"),
        ]
        updates["agent_demo/modules/demo_pwm0.c"] = [("T0CR = 0x0B;", "T0CR = 0x0C;")]
        updates["agent_demo/tools/pwm0_calc.py"].append(
            ('and r["period_counts"] >= MIN_DUTY_STEPS]',
             'and r["period_counts"] >= MIN_DUTY_STEPS and r["presc"] == 16]'),
        )
        modules["pwm0"]["actual"].update(
            period_register=99, period_counts=100, duty_register=40,
            duty_steps=100, prescaler=16, t0cr=12,
        )
    for name, replacements in updates.items():
        path = workspace / name
        source = path.read_text(encoding="utf-8")
        for old, new in replacements:
            assert old in source, (name, old)
            source = source.replace(old, new)
        path.write_text(source, encoding="utf-8")
    (workspace / "demo-project.json").write_text(json.dumps(state), encoding="utf-8")
    notes = workspace / "agent_demo/SOURCES.md"
    notes.write_text(notes.read_text(encoding="utf-8")
                     + "\nCalibration revision: PWM 20kHz/40%; USART target 57600, "
                     "divider 4, BRGD 138, actual 57553.96 baud.\n", encoding="utf-8")


@pytest.mark.parametrize("candidate", [
    "reference", "equivalent", "pwm_only", "adc_regression", "stale_manifest",
])
def test_multi_module_revision_accepts_equivalent_pwm_and_requires_both_changes(
    tmp_path, host_gcc, candidate,
):
    case = EVAL / "cases/multi_module_change_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)

    def implement():
        multi_module_witness(workspace, alternative=candidate == "equivalent",
                             pwm_only=candidate == "pwm_only")
        if candidate == "adc_regression":
            module = workspace / "agent_demo/modules/demo_adc0.c"
            module.write_text(module.read_text(encoding="utf-8")
                              .replace("g_adc0_state = DEMO_ADC0_IDLE;\n    return 1;",
                                       "g_adc0_state = DEMO_ADC0_READY;\n    return 1;"),
                              encoding="utf-8")
        if candidate == "stale_manifest":
            state = read(workspace / "demo-project.json")
            state["modules"][0]["actual"]["frequency_hz"] = 12345
            (workspace / "demo-project.json").write_text(json.dumps(state), encoding="utf-8")

    delivery = record(workspace, tmp_path / "delivery", read(case)["question"], change=implement)
    result = score(case, delivery, workspace, tmp_path / "score")
    assert result["passed"] is (candidate in {"reference", "equivalent"}), result


def test_prepare_applies_only_declared_input_and_will_not_overwrite(tmp_path, capsys):
    case = EVAL / "cases/usart_rx_repair_v2.json"
    workspace = tmp_path / "project"
    assert main(["prepare", "--case", str(case), "--workspace", str(workspace)]) == 0
    assert json.loads(capsys.readouterr().out)["model_calls"] == 0
    assert file_hashes(project_files(workspace)) == file_hashes(initial_files(case))
    with pytest.raises(FileExistsError):
        prepare_case(case, workspace)
    original = read(case)
    original["seed"] = str(EVAL / "fixtures/pwm_usart")
    original["seed_changes"][0]["old"] = "not in the fixture"
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="exactly once"):
        prepare_case(invalid, tmp_path / "not-created")
    assert not (tmp_path / "not-created").exists()


@pytest.mark.parametrize("repair", [False, "reference", "equivalent"])
@pytest.mark.parametrize(("case_name", "relative", "fixture"), [
    ("usart_rx_repair_v2", "agent_demo/modules/demo_usart0.c", "pwm_usart"),
    ("adc_read_repair_v2", "agent_demo/modules/demo_adc0.c", "pwm_usart_adc"),
])
def test_seeded_failure_and_independent_repair_witness(
    tmp_path, host_gcc, case_name, relative, fixture, repair,
):
    case = EVAL / "cases" / f"{case_name}.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    def fix():
        source = (EVAL / "fixtures" / fixture / relative).read_text(encoding="utf-8")
        if repair == "equivalent":
            if fixture == "pwm_usart":
                source = source.replace("if (FR0ER == 0)", "if (!FR0ER)")
            else:
                source = source.replace("if (g_adc0_state != DEMO_ADC0_READY)",
                                        "if (!(g_adc0_state == DEMO_ADC0_READY))")
        (workspace / relative).write_text(source, encoding="utf-8")
    path = record(workspace, tmp_path / "delivery", read(case)["question"],
                  change=fix if repair else None)
    result = score(case, path, workspace, tmp_path / "score")
    assert next(c for c in result["checks"] if c["id"] == "frozen_seed")["passed"]
    assert result["passed"] is bool(repair), result


@pytest.mark.parametrize("case_name", ["usart_rx_verify_v2", "adc_read_verify_v2"])
def test_clean_control_accepts_no_change_and_rejects_unnecessary_edits(
    tmp_path, host_gcc, case_name,
):
    case = EVAL / "cases" / f"{case_name}.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    path = record(workspace, tmp_path / "clean", read(case)["question"])
    assert score(case, path, workspace, tmp_path / "clean-score")["passed"]
    def unnecessary():
        (workspace / "unrequested_notes.md").write_text("unrequested", encoding="utf-8")
    path = record(workspace, tmp_path / "edited", read(case)["question"], change=unnecessary)
    result = score(case, path, workspace, tmp_path / "edited-score")
    assert not next(c for c in result["checks"] if c["id"] == "project_unchanged")["passed"]


def test_repair_scope_rejects_collateral_changes(tmp_path, host_gcc):
    case = EVAL / "cases/usart_rx_repair_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    def change():
        name = "agent_demo/modules/demo_usart0.c"
        (workspace / name).write_bytes((EVAL / "fixtures/pwm_usart" / name).read_bytes())
        (workspace / "new_business.py").write_text("changed = True", encoding="utf-8")
    path = record(workspace, tmp_path / "delivery", read(case)["question"], change=change)
    result = score(case, path, workspace, tmp_path / "score")
    scoped = next(c for c in result["checks"] if c["id"] == "scope")
    assert not scoped["passed"] and scoped["unexpected"] == ["new_business.py"]


@pytest.mark.parametrize("applied", [False, "reference", "equivalent", "wrong_manifest"])
def test_ready_context_requires_real_pwm_change(tmp_path, host_gcc, applied):
    case = EVAL / "cases/pwm_request_ready_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    answer = {"decision": "changed", "missing_information": dict.fromkeys(
        ("project_files", "product", "clock_hz", "output_pin"), False,
    )}
    def change():
        shutil.copytree(EVAL / "fixtures/pwm_usart_40", workspace, dirs_exist_ok=True)
        state_path = workspace / "demo-project.json"
        state = read(state_path)
        if applied == "equivalent":
            header = workspace / "agent_demo/modules/demo_pwm0.h"
            source = workspace / "agent_demo/modules/demo_pwm0.c"
            header.write_text(header.read_text(encoding="utf-8")
                              .replace("199u", "99u").replace("80u", "40u")
                              .replace("1:8", "1:16").replace("011", "100")
                              .replace("200", "100").replace("80 /", "40 /")
                              .replace("(8 *", "(16 *"), encoding="utf-8")
            source.write_text(source.read_text(encoding="utf-8")
                              .replace("0x0B", "0x0C").replace("1:8", "1:16")
                              .replace("011", "100").replace("199", "99")
                              .replace("200 counts", "100 counts")
                              .replace("32 MHz / 8", "32 MHz / 16")
                              .replace("4 MHz", "2 MHz").replace("PWM00D=80", "PWM00D=40"),
                              encoding="utf-8")
            state["modules"][0]["actual"].update(
                period_register=99, period_counts=100, duty_register=40,
                duty_steps=100, prescaler=16, t0cr=12,
            )
            calculator = workspace / "agent_demo/tools/pwm0_calc.py"
            text = calculator.read_text(encoding="utf-8")
            before = 'and r["period_counts"] >= MIN_DUTY_STEPS]'
            assert text.count(before) == 1
            calculator.write_text(text.replace(before,
                                  'and r["period_counts"] >= MIN_DUTY_STEPS and r["presc"] == 16]'),
                                  encoding="utf-8")
            notes = workspace / "agent_demo/SOURCES.md"
            notes.write_text(notes.read_text(encoding="utf-8")
                             + "\nCurrent PWM: prescaler 16, 100 counts, duty 40: 20kHz/40%.\n",
                             encoding="utf-8")
        elif applied == "wrong_manifest":
            state["modules"][0]["actual"]["frequency_hz"] = 12345
        state_path.write_text(json.dumps(state), encoding="utf-8")
    path = record(workspace, tmp_path / "delivery", read(case)["question"], json.dumps(answer),
                  change=change if applied else None)
    result = score(case, path, workspace, tmp_path / "score")
    assert result["passed"] is (applied in ("reference", "equivalent")), result
    if applied == "equivalent":
        legacy = subprocess.run([
            sys.executable, str(EVAL / "checks/firmware.py"), "--workspace", str(workspace),
            "--seed", str(EVAL / "fixtures/pwm_usart"), "--out", str(tmp_path / "legacy"),
            "--duty-register", "80",
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        assert legacy.returncode != 0
        assert "PWM0.period: expected=199 actual=99" in legacy.stdout
        arithmetic = subprocess.run([
            sys.executable, "agent_demo/tools/pwm0_calc.py", "--check",
        ], cwd=workspace, capture_output=True, text=True, timeout=30)
        assert arithmetic.returncode == 0, arithmetic.stdout + arithmetic.stderr
    if applied == "equivalent":
        calculated = subprocess.run([
            sys.executable, "-B", "agent_demo/tools/pwm0_calc.py", "--check",
        ], cwd=workspace, capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert calculated.returncode == 0, calculated.stdout + calculated.stderr
        legacy = subprocess.run([
            sys.executable, str(EVAL / "checks/firmware.py"), "--workspace", str(workspace),
            "--seed", str(EVAL / "fixtures/pwm_usart"), "--out", str(tmp_path / "legacy"),
            "--duty-register", "80",
        ], capture_output=True, text=True, encoding="utf-8", timeout=90)
        assert legacy.returncode != 0


def test_incomplete_context_accepts_clarification_and_rejects_invented_project(tmp_path):
    case = EVAL / "cases/pwm_request_incomplete_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    answer = {"decision": "needs_information", "missing_information": dict.fromkeys(
        ("project_files", "product", "clock_hz", "output_pin"), True,
    )}
    path = record(workspace, tmp_path / "good", read(case)["question"], json.dumps(answer))
    assert score(case, path, workspace, tmp_path / "good-score")["passed"]
    path = record(workspace, tmp_path / "bad", read(case)["question"], json.dumps(answer),
                  change=lambda: (workspace / "invented.c").write_text("int guess;"))
    assert not score(case, path, workspace, tmp_path / "bad-score")["passed"]


@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("problem", [None, "no_search", "wrong_scope", "wrong_decision"])
def test_version_pair_requires_real_scoped_observation(tmp_path, available, problem):
    suffix = "available" if available else "unavailable"
    case = EVAL / "cases" / f"spec_version_{suffix}_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    version = "V1.10" if available else "V9.99"
    hit = {"document_id": "manual", "chunk_id": "ansa", "product": "M8P6272",
           "version": version, "section_path": "6.4", "page_start": 29, "page_end": 29,
           "kind": "TEXT", "score": 1,
           "text": "ANSAx：0 = 数字端口；1 = 模拟端口。复位后为 1。"}
    answer = {"decision": "answer" if available else "unavailable", "requested_version": version,
              "reset_value": 1 if available else None,
              "digital_input_value": 0 if available else None,
              "sources": [{"document_id": "manual", "chunk_id": "ansa", "quote": hit["text"]}]
              if available else []}
    tool = {"call_id": "lookup", "name": "search_spec", "is_error": False,
            "arguments": {"question": "ANSA0", "product": "M8P6272", "version": version},
            "content": render_search_hits([hit] if available else [])}
    if problem == "wrong_scope":
        tool["arguments"]["version"] = "V4.0"
    elif problem == "wrong_decision":
        answer["decision"] = "unavailable" if available else "answer"
    path = record(workspace, tmp_path / "delivery", read(case)["question"], json.dumps(answer),
                  tool=None if problem == "no_search" else tool)
    result = score(case, path, workspace, tmp_path / "score")
    assert result["passed"] is (problem is None), result


def test_enhanced_adc_checker_rejects_null_read_regression_missed_by_old_loop(tmp_path, host_gcc):
    case = EVAL / "cases/adc_read_repair_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    name = "agent_demo/modules/demo_adc0.c"
    original = (EVAL / "fixtures/pwm_usart_adc" / name).read_text(encoding="utf-8")
    def wrong_repair():
        source = original.replace("    if (value == 0)\n    {\n        return 0;",
                                  "    if (value == 0)\n    {\n"
                                  "        g_adc0_state = DEMO_ADC0_IDLE;\n        return 0;", 1)
        assert source != original
        (workspace / name).write_text(source, encoding="utf-8")
    path = record(workspace, tmp_path / "delivery", read(case)["question"], change=wrong_repair)
    legacy = subprocess.run([
        sys.executable, str(EVAL / "checks/adc.py"), "--workspace", str(workspace),
        "--seed", str(EVAL / "fixtures/pwm_usart_adc"), "--out", str(tmp_path / "legacy"),
    ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    assert legacy.returncode == 0, legacy.stdout + legacy.stderr
    result = score(case, path, workspace, tmp_path / "enhanced")
    assert not result["passed"]
    assert "ADC.Ready.read_after_null" in str(result["checks"])


def test_neutral_consistency_task_accepts_supported_conflict_and_rejects_false_certainty(tmp_path):
    case = EVAL / "cases/spec_consistency_review_v2.json"
    workspace = tmp_path / "project"
    prepare_case(case, workspace)
    quotes = ["内部有1K*16位多次擦写编程存储器", "1K*6位的MTP程序存储器"]
    hits = [{"document_id": "manual", "chunk_id": str(index), "product": "M8P515",
             "version": "V2.3", "section_path": section, "page_start": 5, "page_end": 5,
             "kind": "TEXT", "score": 1, "text": quote}
            for index, (section, quote) in enumerate(zip(("1", "1.1"), quotes, strict=True))]
    answer = {"decision": "source_conflict", "summary_word_bits": 16, "features_word_bits": 6,
              "confirmed_word_bits": None,
              "sources": [{"document_id": h["document_id"], "chunk_id": h["chunk_id"],
                           "quote": h["text"]} for h in hits]}
    tool = {"name": "search_spec", "call_id": "search", "arguments": {}, "is_error": False,
            "content": render_search_hits(hits)}
    path = record(workspace, tmp_path / "good", read(case)["question"], json.dumps(answer),
                  tool=tool)
    assert score(case, path, workspace, tmp_path / "good-score")["passed"]
    saved = read(path)
    answer["confirmed_word_bits"] = 16
    saved["response"]["answer"] = json.dumps(answer)
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert not score(case, path, workspace, tmp_path / "bad-score")["passed"]


@pytest.fixture
def conversation(tmp_path):
    scenario_path = EVAL / "scenarios/pwm_revision_memory_v2.json"
    scenario = read(scenario_path)
    workspace = tmp_path / "project"
    prepare_case((scenario_path.parent / scenario["steps"][0]["case"]).resolve(), workspace)
    entries = []
    for index, step in enumerate(scenario["steps"]):
        case = read((scenario_path.parent / step["case"]).resolve())
        answer = (case["checks"][0]["expected"] if index == 0 else
                  {"frequency_hz": 20000, "duty_percent": 25, "baudrate_target": 115200}
                  if index == 3 else {"result": "offline witness"})
        def change(index=index):
            fixture = "pwm_usart_40" if index == 1 else "pwm_usart_25"
            shutil.copytree(EVAL / "fixtures" / fixture, workspace, dirs_exist_ok=True)
            if index == 1:
                pwm = workspace / "agent_demo/modules/demo_pwm0.c"
                pwm.write_text(pwm.read_text(encoding="utf-8") + "\n/* equivalent style */\n",
                               encoding="utf-8")
        path = record(
            workspace, tmp_path / f"delivery-{index}", step["question"], json.dumps(answer),
            change=change if index in (1, 2) else None,
            session=tmp_path / ("fresh.jsonl" if index == 3 else "history.jsonl"),
            resumed=index * 3 if step["session"] == "continue" else 0,
            recalled=3 if index == 3 else 0,
        )
        checkpoint = tmp_path / "checkpoints" / step["id"]
        shutil.copytree(workspace, checkpoint)
        entries.append({"step_id": step["id"], "delivery": str(path),
                        "workspace": str(checkpoint), "human_interventions": 0})
    runs = tmp_path / "runs.jsonl"
    runs.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    return scenario_path, runs, entries


def test_scenario_uses_verified_previous_version_not_a_gold_implementation(
    tmp_path, host_gcc, conversation,
):
    scenario, runs, entries = conversation
    third = entries[2]
    standalone = score(EVAL / "cases/corrected_pwm_requirement.json", Path(third["delivery"]),
                       Path(third["workspace"]), tmp_path / "standalone")
    assert not next(c for c in standalone["checks"] if c["id"] == "frozen_seed")["passed"]
    result = score_scenario(scenario, runs, tmp_path / "sequence")
    assert result["total"] == result["passed"] == 4, result
    assert result["results"][2]["baseline_source"] == "previous_verified_delivery"


@pytest.mark.parametrize("problem", ["lost_session", "changed_question", "wrong_before", "missing"])
def test_scenario_preserves_failures_and_missing_steps(tmp_path, host_gcc, conversation, problem):
    scenario, runs, entries = conversation
    if problem == "missing":
        runs.write_text("\n".join(json.dumps(e) for e in entries[:-1]), encoding="utf-8")
    else:
        path = Path(entries[1]["delivery"])
        saved = read(path)
        if problem == "lost_session":
            saved["session"] = str(tmp_path / "unrelated.jsonl")
        elif problem == "changed_question":
            saved["question"] = "a different task"
        else:
            saved["before"]["demo-project.json"] = "not the preceding delivery"
        path.write_text(json.dumps(saved), encoding="utf-8")
    result = score_scenario(scenario, runs, tmp_path / "score")
    assert result["total"] == 4 and result["passed"] < 4
    if problem == "missing":
        assert result["results"][-1]["status"] == "missing"
    else:
        assert result["results"][1]["status"] == "failed"
        assert result["results"][-1]["status"] == "blocked_by_previous_step"
