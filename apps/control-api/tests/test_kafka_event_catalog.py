"""K1：事件清单必须与真实调用点对齐（表驱动，防「列了但从不产生」）。"""

from __future__ import annotations

from pathlib import Path

from app.kafka.contracts import SUPPORTED_EVENT_TYPES

APP = Path(__file__).resolve().parents[1] / "app"


def _app_source_without_contracts() -> str:
    chunks: list[str] = []
    for path in APP.rglob("*.py"):
        if path.parent.name == "kafka" and path.name == "contracts.py":
            continue
        chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def test_every_supported_type_is_emitted_by_app_code() -> None:
    source = _app_source_without_contracts()
    missing = sorted(t for t in SUPPORTED_EVENT_TYPES if f'"{t}"' not in source)
    assert not missing, f"listed in Kafka catalog but never emitted: {missing}"


def test_excluded_types_are_not_supported() -> None:
    # prompt_purged 含 Prompt 生命周期信息；daemon 工具事件不自动进 Kafka。
    assert "ticket.prompt_purged" not in SUPPORTED_EVENT_TYPES
    assert "ticket.daemon_event" not in SUPPORTED_EVENT_TYPES


def test_append_ticket_event_is_the_single_choke_point() -> None:
    source = _app_source_without_contracts()
    assert source.count("append_ticket_event(") >= len(SUPPORTED_EVENT_TYPES)
