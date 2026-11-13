"""CI 守卫：control-api 与 daemon 的协议常量必须同步。

两个 app 是独立包，无法共享常量文件；静态比对避免「服务端升到 v3、daemon 还发 v2」
这种滚动发布期最容易出现的漂移。capabilities 的 N-1 基线由 pytest 回归测试覆盖。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    ROOT / "apps" / "control-api" / "app" / "protocol.py",
    ROOT / "apps" / "agent-runtime" / "app" / "daemon" / "protocol.py",
)
NAMES = ("PROTOCOL_VERSION", "MIN_SUPPORTED_PROTOCOL_VERSION")


def _const(path: Path, name: str) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return int(ast.literal_eval(node.value))
    raise KeyError(f"{name} not found in {path}")


def main() -> int:
    values = {name: [_const(path, name) for path in FILES] for name in NAMES}
    drifted = {name: found for name, found in values.items() if len(set(found)) != 1}
    if drifted:
        for name, found in drifted.items():
            print(f"FAIL  {name}: {found}", file=sys.stderr)
        return 1
    summary = ", ".join(f"{name}={found[0]}" for name, found in values.items())
    print(f"protocol sync OK: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
