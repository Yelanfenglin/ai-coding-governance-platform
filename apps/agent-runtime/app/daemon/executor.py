"""offer -> run_once 的映射（D6）。

不重写执行循环：用 `cli.build_parser()` 构造与 CLI 完全一致的 Namespace，
再调用既有的 `cli.run_once`，这样 daemon 与手工 CLI 走同一条执行路径。

时序（跨 ws_client 与本模块）：
    offer 到达
      -> journal.record_offer()            # 先 fsync，防 claim 后崩溃丢记录
      -> ws_client 发 claim                # 第二步接入
      -> execute_offer()                   # 本模块：构造 args、执行、落终态
      -> 事件按 source_sequence 进 outbox   # 第二步接入
"""

from __future__ import annotations

import argparse
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..cli import build_parser, run_once
from .journal import Journal

Runner = Callable[..., Awaitable[int]]
ArgsFactory = Callable[[dict[str, Any]], argparse.Namespace]


def build_args(
    *,
    prompt: str,
    workspace: Path,
    state_dir: Path,
    model: str,
    base_url: str,
    api_key: str = "",
    extra: list[str] | None = None,
) -> argparse.Namespace:
    """合成 CLI argv 并复用官方 parser，避免手写 Namespace 漏字段。"""
    argv = [
        prompt,
        "--workspace", str(workspace),
        "--state-dir", str(state_dir),
        "--model", model,
        "--base-url", base_url,
        "--no-memory",
    ]
    if api_key:
        argv.extend(["--api-key", api_key])
    argv.extend(extra or [])
    return build_parser().parse_args(argv)


async def execute_offer(
    journal: Journal,
    offer: dict[str, Any],
    *,
    args_factory: ArgsFactory,
    runner: Runner = run_once,
    cancel_event: Any = None,
    event_sink: Callable[[object], None] | None = None,
    result_sink: Callable[[dict, int], None] | None = None,
    already_recorded: bool = False,
) -> dict[str, Any]:
    """执行一个已 claim 的 offer。

    `record_offer` 的 fsync 必须在 claim 之前发生；ws_client 已经记录过时传
    `already_recorded=True`，否则这里会把它误判成重复 offer 而不执行。
    未记录且已存在记录时返回 duplicate，不二次启动执行。
    """
    assignment_id = str(offer["assignment_id"])
    if not already_recorded and not journal.record_offer(offer):
        return {"status": "duplicate", "assignment_id": assignment_id}

    journal.mark(assignment_id, "running")
    try:
        args = args_factory(offer)
        status = await runner(
            args,
            event_sink=event_sink,
            result_sink=result_sink,
            cancel_event=cancel_event,
            console=False,
        )
    except Exception as exc:  # noqa: BLE001 - 终态必须落盘后再抛出
        journal.mark(assignment_id, "failed", error=type(exc).__name__)
        raise

    final = "finished" if int(status) == 0 else "failed"
    journal.mark(assignment_id, final, exit_code=int(status))
    return {"status": final, "assignment_id": assignment_id, "exit_code": int(status)}
