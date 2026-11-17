"""Completion checks actually drive repair; no paid model calls in these tests."""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest

from app import cli
from app.completion import DeliveryCompletion, arithmetic, validate_review
from app.contracts import AssistantTextDelta, AssistantTurn, Message, ToolCall, Usage
from app.delivery import DeliveryRecorder
from app.providers.mock import MockProvider, chunks_for_turn


def answer(text, *, tokens=0):
    return AssistantTurn(Message("assistant", text), "stop", Usage(tokens, tokens, tokens * 2))


def assessment(*, calculations=(), claims=(), issues=()):
    return answer(json.dumps({"issues": list(issues), "calculations": list(calculations),
                              "claims": list(claims)}, ensure_ascii=False), tokens=3)


def calculation(quote, expression, reported):
    return {"location": "answer", "quote": quote, "expression": expression, "reported": reported}


@pytest.mark.parametrize(("expression", "reported", "passes"), [
    ("4000000 / 40000", "99.960016", False),
    ("4000000 / 40000", "100.000000", True),
    ("1000000 / 10000", "100.000000", True),
    ("32000000 / ((138 + 1) * 4)", "57553.96", True),
])
def test_recompute_actual_result_and_accept_equivalent_or_rounded_values(
    expression, reported, passes,
):
    payload = {"issues": [], "claims": [],
               "calculations": [calculation(reported, expression, reported)]}
    issues = validate_review(payload, {"answer": reported}, {})
    assert (not issues) is passes


@pytest.mark.parametrize("expression", ["__import__('os')", "2 ** 1000000", "x + 1", "[1]"])
def test_calculator_does_not_execute_code(expression):
    with pytest.raises(ValueError):
        arithmetic(expression)


def test_no_evidence_is_not_source_support_and_unknown_is_feedback():
    row = {"location": "answer", "quote": "no 57600 row", "support": "supported", "evidence": []}
    data = {"issues": [], "calculations": [], "claims": [row]}
    with pytest.raises(ValueError, match="no source"):
        validate_review(data, {"answer": row["quote"]}, {})
    row["support"] = "unknown"
    assert "unknown" in validate_review(data, {"answer": row["quote"]}, {})[0]


def test_fabricated_review_quote_and_reference_are_not_accepted():
    data = {"issues": [], "calculations": [calculation("100.0", "100", "100.0")], "claims": []}
    with pytest.raises(ValueError, match="exact"):
        validate_review(data, {"answer": "99.960016"}, {})
    data.update(calculations=[], claims=[{"location": "answer", "quote": "fact",
                "support": "supported", "evidence": [{"call_id": "invented", "quote": "fact"}]}])
    with pytest.raises(ValueError, match="source"):
        validate_review(data, {"answer": "fact"}, {})


def options(tmp_path, *extra):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "settings.json").write_text('{"duty":30}', encoding="utf-8")
    return cli.build_parser().parse_args([
        "Maintain this project", "--base-url", "http://unused.invalid",
        "--workspace", str(workspace), "--delivery-dir", str(tmp_path / "delivery"),
        "--session", str(tmp_path / "session.jsonl"), "--no-memory", "--no-compaction", *extra,
    ])


async def test_review_failure_repairs_in_existing_loop_and_accounts_review_usage(
    tmp_path, monkeypatch,
):
    args = options(tmp_path, "--delivery-review")
    provider = MockProvider([
        answer("99.960016 Hz", tokens=2),
        assessment(calculations=[calculation("99.960016 Hz", "4000000/40000", "99.960016")]),
        answer("100.000000 Hz", tokens=2),
        assessment(calculations=[calculation("100.000000 Hz", "4000000/40000", "100.000000")]),
    ])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results, events = [], []
    code = await cli.run_once(args, console=False, event_sink=events.append,
                              result_sink=lambda r, c: results.append(r))
    response = results[0]
    assert code == 0 and response["answer"] == "100.000000 Hz"
    assert response["steps"] == 4 and response["turns"] == 2
    assert response["usage"]["input_tokens"] == 10
    assert response["task_acceptance"] == "passed"
    assert [r["passed"] for r in response["delivery_review"]["runs"]] == [False, True]
    assert provider.requests[1].purpose == provider.requests[3].purpose == "delivery-review"
    assert provider.requests[1].tools == []
    assert provider.requests[1].max_output_tokens is None
    assert "100" in provider.requests[2].messages[-1].content
    assert provider.requests[2].messages[-1].source == {"kind": "completion-check"}
    assert not any(isinstance(e, AssistantTextDelta) and '"issues"' in e.text for e in events)
    delivery = json.loads((tmp_path / "delivery/delivery.json").read_text(encoding="utf-8"))
    assert delivery["delivery_review"]["status"] == delivery["task_acceptance"] == "passed"


async def test_failed_host_final_check_reaches_agent_without_it_calling_verify(
    tmp_path, monkeypatch,
):
    args = options(tmp_path)
    checker = tmp_path / "check.py"
    checker.write_text("import json,sys\nx=json.load(open('settings.json'))['duty']\n"
                       "print(f'expected=40 actual={x}')\nsys.exit(x != 40)", encoding="utf-8")
    config = tmp_path / "verify.json"
    config.write_text(json.dumps({"command": ["{python}", str(checker)]}), encoding="utf-8")
    args.verification = config
    provider = MockProvider([answer("done"), AssistantTurn(Message("assistant", tool_calls=[
        ToolCall("repair", "edit_file", {"path": "settings.json", "old_text": "30",
                                         "new_text": "40"})]), "tool_calls"), answer("fixed")])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    code = await cli.run_once(args, console=False, result_sink=lambda r, c: results.append(r))
    assert code == 0
    assert "expected=40 actual=30" in provider.requests[1].messages[-1].content
    assert [r["passed"] for r in results[0]["verification"]["runs"]] == [False, True]


async def test_review_repair_limit_and_step_budget_do_not_silently_pass(tmp_path, monkeypatch):
    args = options(tmp_path, "--delivery-review", "--completion-repairs", "0")
    provider = MockProvider([answer("bad"), assessment(claims=[{
        "location": "answer", "quote": "bad", "support": "unknown", "evidence": []}])])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    assert await cli.run_once(args, console=False,
                              result_sink=lambda r, c: results.append(r)) == cli.EXIT_VERIFICATION
    assert len(provider.requests) == 2
    assert results[0]["task_acceptance"] == "failed"
    args.delivery_dir = tmp_path / "second-delivery"
    args.max_steps = 1
    provider = MockProvider([answer("candidate")])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    assert await cli.run_once(args, console=False) == cli.EXIT_BUDGET
    assert len(provider.requests) == 1


async def test_source_review_sees_actual_diff_and_rejects_unresolved_or_changed_revision(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / "SOURCES.md"
    path.write_text("The table lists 115200.\n", encoding="utf-8")
    delivery = DeliveryRecorder(workspace, tmp_path / "delivery", state_dir=tmp_path / "state")
    path.write_text("The table only lists 115200. No 57600.\n", encoding="utf-8")
    check = DeliveryCompletion(delivery, None, "change baud", review=True)
    _, request = await check.prepare([Message("assistant", "No 57600.")])
    assert "only lists" in request.messages[-1].content
    assert "tool" not in {m.role for m in request.messages}
    result = assessment(claims=[{"location": "SOURCES.md", "quote": "No 57600.",
                                "support": "unknown", "evidence": []}])
    assert "unknown" in check.finish(result).feedback
    await check.prepare([Message("assistant", "100 Hz")])
    path.write_text("changed concurrently", encoding="utf-8")
    assert "Project changed" in check.finish(assessment()).error
    assert check.report()["status"] == "unverified"


async def test_review_keeps_returned_evidence_and_uses_current_answer_even_when_empty(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    recorder = DeliveryRecorder(workspace, tmp_path / "delivery", state_dir=tmp_path / "state")
    check = DeliveryCompletion(recorder, None, "new task", review=True)
    evidence = "returned specification " * 6000 + "| 57600 | 4 |"
    messages = [Message("assistant", "old answer", tool_calls=[
        ToolCall("source", "search_spec", {})]),
        Message("tool", evidence, tool_call_id="source", name="search_spec"),
        Message("user", "new task"), Message("assistant", "")]
    _, request = await check.prepare(messages)
    data = json.loads(request.messages[-1].content)
    assert data["candidate_answer"] == ""
    assert data["observations"][0]["content"] == evidence
    assert request.max_output_tokens is None


def test_exact_decimal_expression():
    assert arithmetic("0.1 + 0.2") == Decimal("0.3")


def test_task_premise_and_conditional_plan_are_not_missing_spec_evidence():
    claims = [
        {"location": "answer", "quote": "32MHz", "kind": "premise", "support": "supported",
         "evidence": [{"call_id": "task", "quote": "Use 32MHz"}]},
        {"location": "answer", "quote": "assuming PR+1", "kind": "assumption",
         "support": "unknown", "evidence": []},
    ]
    assert not validate_review({"issues": ["Also compare another plan"],
                               "calculations": [], "claims": claims},
                              {"answer": "32MHz, assuming PR+1"},
                              {"task": {"name": "user", "content": "Use 32MHz"}})


def test_unicode_minus_and_grouped_number_are_valid_rounding():
    data = {"issues": [], "claims": [], "calculations": [
        calculation("−0.08 %", "(32000000/556-57600)/57600*100", "-0.08"),
        calculation("57,553.96 bps", "32000000/556", "57553.96"),
    ]}
    assert not validate_review(data, {"answer": "−0.08 %; 57,553.96 bps"}, {})


def test_observed_table_cell_refutes_absence_even_if_reviewer_marks_supported():
    source = {"name": "search_spec", "content": "| baud | divider |\n| 57600 | 4 |"}
    row = {"location": "answer", "quote": "no 57600 row", "support": "supported",
           "evidence": [{"call_id": "actual", "quote": "| baud | divider |"}],
           "table_cell": {"value": "57600", "present": False}}
    issues = validate_review({"issues": [], "calculations": [], "claims": [row]},
                             {"answer": "no 57600 row"}, {"actual": source})
    assert "contradicted" in issues[0]


async def test_candidate_review_error_and_project_change_are_not_success(tmp_path, monkeypatch):
    args = options(tmp_path, "--delivery-review", "--completion-repairs", "0")
    provider = MockProvider([answer("candidate"), answer("{incomplete"), answer("{incomplete")])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    assert await cli.run_once(args, console=False,
                              result_sink=lambda r, c: results.append(r)) == cli.EXIT_VERIFICATION
    assert results[0]["delivery_review"]["status"] == "unverified"
    assert results[0]["turns"] == 1
    assert all(r.purpose == "delivery-review" for r in provider.requests[1:])


async def test_cancellation_during_review_closes_stream_and_turn(tmp_path, monkeypatch):
    args = options(tmp_path, "--delivery-review")
    entered, cancelled, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Provider:
        async def generate_stream(self, request):
            if request.purpose != "delivery-review":
                for chunk in chunks_for_turn(answer("candidate")):
                    yield chunk
                return
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: Provider())
    results = []
    task = asyncio.create_task(cli.run_once(
        args, console=False, cancel_event=cancelled, result_sink=lambda r, c: results.append(r),
    ))
    await asyncio.wait_for(entered.wait(), 2)
    cancelled.set()
    assert await asyncio.wait_for(task, 2) == cli.EXIT_FAILED
    assert closed.is_set() and results[0]["status"] == "aborted"
    lines = (tmp_path / "session.jsonl").read_text(encoding="utf-8").splitlines()
    entries = [json.loads(s) for s in lines]
    assert entries[-1]["event"]["status"] == "aborted"


async def test_bad_reviewer_quote_does_not_erase_confirmed_numeric_failure(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    recorder = DeliveryRecorder(workspace, tmp_path / "delivery", state_dir=tmp_path / "state")
    check = DeliveryCompletion(recorder, None, "calculate", review=True)
    await check.prepare([Message("assistant", "99.960016 Hz")])
    payload = {"issues": [],
               "calculations": [calculation("99.960016 Hz", "4000000/40000", "99.960016")],
               "claims": [{"location": "answer", "quote": "invented quotation"}]}
    feedback = check.finish(answer(json.dumps(payload))).feedback
    assert "= 100; reported 99.960016" in feedback
    assert check.report()["runs"][-1]["review_errors"]


async def test_review_includes_manifest_and_history_even_when_files_changed(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    path = workspace / "settings.json"
    path.write_text('{"duty":30}', encoding="utf-8")
    recorder = DeliveryRecorder(workspace, tmp_path / "delivery", state_dir=tmp_path / "state")
    path.write_text('{"duty":40}', encoding="utf-8")
    recorder.tools.append({"call_id": "fresh", "name": "custom_host_check",
                           "content": "current check passed", "is_error": False})
    check = DeliveryCompletion(recorder, None, "maintain", review=True)
    messages = [
        Message("user", "maintain"),
        Message("assistant", tool_calls=[ToolCall("old", "read_file", {})]),
        Message("tool", '{"duty":30}', tool_call_id="old"),
        Message("assistant", tool_calls=[ToolCall("manifest", "check_project_manifest", {})]),
        Message("tool", '{"ok":true}', tool_call_id="manifest"),
        Message("user", "maintain"), Message("assistant", "done"),
    ]
    _, request = await check.prepare(messages)
    data = json.loads(request.messages[-1].content)
    returned = {r["call_id"]: r for r in data["observations"]}
    assert returned["old"]["content"] == '{"duty":30}'
    assert returned["manifest"]["content"] == '{"ok":true}'
    assert not returned["old"]["current_invocation"]
    assert returned["fresh"]["current_invocation"]
    assert '"duty":40' in data["changed_files_diff"]


def test_workspace_and_execution_claims_use_actual_tools_without_rag():
    claims = [
        {"location": "answer", "quote": "timer unused", "kind": "project",
         "support": "supported", "evidence": [{"call_id": "scan", "quote": "0 matches"}]},
        {"location": "answer", "quote": "manifest passed", "kind": "execution",
         "support": "supported", "evidence": [{"call_id": "check", "quote": '"ok":true'}]},
    ]
    sources = {"scan": {"name": "find_symbols", "content": "0 matches"},
               "check": {"name": "check_project_manifest", "content": '{"ok":true}'}}
    locations = {"answer": "timer unused; manifest passed"}
    assert not validate_review({"issues": [], "calculations": [], "claims": claims},
                               locations, sources)
    claims[0]["kind"] = "spec"
    with pytest.raises(ValueError, match="project/execution"):
        validate_review({"issues": [], "calculations": [], "claims": claims}, locations, sources)


def test_error_result_can_refute_an_execution_claim_without_being_spec_evidence():
    row = {"location": "answer", "quote": "build passed", "kind": "execution",
           "support": "unsupported", "evidence": [{"call_id": "build", "quote": "exit=1"}]}
    issues = validate_review({"issues": [], "calculations": [], "claims": [row]},
                             {"answer": "build passed"},
                             {"build": {"name": "run_command", "content": "exit=1",
                                        "is_error": True}})
    assert issues == ["answer: unsupported execution claim: build passed"]


async def test_reviewer_correction_does_not_spend_agent_repair_turn(tmp_path, monkeypatch):
    args = options(tmp_path, "--delivery-review", "--completion-repairs", "1")
    provider = MockProvider([
        answer("99.960016 Hz", tokens=2),
        assessment(calculations=[calculation("invented excerpt", "100", "100")]),
        assessment(calculations=[calculation("99.960016 Hz", "4000000/40000", "99.960016")]),
        answer("100.000000 Hz", tokens=2),
        assessment(calculations=[calculation("100.000000 Hz", "4000000/40000", "100.000000")]),
    ])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    assert await cli.run_once(args, console=False,
                              result_sink=lambda r, c: results.append(r)) == 0
    r = results[0]
    assert r["turns"] == 2 and r["steps"] == 5 and r["usage"]["input_tokens"] == 13
    assert provider.requests[2].purpose == "delivery-review"
    assert provider.requests[2].messages[-1].source == {"kind": "review-protocol"}
    assert "calculations[0]" in provider.requests[2].messages[-1].content
    assert "= 100; reported 99.960016" in provider.requests[3].messages[-1].content
    assert "Review protocol" not in provider.requests[3].messages[-1].content
    assert [v["status"] for v in r["delivery_review"]["runs"]] == [
        "unverified", "failed", "passed",
    ]


async def test_exhausted_reviewer_repair_keeps_candidate_and_never_restarts_agent(
    tmp_path, monkeypatch,
):
    args = options(tmp_path, "--delivery-review")
    bad = assessment(claims=[{"location": "answer", "quote": "invented"}])
    provider = MockProvider([answer("candidate", tokens=2), bad, bad])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    assert await cli.run_once(args, console=False,
                              result_sink=lambda r, c: results.append(r)) == cli.EXIT_VERIFICATION
    assert len(provider.requests) == 3
    r = results[0]
    assert r["answer"] == "candidate" and r["turns"] == 1
    assert r["delivery_review"]["status"] == "unverified"
    assert r["usage"]["input_tokens"] == 8
    assert all(req.purpose == "delivery-review" and req.max_output_tokens is None
               for req in provider.requests[1:])


async def test_reviewer_correction_obeys_shared_step_budget(tmp_path, monkeypatch):
    args = options(tmp_path, "--delivery-review", "--max-steps", "2")
    provider = MockProvider([answer("candidate"), answer("not JSON")])
    monkeypatch.setattr(cli, "OpenAiCompatibleProvider", lambda **_: provider)
    results = []
    assert await cli.run_once(args, console=False,
                              result_sink=lambda r, c: results.append(r)) == cli.EXIT_BUDGET
    assert len(provider.requests) == 2 and results[0]["turns"] == 1
    assert results[0]["delivery_review"]["status"] == "unverified"
