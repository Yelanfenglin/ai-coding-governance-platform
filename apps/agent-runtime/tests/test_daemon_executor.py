from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from app.daemon.config import DaemonConfig
from app.daemon.executor import build_args, execute_offer, offer_args
from app.daemon.journal import Journal


def _factory(tmp_path: Path):
    def factory(offer: dict) -> argparse.Namespace:
        return build_args(
            prompt=str(offer.get("prompt", "noop")),
            workspace=tmp_path,
            state_dir=tmp_path / ".state",
            model="test-model",
            base_url="http://127.0.0.1:9",
        )

    return factory


def test_build_args_reuses_cli_parser(tmp_path: Path) -> None:
    args = build_args(
        prompt="hello",
        workspace=tmp_path,
        state_dir=tmp_path / ".state",
        model="m",
        base_url="http://127.0.0.1:9",
        api_key="k",
    )
    assert args.question == "hello"
    assert Path(args.workspace) == tmp_path
    assert args.model == "m"
    assert args.base_url == "http://127.0.0.1:9"
    assert args.api_key == "k"
    assert args.no_memory is True


async def test_execute_offer_runs_runner_and_marks_finished(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    seen: dict[str, object] = {}

    async def runner(args, *, event_sink=None, result_sink=None, cancel_event=None, console=True):
        seen["question"] = args.question
        seen["console"] = console
        seen["cancel_event"] = cancel_event
        return 0

    cancel_event = object()
    result = await execute_offer(
        journal,
        {"assignment_id": "a-1", "prompt": "do work"},
        args_factory=_factory(tmp_path),
        runner=runner,
        cancel_event=cancel_event,
    )
    assert result["status"] == "finished" and result["exit_code"] == 0
    assert journal.load("a-1")["state"] == "finished"
    assert seen == {"question": "do work", "console": False, "cancel_event": cancel_event}


async def test_duplicate_offer_does_not_run_twice(tmp_path: Path) -> None:
    journal = Journal(tmp_path)
    runs: list[int] = []

    async def runner(*_args, **_kwargs) -> int:
        runs.append(1)
        return 0

    offer = {"assignment_id": "a-1", "prompt": "p"}
    first = await execute_offer(journal, offer, args_factory=_factory(tmp_path), runner=runner)
    second = await execute_offer(journal, offer, args_factory=_factory(tmp_path), runner=runner)
    assert first["status"] == "finished"
    assert second["status"] == "duplicate"
    assert len(runs) == 1


async def test_nonzero_exit_marks_failed(tmp_path: Path) -> None:
    journal = Journal(tmp_path)

    async def runner(*_args, **_kwargs) -> int:
        return 2

    result = await execute_offer(
        journal, {"assignment_id": "a-1", "prompt": "p"},
        args_factory=_factory(tmp_path), runner=runner,
    )
    assert result["status"] == "failed"
    assert journal.load("a-1")["state"] == "failed"


async def test_runner_exception_marks_failed_then_reraises(tmp_path: Path) -> None:
    journal = Journal(tmp_path)

    async def runner(*_args, **_kwargs) -> int:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await execute_offer(
            journal, {"assignment_id": "a-1", "prompt": "p"},
            args_factory=_factory(tmp_path), runner=runner,
        )
    record = journal.load("a-1")
    assert record["state"] == "failed"
    assert record["error"] == "RuntimeError"


def test_offer_args_uses_host_verification_and_delivery_directory(tmp_path: Path) -> None:
    config = DaemonConfig(
        ws_url="ws://localhost/ws/devices", device_id="device", private_key=b"x" * 32,
        journal_dir=tmp_path / "journal", workspace=tmp_path / "workspace",
        verification=tmp_path / "host-check.json",
    )
    args = offer_args(config, {"assignment_id": "a-1", "prompt": "repair",
                               "workspace": str(tmp_path / "untrusted")})
    assert Path(args.workspace) == config.workspace
    assert args.verification == config.verification
    assert args.delivery_dir == config.journal_dir / "deliveries" / "a-1"


async def test_task_finished_follows_host_result_and_delivery_record(tmp_path: Path) -> None:
    journal = Journal(tmp_path / "journal")
    delivery = tmp_path / "delivery.json"
    events = []

    async def runner(_args, *, result_sink, event_sink, **_kwargs):
        event_sink({"type": "TurnFinished"})
        delivery.write_text('{"verification":"passed"}', encoding="utf-8")
        result_sink({"verification": {"status": "passed"}, "delivery": str(delivery)}, 0)
        assert not any(event["type"] == "TaskFinished" for event in events)
        return 0

    def sink(event):
        if event["type"] == "TaskFinished":
            assert delivery.is_file() and journal.load("a-1")["state"] == "finished"
            assert event["response"]["verification"]["status"] == "passed"
        events.append(event)

    await execute_offer(journal, {"assignment_id": "a-1"}, args_factory=_factory(tmp_path),
                        runner=runner, event_sink=sink)
    assert [event["type"] for event in events] == ["TurnFinished", "TaskFinished"]
