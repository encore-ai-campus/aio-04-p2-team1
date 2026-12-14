"""계층 경계 강제 — spec 008 FR-002/독립성.

store → services/api/workers 역참조 금지, services → api 역참조 금지.
api는 최상위 계층으로 services/store를 import할 수 있다.
신규 위반 추가 시 이 테스트가 실패한다 — 위반이 불가피하면
먼저 계층 설계를 재검토할 것.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "agentcenter"

# 계층 → import 금지 대상 접두사
FORBIDDEN = {
    "store": ("agentcenter.api", "agentcenter.services", "agentcenter.workers"),
    "services": ("agentcenter.api",),
    "workers": ("agentcenter.api",),
    "ops": ("agentcenter.api",),
}


def _resolve(module: str | None, level: int, pkg: str) -> str:
    """상대 import를 절대 모듈 경로로 해석."""
    if not level:
        return module or ""
    parts = pkg.split(".")
    base = parts[: len(parts) - level + 1] if level <= len(parts) else []
    return ".".join(base + ([module] if module else []))


def _imports(path: Path) -> set[str]:
    pkg = ".".join(path.relative_to(SRC).with_suffix("").parts[:-1])
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.add(_resolve(node.module, node.level, pkg))
    return out


def test_layer_boundaries() -> None:
    violations: list[str] = []
    for layer, banned in FORBIDDEN.items():
        for path in (SRC / layer).rglob("*.py"):
            for mod in _imports(path):
                if any(mod == b or mod.startswith(b + ".") for b in banned):
                    violations.append(f"{path.relative_to(SRC)} -> {mod}")
    assert not violations, "계층 위반 import:\n" + "\n".join(violations)
