"""tests/unit 공용 — 리포 루트를 sys.path에 추가해 connector 패키지를
import 가능하게 한다(connector는 src/agentcenter와 별개 배포 단위라
hatch wheel에도 없고, pyproject pythonpath 설정도 없다)."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
