"""Prepare declared task inputs, including explicit seeded regressions."""
from __future__ import annotations

import json
from pathlib import Path

from app.delivery import project_files


def initial_files(case_path: Path) -> dict[Path, bytes]:
    case = json.loads(case_path.read_text(encoding="utf-8"))
    seed = (case_path.parent / case["seed"]).resolve()
    if not seed.is_dir():
        raise ValueError(f"missing task seed: {seed}")
    files = project_files(seed)
    for change in case.get("seed_changes", []):
        name = Path(change["path"])
        if name.is_absolute() or ".." in name.parts or name not in files:
            raise ValueError(f"seed change must name an existing fixture file: {name}")
        text = files[name].decode("utf-8").replace("\r\n", "\n")
        if not change["old"] or text.count(change["old"]) != 1:
            raise ValueError(f"seed change must match exactly once: {name}")
        files[name] = text.replace(change["old"], change["new"], 1).encode("utf-8")
    return files


def prepare_case(case_path: Path, workspace: Path) -> dict:
    case_path, workspace = case_path.resolve(), workspace.resolve()
    case = json.loads(case_path.read_text(encoding="utf-8"))
    seed = (case_path.parent / case["seed"]).resolve()
    if workspace.is_relative_to(seed):
        raise ValueError("prepared workspace must be outside its fixture")
    files = initial_files(case_path)
    workspace.mkdir(parents=True, exist_ok=False)
    for name, raw in files.items():
        target = workspace / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return {"id": case["id"], "workspace": str(workspace), "model_calls": 0}
