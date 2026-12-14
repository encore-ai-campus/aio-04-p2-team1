"""서브프로세스 실행 — phosphor Providers.swift의 Shell.run/which 포팅.

PATH 앞에 /opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin을 붙여 GUI
앱처럼 PATH가 빈약한 환경에서도 도구를 찾는다. stdout만 반환하고 stderr는
버린다 — which()는 실행 파일 존재만 본다.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from connector.phosphor.models import ProviderError

PATH_PREFIX_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")
HOME = Path.home()


def _env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = ":".join(PATH_PREFIX_DIRS) + ":" + env.get("PATH", "")
    if extra:
        env.update(extra)
    return env


def run(
    path: str,
    args: list[str],
    *,
    timeout: float = 20.0,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> str:
    """프로세스 1회 실행 — stdout(트림)을 반환. 실패는 ProviderError."""
    try:
        # noqa: S603 — path는 which()/호출부가 결정한 로컬 CLI 경로이며
        # shell=True가 아닌 인자 리스트 실행이다.
        proc = subprocess.run(  # noqa: S603
            [path, *args],
            capture_output=True,
            timeout=timeout,
            env=_env(env),
            cwd=str(cwd) if cwd is not None else None,
            check=False,
        )
    except FileNotFoundError:
        raise ProviderError.not_configured(f"cannot run {path}") from None
    except subprocess.TimeoutExpired:
        name = Path(path).name
        raise ProviderError.not_configured(f"{name} timed out") from None
    except OSError as e:
        raise ProviderError.not_configured(f"cannot run {path}: {e}") from None
    if proc.returncode != 0:
        name = Path(path).name
        raise ProviderError.not_configured(f"{name} exited {proc.returncode}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def which(
    name: str,
    extra: list[str] | tuple[str, ...] = (),
    *,
    home: Path | None = None,
) -> str | None:
    """실행 파일 절대경로 — extra 후보 + 고정 설치 경로 순으로 탐색."""
    home = home or HOME
    candidates = list(extra) + [
        f"/opt/homebrew/bin/{name}",
        f"/usr/local/bin/{name}",
        f"{home}/.homebrew/bin/{name}",
        f"{home}/.local/bin/{name}",
        f"{home}/bin/{name}",
    ]
    # PATH에 있는지도 확인 — which()는 Swift와 달리 PATH 검색도 한다
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    found = shutil.which(name)
    return found
