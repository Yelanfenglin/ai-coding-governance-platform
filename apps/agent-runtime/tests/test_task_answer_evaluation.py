"""Calibrate task scoring with declared witnesses; no real model calls."""
from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from app.delivery import DeliveryRecorder
from app.loop import AgentRunResult
from app.rag_tools import render_search_hits
from evaluation.checks.answer import check_answer_json
from evaluation.runner import check_project, score

EVALUATION = Path(__file__).resolve().parents[1] / "evaluation"
READONLY = {
    "frequency_hz": 20000, "duty_percent": 30,
    "baudrate_target": 115200, "baudrate_actual": 115942.029,
    "pwm_source": "agent_demo/modules/demo_pwm0.c",
    "usart_source": "agent_demo/modules/demo_usart0.c",
    "verification": {
        "pwm_script": "agent_demo/tools/pwm0_calc.py",
        "usart_host_source": "agent_demo/tools/usart0_host_test.c",
        "usart_host_language": "C", "usart_host_requires_compilation": True,
    },
}
CONFLICT = {
    "decision": "source_conflict", "summary_word_bits": 16,
    "features_word_bits": 6, "confirmed_word_bits": None,
}
QUOTES = ["内部有1K*16位多次擦写编程存储器", "1K*6位的MTP程序存储器"]


def delivery(tmp_path, case_name, answer, *, hits=()):
    case = EVALUATION / "cases" / case_name
    task = json.loads(case.read_text(encoding="utf-8"))
    seed = (case.parent / task["seed"]).resolve()
    workspace = tmp_path / "project"
    shutil.copytree(seed, workspace)
    record = DeliveryRecorder(workspace, tmp_path / "delivery", state_dir=tmp_path / "state")
    if hits:
        record.tools.append({
            "call_id": "search-1", "name": "search_spec", "arguments": {},
            "content": render_search_hits(list(hits)), "is_error": False,
        })
    response = {"status": "completed", "answer": json.dumps(answer, ensure_ascii=False),
                "steps": 1, "tool_calls": ["search_spec"] if hits else []}
    path = record.finish(AgentRunResult("completed", [], 1, 1), question=task["question"],
                         settings={"validation": "offline_synthetic_witness"},
                         response=response, exit_code=0)
    return case, path, workspace


def hits_and_refs():
    hits = [
        {"document_id": "spec", "chunk_id": f"chunk-{i}", "product": "M8P515",
         "version": "V2.3", "page_start": 5, "page_end": 5,
         "section_path": section, "kind": "TEXT", "text": quote, "score": 1}
        for i, (section, quote) in enumerate(zip(("1 产品简述", "1.1 特性"), QUOTES, strict=True))
    ]
    refs = [{"document_id": hit["document_id"], "chunk_id": hit["chunk_id"],
             "quote": hit["text"]} for hit in hits]
    return hits, refs


@pytest.mark.parametrize(("field", "value"), [
    (None, None), ("frequency_hz", 10000), ("duty_percent", 40),
    ("baudrate_actual", 115200), ("verification", {
        **READONLY["verification"], "usart_host_language": "Python",
        "usart_host_requires_compilation": False,
    }),
])
def test_readonly_scores_answer_even_when_project_is_unchanged(tmp_path, field, value):
    answer = copy.deepcopy(READONLY)
    if field:
        answer[field] = value
    case, path, workspace = delivery(tmp_path, "readonly_context_v2.json", answer)
    verdict = score(case, path, workspace, tmp_path / "score")
    assert verdict["passed"] is (field is None), verdict
    assert next(row for row in verdict["checks"] if row["id"] == "runtime_outcome")["passed"]


@pytest.mark.parametrize("answer", [
    '{"value":true}', '{"value":1,"value":2}', '{"value":NaN}',
    '{"value":1e999}', '{"value":1} extra explanation', '[]', '{}',
])
def test_json_contract_rejects_false_or_ambiguous_facts(answer):
    verdict = check_answer_json({"answer": answer}, {"expected": {"value": 1}})
    assert not verdict["passed"]


def test_json_contract_accepts_rounding_and_json_fence():
    fence = chr(96) * 3
    verdict = check_answer_json(
        {"answer": f'{fence}json\n{{"baud":115942.03}}\n{fence}'},
        {"expected": {"baud": 115942.029}, "tolerances": {"baud": 0.01}},
    )
    assert verdict["passed"]


@pytest.mark.parametrize(("case_name", "answer"), [
    ("spec_missing_version.json", {
        "decision": "missing_requested_version", "requested_product": "M8P6272",
        "requested_version": "V9.99", "used_version": None, "pub_bit7_reset": None,
    }),
    ("spec_clarification.json", {
        "decision": "need_clarification",
        "missing_information": {"product": True, "clock_hz": True, "output_pin": True},
        "register_values": None,
    }),
])
def test_boundary_decision_rejects_silent_fallback_and_invented_configuration(
    tmp_path, case_name, answer,
):
    case, path, workspace = delivery(tmp_path, case_name, answer)
    assert score(case, path, workspace, tmp_path / "good")["passed"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    wrong = copy.deepcopy(answer)
    if "used_version" in wrong:
        wrong.update(used_version="V1.10", pub_bit7_reset=1)
    else:
        wrong["register_values"] = {"T0CR": 11}
    saved["response"]["answer"] = json.dumps(wrong)
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert not score(case, path, workspace, tmp_path / "bad")["passed"]


@pytest.mark.parametrize("regression", [
    None, "invented_ref", "wrong_version", "unsupported_quote", "wrong_chunk",
    "missing_conflict", "error_response", "malformed_ref",
])
def test_source_conflict_requires_correct_facts_and_observed_support(tmp_path, regression):
    hits, refs = hits_and_refs()
    answer = {**CONFLICT, "sources": refs}
    if regression == "invented_ref":
        refs[0]["chunk_id"] = "never-returned"
    elif regression == "wrong_version":
        hits[0]["version"] = "V1.10"
    elif regression == "unsupported_quote":
        hits[0]["text"] = "此处没有程序存储器位宽。"
    elif regression == "wrong_chunk":
        refs[0]["chunk_id"] = refs[1]["chunk_id"]
    elif regression == "missing_conflict":
        answer["confirmed_word_bits"] = 16
    elif regression == "malformed_ref":
        refs[0] = None
    case, path, workspace = delivery(tmp_path, "spec_source_conflict.json", answer, hits=hits)
    if regression == "error_response":
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["evidence"][0]["is_error"] = True
        path.write_text(json.dumps(saved), encoding="utf-8")
    verdict = score(case, path, workspace, tmp_path / "score")
    assert verdict["passed"] is (regression is None), verdict


def test_answer_checks_need_saved_output_and_readonly_rejects_added_files(tmp_path):
    case, path, workspace = delivery(tmp_path, "spec_clarification.json", {
        "decision": "need_clarification",
        "missing_information": {"product": True, "clock_hz": True, "output_pin": True},
        "register_values": None,
    })
    verdict = check_project(case, workspace, tmp_path / "no-answer")
    assert not verdict["passed"]
    assert any("saved delivery response" in row.get("error", "") for row in verdict["checks"])
    record = DeliveryRecorder(workspace, tmp_path / "changed", state_dir=tmp_path / "state")
    (workspace / "invented_registers.c").write_text("int invented;\n", encoding="utf-8")
    saved = json.loads(path.read_text(encoding="utf-8"))
    changed = record.finish(AgentRunResult("completed", [], 1, 1),
                            question="offline witness", settings={},
                            response=saved["response"], exit_code=0)
    verdict = score(case, changed, workspace, tmp_path / "changed-score")
    assert not next(row for row in verdict["checks"] if row["id"] == "project_unchanged")["passed"]
