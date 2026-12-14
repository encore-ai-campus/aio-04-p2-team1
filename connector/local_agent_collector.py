"""로컬 호스트 에이전트 하트비트 수집기 — agentcenter 독립 실행형 커넥터.

이 프로그램은 "이 머신의 AI 에이전트가 지금 살아있는가"를 주기적으로
서버에 보고한다. 수집 원천은 두 갈래다:

1. 세션 소스 스캔 — 기존 도구 커넥터와 동일한 스캔 함수를 재사용한다
   (``connector/{claude_code,codex,gemini,devin}_collector.py``의
   scan_*). 각 소스의 "살아있는 세션" 판정(파일 mtime ≤ ENDED_SECONDS)
   을 그대로 따르므로 판정 의미론이 전용 커넥터와 일치한다. 세션 이벤트는
   원래 도구의 client_name/provider_family/surface/evidence를 유지해
   보낸다 — 서버가 (org, machine, client_name, external_session_id)로
   해석하므로 전용 커넥터와 같은 agent/session/run에 귀속된다.
   추가로 ``connector/local_session_sources.py``의 SQLite 소스
   (opencode/goose/crush)도 같은 계약으로 스캔한다.

   커버리지 정리 — 세션 스캔 대상: claude, codex, gemini, devin,
   opencode, goose, crush. 프로세스 스캔으로만 감지되는 도구(세션
   포맷이 불투명하거나 중앙 저장소가 없음): amp(스레드 JSON 대용량
   단일 문서), cursor-agent, plandex, aider(프로젝트별
   .aider.chat.history.md), continue, cline — 이들은 doing의 procs
   요약으로만 관측된다.
2. 프로세스 스캔 — ``scan_agent_process_details()``가 /proc(Linux) 또는
   ``ps -axo``(기타)로 실행 중인 에이전트 CLI를 best-effort 수집한다.
   argv는 읽지 않는다(comm만 — 프롬프트 등 인자 유출 방지). 지표는
   Linux에서 /proc/<pid>/stat·status·meminfo, 그 외에서 ps %cpu/%mem/
   rss/etime으로 채운다(모두 best-effort, 실패 시 None). Linux에서는
   /proc/<pid>/cwd 심링크의 **basename만** 읽어 프로젝트 문맥으로 쓰고
   전체 경로는 절대 수집하지 않는다(프라이버시).

또한 매 스캔마다 "호스트 세션"(``local:host:<hostname>``)을 항상
반환한다 — 세션이 0개여도 존재하므로 session_started 1회 후
heartbeat 주기마다 run_state_changed가 emit되어, 서버에서 "이 머신의
에이전트 모니터가 T 시각에 살아있다"를 Run으로 관측할 수 있다.
``doing``에는 도구별 세션 수와 감지된 프로세스 요약(cpu/mem/etime,
프로젝트 basename, 장기 실행 표시)이 들어가 세션 이벤트 사이의 공백에서도
호스트 상태가 갱신된다. 장기 실행 판정은 세션별 "running 지속 시작
시각"을 ``<state stem>_local.json``(state.json과 같은 atomic write
패턴의 별도 소형 상태 파일 — 공통 CollectorState 스키마는 건드리지
않는다)에 영속해 재시작 후에도 유지된다. 여기에 더해
``CollectorHTTP.post_heartbeat``가 POST /api/v1/heartbeats를 주기적으로
보내 커넥터 credential이 바인딩된 machine의 connector-mode agent
연결 상태(online/stale/offline)를 서버가 갱신하게 한다.

호스트 헬스/활동 신호:

- ``AGENTCENTER_LOCAL_HEALTH_SECONDS``(기본 300, 0 이하이면 해제)
  주기로 호스트 세션에 ``custom:host_metric`` 이벤트를 emit한다 —
  서버는 미지 type을 이벤트 이력으로만 저장하므로(투영 없음) 이
  이벤트는 호스트 세션에 귀속된 관측 이력이다. payload.metrics에는
  load/cpu/mem/disk 지표가 들어간다(stdlib만 사용, best-effort).
- ``AGENTCENTER_LOCAL_ACTIVITY``(기본 on, "off"이면 해제) — 각
  세션의 scanner 산출 ``event_at``(파일 mtime/DB 행 시각)이 이전
  스캔 대비 전진한 세션을 "active"로 집계해 호스트 doing에
  ``active <tool>×N`` 형태로 표시한다. 파일 콘텐츠는 읽지 않는다.

설계 결정:

- usage_reported는 기본적으로 emit하지 않는다 — 스냅샷의 토큰/요청/도구
  카운터를 모두 None으로 내려 usage 델타 계산을 비활성화한다. 사용량
  계량은 전용 커넥터가 단일 소유자이며, 이 수집기가 같이 내면 서버
  합산이 이중 계산된다. 전용 커넥터를 끄고 이 수집기가 계량을 넘겨받는
  소스만 AGENTCENTER_LOCAL_USAGE_SOURCES(쉼표 목록, 예: claude)에 적는다 —
  목록의 소스만 토큰 카운터를 유지해 usage_reported를 내며 나머지는
  계속 억제된다. 같은 소스를 전용 커넥터와 동시에 계량하면 이중 집계다.
- 세션 키는 ``<tool>:<원래 session_key>``로 내부 네임스페이스를 둔다
  (도구 간 키 충돌 방지). 이벤트 payload의 session_id/run_id는 원래
  키로 되돌려 보낸다 — 서버 측 세션 식별자가 전용 커넥터와 동일하다.
- 소스 디렉터리는 전용 커넥터와 같은 env(CLAUDE_PROJECTS_DIR,
  CODEX_SESSIONS_DIR, GEMINI_CONVERSATIONS_DIR, DEVIN_DATA_DIR)를
  공유한다 — 운영자가 경로를 한 번만 설정하면 된다.

실행::

    uv run python connector/local_agent_collector.py
    # 또는
    python -m connector.local_agent_collector
    # 일회성 상태 리포트(루프·락·이벤트 emit 없이 종료, env 불필요):
    python -m connector.local_agent_collector --status

필요 env: AGENTCENTER_BASE_URL, AGENTCENTER_CONNECTOR_TOKEN.
선택 env: AGENTCENTER_LOCAL_AGENT_ENV(env 파일 경로),
AGENTCENTER_LOCAL_STATE_PATH, AGENTCENTER_LOCAL_POLL_SECONDS(기본 30),
AGENTCENTER_LOCAL_HEARTBEAT_SECONDS(기본 60), AGENTCENTER_LOCAL_MAX_SESSIONS,
AGENTCENTER_LOCAL_SOURCES(쉼표 목록: claude,codex,gemini,devin,opencode,
goose,crush,omp),
AGENTCENTER_LOCAL_USAGE_SOURCES(이 수집기가 usage를 계량할 소스 목록,
기본 비어 있음 = 전부 억제),
AGENTCENTER_LOCAL_PROCESS_NAMES(쉼표 목록, "none"이면 프로세스 스캔 해제),
AGENTCENTER_LOCAL_PROCESS_METRICS("off"이면 cpu/mem/etime 수집 해제),
AGENTCENTER_LOCAL_COLLECT_CWD("off"이면 /proc cwd basename 수집 해제),
AGENTCENTER_LOCAL_LONG_RUNNING_HOURS(기본 4, 이 시간 이상 running 지속
세션의 doing에 "⚠Nh+" 표시 — "off"/0 이하이면 해제),
AGENTCENTER_LOCAL_HOST_LABEL(호스트 세션 제목에 붙는 사람용 머신 라벨),
AGENTCENTER_LOCAL_NOTIFY(off면 로컬 장애 알림 해제),
AGENTCENTER_LOCAL_NOTIFY_AFTER(연속 POST 실패 알림 임계, 기본 5),
AGENTCENTER_LOCAL_LOG_PATH(기동 시 로테이션 대상 로그, 기본 <state_dir>/collector.log),
AGENTCENTER_LOCAL_LOG_MAX_MB(로그 로테이션 상한 MB, 기본 10),
AGENTCENTER_LOCAL_OPENCODE_DIR / AGENTCENTER_LOCAL_GOOSE_DIR /
AGENTCENTER_LOCAL_CRUSH_DIR / AGENTCENTER_LOCAL_OMP_DIR(각 소스 데이터
디렉터리 override),
AGENTCENTER_LOCAL_HEALTH_SECONDS(기본 300, 0 이하이면 host_metric 해제),
AGENTCENTER_LOCAL_ACTIVITY("off"이면 세션 활동 집계 해제),
AGENTCENTER_SKILL_ACTION_SECONDS(스킬 액션 폴링 간격, 기본 60, 0이면 해제),
AGENTCENTER_SKILLS_DIR(스킬 install 대상 기본 디렉터리, 기본 ~/.agents/skills),
AGENTCENTER_SKILL_SYNC_SECONDS(로컬 스킬 인벤토리 sync 주기, 기본 300, 0이면 해제),
AGENTCENTER_SKILL_OPS_SECONDS(로컬 스킬 관리 op 폴링 주기, 기본 5, 0이면 해제),
AGENTCENTER_SKILL_DIRS(스킬 스캔 디렉터리 override, os.pathsep 구분,
`id=/path` 또는 bare path — 미설정 시 ~/.agents·~/.claude·~/.codex·
~/.config/devin skills + <cwd>/.devin/skills).

운영 기능:

- ``--status``: 감지 소스·소스별 세션 수·에이전트 프로세스·호스트 세션 키·
  state 파일 요약·설정(base_url은 호스트명만, 토큰은 절대 출력 안 함)을
  출력하고 종료한다. 인스턴스 락을 잡지 않고 이벤트도 emit하지 않는다.
- 로컬 장애 알림: events/batch·heartbeats POST가 연속
  AGENTCENTER_LOCAL_NOTIFY_AFTER회 실패하면 streak당 1회만 알린다.
  macOS는 osascript notification, 그 외/실패 시 logger.warning.
  문구는 호스트명+오류 유형만 포함(토큰·URL 자격증명 금지).
- 로그 로테이션: 기동 시 collector.log가 AGENTCENTER_LOCAL_LOG_MAX_MB를
  넘으면 ``collector.log.1``로 rename하고 새 파일을 만든다(1세대).

로그에는 토큰·프롬프트·페이로드 원문을 남기지 않는다.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    # `python connector/local_agent_collector.py` 직접 실행 대비 — 리포 루트를
    # sys.path에 추가해 `connector.*` 임포트를 가능하게 한다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connector.adapters.local_agent import LocalAgentAdapter
from connector.collector_common import (
    CollectorEngine,
    SessionSnapshot,
    _clip,
    _env_float,
    _env_int,
    _iso,
    _now_iso,
    acquire_instance_lock,
    load_env_file,
)
from connector.local_session_sources import scan_crush, scan_goose, scan_omp, scan_opencode
from connector.skill_actions import SkillActionRunner
from connector.skill_install_commands import ServerPackageStager, SkillInstallCommandRunner
from connector.skill_inventory import SkillInventorySync, parse_skill_dirs_env
from connector.skill_ops import SkillOpsRunner
from connector.source_registry import TOOL_SPECS

logger = logging.getLogger("agentcenter.local_agent_collector")

# ---------------------------------------------------------------------------
# 소스 정의 — 전용 커넥터의 client_name/identity를 그대로 미러한다.
# 서버는 payload.client_name으로 (org,machine,client_name) agent를 해석하므로
# 같은 값을 쓰면 전용 커넥터와 세션/Run이 합쳐진다.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LocalSource:
    """스캔 소스 1개 — 이름, 디렉터리, 스캐너.

    서버 identity(client_name/provider_family/surface/evidence)는 여기에
    두지 않는다 — 이벤트 identity는 `_TOOL_IDENTITIES`(=_SOURCE_SPECS 미러)가
    단일 기준이며, LocalSource에 복제해 두면 전용 커넥터와 값이 어긋날 때
    조용히 drift한다(실제로 gemini client_name 불일치 사례 발생)."""

    name: str  # 내부 세션키 접두사 (claude|codex|gemini|devin|opencode|goose|crush|omp)
    root: Path
    scanner: Callable[..., Iterable[SessionSnapshot]]


@dataclass(frozen=True)
class _SourceSpec:
    """default_sources()가 env/기본 경로를 해석하기 전의 소스 명세."""

    name: str
    client_name: str
    provider_family: str
    surface: str
    evidence: str
    env_dir: str
    default_dir: Callable[[], Path]
    scanner: Callable[..., Iterable[SessionSnapshot]]


def _registry_source(name: str) -> _SourceSpec:
    """도구 표(source_registry)의 정의로 소스 명세를 만든다 — identity가 갈라지지 않는다."""
    t = TOOL_SPECS[name]
    return _SourceSpec(
        t.name,
        t.client_name,
        t.provider_family,
        t.surface,
        t.evidence,
        t.env_dir,
        t.default_dir,
        t.scanner(),
    )


_SOURCE_SPECS: tuple[_SourceSpec, ...] = (
    # claude/codex/gemini/devin은 전용 수집기와 같은 표(source_registry)에서 가져온다.
    *(_registry_source(n) for n in ("claude", "codex", "gemini", "devin")),
    # 아래 3개는 전용 커넥터가 없는 도구 — identity는 이 수집기가 단독
    # 소유한다(서버에는 client_name 기준 connector-mode agent로 등록).
    _SourceSpec(
        "opencode",
        "opencode",
        "opencode",
        "opencode",
        "opencode",
        "AGENTCENTER_LOCAL_OPENCODE_DIR",
        lambda: Path.home() / ".local" / "share" / "opencode",
        scan_opencode,
    ),
    _SourceSpec(
        "goose",
        "goose",
        "goose",
        "goose-cli",
        "goose-cli",
        "AGENTCENTER_LOCAL_GOOSE_DIR",
        lambda: Path.home() / ".local" / "share" / "goose",
        scan_goose,
    ),
    _SourceSpec(
        "crush",
        "crush",
        "crush",
        "crush-cli",
        "crush-cli",
        "AGENTCENTER_LOCAL_CRUSH_DIR",
        lambda: Path.home() / ".local" / "share" / "crush",
        scan_crush,
    ),
    _SourceSpec(
        "omp",
        "omp",
        "omp",
        "omp-cli",
        "omp-cli",
        "AGENTCENTER_LOCAL_OMP_DIR",
        lambda: Path.home() / ".omp" / "agent",
        scan_omp,
    ),
)

# 내부 세션키 첫 세그먼트(<tool>:<external>) → 서버 identity.
# "local"은 호스트 모니터 세션 전용 pseudo-source다.
_TOOL_IDENTITIES: dict[str, tuple[str, str, str, str]] = {
    s.name: (s.client_name, s.provider_family, s.surface, s.evidence) for s in _SOURCE_SPECS
}
_TOOL_IDENTITIES["local"] = ("local-agent", "local", "local-host", "local-host")

_ALL_SOURCE_NAMES = frozenset(s.name for s in _SOURCE_SPECS)


# ---------------------------------------------------------------------------
# 프로세스 스캔 — best-effort, argv는 읽지 않는다
# ---------------------------------------------------------------------------

# 기본 감지 대상 — comm basename이 이 집합과 정확히 일치할 때만 인정한다.
# 세션 소스가 없는 도구(amp/cursor-agent/plandex/aider/continue/cline)도
# 여기 포함해 프로세스 수준 감지를 제공한다 — doing의 procs 요약으로만
# 관측된다. "cn"(continue CLI)은 너무 흔한 이름이라 제외한다.
_DEFAULT_PROCESS_NAMES = frozenset(
    {
        "claude",
        "codex",
        "gemini",
        "devin",
        "opencode",
        "goose",
        "crush",
        "omp",
        "amp",
        "cursor-agent",
        "plandex",
        "aider",
        "cline",
    }
)
_PROCESS_NAMES_ENV = "AGENTCENTER_LOCAL_PROCESS_NAMES"
_PS_TIMEOUT_SECONDS = 5.0


def _process_names() -> frozenset[str]:
    """감지 대상 프로세스 이름 집합 — env override 또는 기본값.

    AGENTCENTER_LOCAL_PROCESS_NAMES="none"(또는 "off"/"-")이면 프로세스
    스캔을 완전히 끈다. 쉼표 구분, 대소문자 무시."""
    raw = os.environ.get(_PROCESS_NAMES_ENV)
    if raw is None or not raw.strip():
        return _DEFAULT_PROCESS_NAMES
    if raw.strip().lower() in ("none", "off", "-"):
        return frozenset()
    return frozenset(p.strip().lower() for p in raw.split(",") if p.strip())


def _comm_basename(comm: str) -> str:
    """comm 값 → 비교용 basename 소문자."""
    return comm.strip().rsplit("/", 1)[-1].lower()


def _proc_comm_names(root: Path) -> set[str]:
    """/proc/<pid>/comm 전수 — Linux 전용, 서브프로세스 없음."""
    names: set[str] = set()
    try:
        children = list(root.iterdir())
    except OSError:
        return names
    for p in children:
        if not p.name.isdigit():
            continue
        try:
            comm = p.joinpath("comm").read_text(encoding="utf-8", errors="replace")
            names.add(_comm_basename(comm))
        except OSError:
            continue
    return names


def _ps_comm_names() -> set[str]:
    """`ps -axo comm=` — Linux /proc이 없는 플랫폼(macOS 등) 폴백.

    comm(실행 파일명)만 읽고 argv는 절대 수집하지 않는다 — 에이전트 CLI
    인자에 프롬프트·경로가 들어갈 수 있기 때문이다."""
    ps = shutil.which("ps")
    if not ps:
        logger.debug("ps not found — process scan unavailable")
        return set()
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, 읽기 전용 조회
            [ps, "-axo", "comm="],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("ps process scan failed: %s", e)
        return set()
    if proc.returncode != 0:
        logger.debug("ps exited %d — process scan unavailable", proc.returncode)
        return set()
    return {_comm_basename(line) for line in proc.stdout.splitlines() if line.strip()}


def scan_agent_processes(*, proc_root: Path | None = None) -> set[str]:
    """호스트에서 실행 중인 AI 에이전트 CLI 프로세스 이름 집합(best-effort).

    Linux는 ``/proc/<pid>/comm``, 그 외는 ``ps -axo comm=``. comm은 Linux에서
    15자로 truncate될 수 있으나 대상 이름(claude/codex/gemini/devin)은 모두
    짧아 영향이 없다. node/python 래퍼로 뜨는 CLI는 comm이 인터프리터
    이름이라 잡히지 않을 수 있다 — 그 경우 세션 파일 스캔이 보완한다."""
    allowed = _process_names()
    if not allowed:
        return set()
    root = proc_root if proc_root is not None else Path("/proc")
    raw = _proc_comm_names(root) if root.is_dir() else _ps_comm_names()
    return {name for name in raw if name in allowed}


# ---------------------------------------------------------------------------
# 프로세스 상세 지표 — cpu/mem/etime + cwd basename, 모두 best-effort.
# argv는 어떤 경로에서도 읽지 않는다.
# ---------------------------------------------------------------------------

_PROCESS_METRICS_ENV = "AGENTCENTER_LOCAL_PROCESS_METRICS"
_COLLECT_CWD_ENV = "AGENTCENTER_LOCAL_COLLECT_CWD"
_DISABLED_VALUES = frozenset({"off", "none", "0", "false", "-"})


def _env_disabled(name: str) -> bool:
    """env가 명시적 비활성 값(off/none/0/false/-)이면 True."""
    raw = os.environ.get(name)
    return raw is not None and raw.strip().lower() in _DISABLED_VALUES


def _process_metrics_enabled() -> bool:
    """AGENTCENTER_LOCAL_PROCESS_METRICS=off 이면 cpu/mem/etime 생략."""
    return not _env_disabled(_PROCESS_METRICS_ENV)


def _collect_cwd_enabled() -> bool:
    """AGENTCENTER_LOCAL_COLLECT_CWD=off 이면 /proc cwd 수집 생략."""
    return not _env_disabled(_COLLECT_CWD_ENV)


@dataclass(frozen=True)
class AgentProcessInfo:
    """감지된 에이전트 프로세스 1개의 관측치.

    지표는 best-effort — 수집 실패 시 None/빈 문자열로 남고 이름만
    보장된다. ``cwd_base``는 디렉터리 basename만 담는다(전체 경로는
    프라이버시상 절대 저장하지 않는다)."""

    name: str  # allowlist와 매칭된 comm basename
    pid: int = 0
    cpu_pct: float | None = None  # %cpu (프로세스 수명 평균 또는 ps 순간값)
    mem_pct: float | None = None  # %mem
    rss_mb: float | None = None  # 상주 메모리 MB
    etime_seconds: float | None = None  # 경과 시간(초)
    cwd_base: str = ""  # 작업 디렉터리 basename만


def _parse_proc_stat(text: str) -> tuple[int, int, int] | None:
    """/proc/<pid>/stat → (utime_ticks, stime_ticks, starttime_ticks).

    comm 필드는 공백·괄호를 포함할 수 있으므로 마지막 ')' 이후만 파싱한다.
    utime=14·stime=15·starttime=22번째 필드 — ')' 이후 인덱스는 필드번호-3."""
    try:
        rest = text.rsplit(")", 1)[1].split()
        return int(rest[11]), int(rest[12]), int(rest[19])
    except (IndexError, ValueError):
        return None


def _parse_status_rss_kb(text: str) -> int | None:
    """/proc/<pid>/status에서 VmRSS(kB)만 추출."""
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _proc_uptime_seconds(root: Path) -> float | None:
    try:
        return float(root.joinpath("uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _proc_mem_total_kb(root: Path) -> float | None:
    try:
        for line in root.joinpath("meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _clk_tck() -> float:
    """USER_HZ — /proc 시각 필드(jiffies)→초 변환 계수. 실패 시 100."""
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError, AttributeError):
        return 100.0


def _proc_cwd_basename(proc_dir: Path) -> str:
    """/proc/<pid>/cwd 심링크의 basename만 반환 — 전체 경로는 읽어도
    버리고 basename만 남긴다(프라이버시). 심링크가 없거나 권한이 없으면 ""."""
    try:
        target = os.readlink(proc_dir / "cwd")
    except OSError:
        return ""
    base = target.rstrip("/").rsplit("/", 1)[-1]
    # 호스트명과 같은 방식으로 안전 문자만 남기고 길이를 제한한다.
    return "".join(c if c.isalnum() or c in "._-" else "-" for c in base)[:64]


def _parse_ps_etime(text: str) -> float | None:
    """ps etime([[dd-]hh:]mm:ss) → 초. 파싱 실패 시 None."""
    s = text.strip()
    try:
        days = 0.0
        if "-" in s:
            d, _, s = s.partition("-")
            days = float(d) * 86400.0
        parts = s.split(":")
        if len(parts) == 2:
            hours, minutes, seconds = 0.0, float(parts[0]), float(parts[1])
        elif len(parts) == 3:
            hours, minutes, seconds = (
                float(parts[0]),
                float(parts[1]),
                float(parts[2]),
            )
        else:
            return None
        return days + hours * 3600.0 + minutes * 60.0 + seconds
    except ValueError:
        return None


def _parse_ps_detail_line(
    line: str,
) -> tuple[int, float, float, int | None, float | None, str] | None:
    """`ps -axo pid=,%cpu=,%mem=,rss=,etime=,comm=` 1행 파싱.

    comm은 마지막 컬럼이라 공백을 포함해도 된다 — 앞의 5개 필드만
    분리하고 나머지 전체를 comm으로 취한다."""
    parts = line.split(None, 5)
    if len(parts) < 6:
        return None
    try:
        pid = int(parts[0])
        cpu = float(parts[1])
        mem = float(parts[2])
    except ValueError:
        return None
    try:
        rss_kb: int | None = int(parts[3])
    except ValueError:
        rss_kb = None
    return pid, cpu, mem, rss_kb, _parse_ps_etime(parts[4]), parts[5]


def _proc_process_details(
    root: Path,
    allowed: frozenset[str],
    *,
    metrics: bool,
    cwd: bool,
) -> list[AgentProcessInfo]:
    """Linux /proc 경로 — comm으로 allowlist 필터 후 stat/status/cwd 수집."""
    infos: list[AgentProcessInfo] = []
    try:
        children = list(root.iterdir())
    except OSError:
        return infos
    candidates: list[tuple[int, str, Path]] = []
    for p in children:
        if not p.name.isdigit():
            continue
        try:
            comm = p.joinpath("comm").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        name = _comm_basename(comm)
        if name in allowed:
            candidates.append((int(p.name), name, p))
    if not candidates:
        return infos
    uptime_s = _proc_uptime_seconds(root) if metrics else None
    hz = _clk_tck() if metrics else 100.0
    mem_total_kb = _proc_mem_total_kb(root) if metrics else None
    for pid, name, p in candidates:
        cpu_pct: float | None = None
        mem_pct: float | None = None
        rss_mb: float | None = None
        etime_s: float | None = None
        if metrics:
            try:
                stat_text = p.joinpath("stat").read_text(encoding="utf-8", errors="replace")
                stat = _parse_proc_stat(stat_text)
            except OSError:
                stat = None
            if stat is not None and uptime_s is not None:
                utime, stime, starttime = stat
                # 수명 평균 cpu% — 2회 샘플링 없이 /proc만으로 계산 가능한
                # 근사치다(순간 피크는 잡히지 않는다 — 관측 요약용으로 충분).
                elapsed = uptime_s - starttime / hz
                if elapsed > 1.0:
                    cpu_pct = (utime + stime) / hz / elapsed * 100.0
                    etime_s = elapsed
            try:
                rss_kb = _parse_status_rss_kb(
                    p.joinpath("status").read_text(encoding="utf-8", errors="replace")
                )
            except OSError:
                rss_kb = None
            if rss_kb is not None:
                rss_mb = rss_kb / 1024.0
                if mem_total_kb:
                    mem_pct = rss_kb / mem_total_kb * 100.0
        cwd_base = _proc_cwd_basename(p) if cwd else ""
        infos.append(
            AgentProcessInfo(
                name=name,
                pid=pid,
                cpu_pct=cpu_pct,
                mem_pct=mem_pct,
                rss_mb=rss_mb,
                etime_seconds=etime_s,
                cwd_base=cwd_base,
            )
        )
    return infos


def _ps_process_details(allowed: frozenset[str], *, metrics: bool) -> list[AgentProcessInfo]:
    """비Linux ps 경로 — metrics=False면 기존 comm 전용 스캔과 동일."""
    if not metrics:
        return [AgentProcessInfo(name=n) for n in sorted(_ps_comm_names() & allowed)]
    ps = shutil.which("ps")
    if not ps:
        logger.debug("ps not found — process detail scan unavailable")
        return []
    # comm은 마지막 컬럼 — comm 값에 공백이 있어도 앞 5개 필드 파싱이
    # 깨지지 않는다(_parse_ps_detail_line). argv는 절대 요청하지 않는다.
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, 읽기 전용 조회
            [ps, "-axo", "pid=,%cpu=,%mem=,rss=,etime=,comm="],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("ps process detail scan failed: %s", e)
        return []
    if proc.returncode != 0:
        logger.debug("ps exited %d — process detail scan unavailable", proc.returncode)
        return []
    infos: list[AgentProcessInfo] = []
    for line in proc.stdout.splitlines():
        row = _parse_ps_detail_line(line)
        if row is None:
            continue
        pid, cpu, mem, rss_kb, etime, comm = row
        name = _comm_basename(comm)
        if name not in allowed:
            continue
        infos.append(
            AgentProcessInfo(
                name=name,
                pid=pid,
                cpu_pct=cpu,
                mem_pct=mem,
                rss_mb=(rss_kb / 1024.0) if rss_kb is not None else None,
                etime_seconds=etime,
            )
        )
    return infos


def scan_agent_process_details(*, proc_root: Path | None = None) -> list[AgentProcessInfo]:
    """실행 중인 에이전트 CLI의 이름+지표 목록(best-effort, argv 미수집).

    allowlist(AGENTCENTER_LOCAL_PROCESS_NAMES)와 정확히 일치하는 comm만
    반환한다. Linux는 /proc, 그 외는 ps. 지표/cwd는 env로 각각 해제 가능
    (AGENTCENTER_LOCAL_PROCESS_METRICS, AGENTCENTER_LOCAL_COLLECT_CWD)."""
    allowed = _process_names()
    if not allowed:
        return []
    metrics = _process_metrics_enabled()
    cwd = _collect_cwd_enabled()
    root = proc_root if proc_root is not None else Path("/proc")
    if root.is_dir():
        return _proc_process_details(root, allowed, metrics=metrics, cwd=cwd)
    return _ps_process_details(allowed, metrics=metrics)


# doing 텍스트 요약용 상한 — doing 전체가 80자로 clip되므로 각 부분을
# 짧게 유지한다.
_PROC_SUMMARY_MAX_NAMES = 6
_PROJECT_MAX_NAMES = 4
_PROJECT_NAME_MAX = 24


def _format_process_summary(infos: list[AgentProcessInfo]) -> str:
    """이름별 그룹 요약 — "claude×2(cpu 12% mem 340MB) codex×1" 형태.

    지표가 하나도 없는 이름은 괄호 없이 이름×개수만 남긴다. 개수가
    아닌 합계로 표시한다(top 관례 — 멀티코어에서 cpu% 합은 100을 넘을 수
    있다)."""
    groups: dict[str, list[AgentProcessInfo]] = {}
    for info in infos:
        groups.setdefault(info.name, []).append(info)
    parts: list[str] = []
    for name in sorted(groups):
        members = groups[name]
        seg = f"{name}×{len(members)}"
        cpus = [i.cpu_pct for i in members if i.cpu_pct is not None]
        mem_mbs = [i.rss_mb for i in members if i.rss_mb is not None]
        mem_pcts = [i.mem_pct for i in members if i.mem_pct is not None]
        bits: list[str] = []
        if cpus:
            bits.append(f"cpu {sum(cpus):.0f}%")
        if mem_mbs:
            bits.append(f"mem {sum(mem_mbs):.0f}MB")
        elif mem_pcts:
            bits.append(f"mem {sum(mem_pcts):.0f}%")
        if bits:
            seg += f"({' '.join(bits)})"
        parts.append(seg)
        if len(parts) >= _PROC_SUMMARY_MAX_NAMES:
            break
    return " ".join(parts)


def _project_basenames(infos: list[AgentProcessInfo]) -> list[str]:
    """감지 프로세스의 cwd basename 집합 — 중복 제거·순서 유지·상한 적용.

    basename 외의 경로 정보는 절대 포함하지 않는다(프라이버시)."""
    seen: list[str] = []
    for info in infos:
        base = info.cwd_base
        if base and base not in seen:
            seen.append(base[:_PROJECT_NAME_MAX])
        if len(seen) >= _PROJECT_MAX_NAMES:
            break
    return seen


def _hostname() -> str:
    """짧은 호스트명 — 세션키/제목에 안전한 문자만 남긴다."""
    try:
        name = socket.gethostname().split(".")[0]
    except Exception:
        name = ""
    cleaned = "".join(c if c.isalnum() or c in "._-" else "-" for c in name)
    return cleaned[:128] or "localhost"


def _host_label() -> str:
    """AGENTCENTER_LOCAL_HOST_LABEL — 호스트 세션 제목용 사람용 머신 라벨.

    _hostname과 같은 문자 집합(alnum + ._-)만 남기고, 나머지는 "-"로
    치환한 뒤 연속 "-"를 접는다. 공백·괄호가 들어간 라벨("Mac Studio
    (main)")도 제목에 안전하게 실을 수 있다. 미설정/전부 무효면 ""."""
    raw = os.environ.get("AGENTCENTER_LOCAL_HOST_LABEL", "").strip()
    if not raw:
        return ""
    cleaned = "".join(c if c.isalnum() or c in "._-" else "-" for c in raw)
    collapsed = "-".join(seg for seg in cleaned.split("-") if seg)
    return collapsed[:64]


# ---------------------------------------------------------------------------
# 장기 실행 추적 — 세션별 "running 지속 시작 시각"을 별도 소형 상태 파일에
# 영속한다. 공통 CollectorState 스키마(collector_common)는 건드리지 않고
# ``<state stem>_local.json``에 state.json과 같은 tmp+rename 패턴으로 쓴다.
# ---------------------------------------------------------------------------

_LONGRUN_HOURS_ENV = "AGENTCENTER_LOCAL_LONG_RUNNING_HOURS"
_LONGRUN_DEFAULT_HOURS = 4.0
_LONGRUN_KEEP_SECONDS = 30 * 24 * 3600.0  # stale 마크 상한 — 이보다 오래된 것은 로드 시 폐기
# doing 끝의 " ⚠Nh+" 접미사 — 동일 스냅샷 객체가 재사용돼도 중복 부착되지
# 않게 제거 후 다시 붙인다(멱등).
_LONG_RUN_SUFFIX_RE = re.compile(r"\s*⚠\d+h\+$")


def _longrun_threshold_seconds() -> float:
    """AGENTCENTER_LOCAL_LONG_RUNNING_HOURS → 초. off/0 이하이면 0(해제)."""
    raw = os.environ.get(_LONGRUN_HOURS_ENV, "").strip().lower()
    if raw in _DISABLED_VALUES:
        return 0.0
    if not raw:
        raw = str(_LONGRUN_DEFAULT_HOURS)
    try:
        hours = float(raw)
    except ValueError:
        logger.warning(
            "invalid %s=%r — using default %sh",
            _LONGRUN_HOURS_ENV,
            raw,
            _LONGRUN_DEFAULT_HOURS,
        )
        return _LONGRUN_DEFAULT_HOURS * 3600.0
    return hours * 3600.0 if hours > 0 else 0.0


def _local_state_path(state_path: Path) -> Path:
    """state.json → state_local.json — 수집기 전용 소형 상태의 형제 경로."""
    return state_path.with_name(f"{state_path.stem}_local.json")


class _LocalRunTracker:
    """세션별 running 지속 시작 시각(first-seen)을 추적·영속한다.

    ``apply(states, now)``는 현재 스캔 상태에 대해:

    - working/decision 세션: 미관측이면 now를 기록, 임계 초과면 doing에
      `` ⚠Nh+`` 접미사를 붙이고 카운트를 반환한다.
    - 그 외 상태이거나 목록에서 사라진 세션: 마크를 제거해 stale을
      방지한다(종료 후 재시작되면 새 시각부터 다시 센다).

    모든 파일 I/O는 best-effort — 실패해도 예외를 올리지 않는다."""

    _RUNNING_STATUSES = frozenset({"working", "decision"})

    def __init__(self, path: Path, threshold_seconds: float) -> None:
        self._path = path
        self._threshold = threshold_seconds
        self._marks = self._load()
        self._dirty = False

    def _load(self) -> dict[str, float]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        raw = data.get("marks") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return {}
        cutoff = time.time() - _LONGRUN_KEEP_SECONDS
        marks: dict[str, float] = {}
        for k, v in raw.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= cutoff:
                marks[str(k)] = float(v)
        return marks

    def apply(self, states: Iterable[Any], now: float) -> int:
        """스캔 상태에 장기 실행 마킹 — 임계 초과 세션 수를 반환한다."""
        count = 0
        seen: set[str] = set()
        for s in states:
            key = str(s.session_key)
            seen.add(key)
            if s.status not in self._RUNNING_STATUSES:
                if key in self._marks:
                    del self._marks[key]
                    self._dirty = True
                continue
            since = self._marks.get(key)
            if since is None:
                self._marks[key] = now
                self._dirty = True
                continue
            elapsed = now - since
            if elapsed >= self._threshold:
                hours = max(1, int(elapsed // 3600))
                suffix = f" ⚠{hours}h+"
                # doing 상한(80) 안에 접미사가 잘리지 않게 본문을 먼저 자른다.
                # 기존 접미사가 남아 있으면(스냅샷 객체 재사용) 제거해 멱등 유지.
                base = _LONG_RUN_SUFFIX_RE.sub("", s.doing)
                body = _clip(base, max(1, 80 - len(suffix)))
                s.doing = f"{body}{suffix}" if body else suffix.strip()
                count += 1
        # 현재 스캔에 없는 세션의 마크는 stale — 제거한다.
        for key in [k for k in self._marks if k not in seen]:
            del self._marks[key]
            self._dirty = True
        if self._dirty:
            self._save()
        return count

    def _save(self) -> None:
        """tmp+rename 원자적 저장 — collector_common.save_state와 동일 패턴."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
            tmp.write_text(
                json.dumps({"version": 1, "marks": self._marks}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self._path)
            self._dirty = False
        except OSError as e:
            logger.debug("local run state save failed: %s", e)


# ---------------------------------------------------------------------------
# 소스 해석
# ---------------------------------------------------------------------------


def _enabled_source_names() -> frozenset[str]:
    """AGENTCENTER_LOCAL_SOURCES 쉼표 목록 — 미설정/빈 값이면 전체."""
    raw = os.environ.get("AGENTCENTER_LOCAL_SOURCES", "").strip()
    if not raw:
        return _ALL_SOURCE_NAMES
    wanted = {p.strip().lower() for p in raw.split(",") if p.strip()}
    unknown = wanted - _ALL_SOURCE_NAMES
    if unknown:
        logger.warning("unknown AGENTCENTER_LOCAL_SOURCES entries ignored: %s", sorted(unknown))
    return frozenset(wanted & _ALL_SOURCE_NAMES)


def _usage_source_names() -> frozenset[str]:
    """AGENTCENTER_LOCAL_USAGE_SOURCES — usage를 계량할 소스. 미설정이면 없음."""
    raw = os.environ.get("AGENTCENTER_LOCAL_USAGE_SOURCES", "").strip()
    if not raw:
        return frozenset()
    wanted = {p.strip().lower() for p in raw.split(",") if p.strip()}
    unknown = wanted - _ALL_SOURCE_NAMES
    if unknown:
        logger.warning(
            "unknown AGENTCENTER_LOCAL_USAGE_SOURCES entries ignored: %s", sorted(unknown)
        )
    return frozenset(wanted & _ALL_SOURCE_NAMES)


def default_sources() -> list[LocalSource]:
    """env override(소스별 디렉터리 env + AGENTCENTER_LOCAL_SOURCES)를 적용한 소스 목록."""
    enabled = _enabled_source_names()
    sources: list[LocalSource] = []
    for spec in _SOURCE_SPECS:
        if spec.name not in enabled:
            continue
        override = os.environ.get(spec.env_dir, "").strip()
        root = Path(override) if override else spec.default_dir()
        sources.append(
            LocalSource(
                name=spec.name,
                root=root,
                scanner=spec.scanner,
            )
        )
    return sources


# ---------------------------------------------------------------------------
# 배치 청킹 — 서버 events/batch 단일 요청 상한(기본 observability_batch_
# max_events=200)을 넘는 사이클이 422로 거부돼 영구 롤백 루프에 빠지는 것을
# 막는다. 이 수집기는 소스별 max_sessions를 적용하므로 최대 세션 수가
# 4×50+1=201 — 첫 사이클(session_started+run_state_changed 2건/세션)은
# ~402 이벤트, 하트비트 동시 발행도 ~201건이라 무조건 상한을 넘는다.
# ---------------------------------------------------------------------------

_BATCH_CHUNK_SIZE = 100  # 서버 기본 상한(200)의 절반 — 여유분 확보


class _ChunkedHTTP:
    """post_batch를 chunk_size 이하 조각으로 나눠 순차 POST하는 래퍼.

    한 청크라도 실패하면 None을 반환해 엔진이 사이클 전체를 롤백하게 한다
    — 이미 수용된 청크의 이벤트는 다음 사이클에 동일 id로 재전송되므로
    서버가 duplicate로 판정한다(부분 수용 상태 불일치 없음)."""

    def __init__(self, inner: Any, *, chunk_size: int = _BATCH_CHUNK_SIZE) -> None:
        self._inner = inner
        self._chunk_size = chunk_size

    @property
    def base_url(self) -> str:
        return str(getattr(self._inner, "base_url", ""))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def post_batch(self, events: list[dict[str, Any]]) -> dict[str, Any] | None:
        if len(events) <= self._chunk_size:
            return self._inner.post_batch(events)
        results: list[Any] = []
        accepted = 0
        for i in range(0, len(events), self._chunk_size):
            resp = self._inner.post_batch(events[i : i + self._chunk_size])
            if not isinstance(resp, dict):
                return None
            chunk_results = resp.get("results")
            if isinstance(chunk_results, list):
                results.extend(chunk_results)
            summary = resp.get("summary")
            if isinstance(summary, dict) and isinstance(summary.get("accepted"), int):
                accepted += summary["accepted"]
        return {"summary": {"accepted": accepted}, "results": results}

    def post_heartbeat(self) -> bool:
        return bool(self._inner.post_heartbeat())


# ---------------------------------------------------------------------------
# 로컬 장애 알림 — 연속 POST 실패가 임계를 넘으면 streak당 1회만 알린다.
# 서버가 죽어도 운영자가 로컬에서 알아챌 수 있게 하는 last-resort 채널.
# ---------------------------------------------------------------------------

_NOTIFY_ENV = "AGENTCENTER_LOCAL_NOTIFY"
_NOTIFY_AFTER_ENV = "AGENTCENTER_LOCAL_NOTIFY_AFTER"
_NOTIFY_AFTER_DEFAULT = 5
_OSASCRIPT_TIMEOUT_SECONDS = 5.0


def _notify_enabled() -> bool:
    """AGENTCENTER_LOCAL_NOTIFY=off(0/false/no)면 알림 전체 해제."""
    return os.environ.get(_NOTIFY_ENV, "").strip().lower() not in ("off", "0", "false", "no")


def _notify_after() -> int:
    """연속 실패 알림 임계 — 0 이하로 설정해도 최소 1(첫 실패부터 알림)."""
    return max(1, _env_int(_NOTIFY_AFTER_ENV, _NOTIFY_AFTER_DEFAULT))


def _os_notify(text: str) -> None:
    """로컬 OS 알림 — macOS는 osascript, 그 외/실패 시 logger.warning.

    best-effort: 알림 실패가 수집 루프를 죽이지 않는다. 문구에는 호스트명과
    오류 유형만 넣는다 — 토큰·URL 자격증명·페이로드는 절대 포함하지 않는다."""
    if not _notify_enabled():
        return
    # osascript 문자열 리터럴 안전화 — 문구는 우리가 만든 고정 형식이지만
    # 호스트명/오류 유형에 따옴표가 섞여도 깨지지 않게 한다.
    safe = text.replace("\\", " ").replace('"', "'")[:200]
    if sys.platform == "darwin":
        osascript = shutil.which("osascript")
        if osascript:
            try:
                subprocess.run(  # noqa: S603 - 고정 argv, 사용자 알림 1회
                    [
                        osascript,
                        "-e",
                        f'display notification "{safe}" with title "agentcenter-collector"',
                    ],
                    capture_output=True,
                    timeout=_OSASCRIPT_TIMEOUT_SECONDS,
                    check=False,
                )
                return
            except (OSError, subprocess.SubprocessError) as e:
                logger.debug("osascript notification failed: %s", e)
    logger.warning("collector POST failing: %s", safe)


class _FailureNotifier:
    """연속 POST 실패 카운터 — 임계 도달 시 streak당 1회만 알림.

    성공 1회면 카운터와 notified 플래그가 리셋돼 다음 장애 streak은
    다시 1회 알린다. threshold/notify_fn은 테스트 주입용."""

    def __init__(
        self,
        *,
        threshold: int | None = None,
        notify_fn: Callable[[str], None] | None = None,
    ) -> None:
        self._threshold = _notify_after() if threshold is None else max(1, threshold)
        self._notify_fn = notify_fn or _os_notify
        self.consecutive = 0
        self._notified = False

    def record(self, ok: bool, *, reason: str = "") -> None:
        if ok:
            self.consecutive = 0
            self._notified = False
            return
        self.consecutive += 1
        if self.consecutive < self._threshold or self._notified:
            return
        self._notified = True
        # 문구는 호스트명+오류 유형+연속 횟수만 — URL/토큰/응답 본문 금지.
        self._notify_fn(
            f"{reason or 'POST'} failing on {_hostname()} ({self.consecutive} consecutive failures)"
        )


class _FailureTrackingHTTP:
    """post_batch/post_heartbeat 결과를 _FailureNotifier에 기록하는 래퍼.

    _ChunkedHTTP 바깥에 씌운다 — 청크 분할과 무관하게 "사이클의 배치
    POST가 실패했는가"를 1회로 집계한다."""

    def __init__(self, inner: Any, notifier: _FailureNotifier) -> None:
        self._inner = inner
        self._notifier = notifier

    @property
    def base_url(self) -> str:
        return str(getattr(self._inner, "base_url", ""))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def post_batch(self, events: list[dict[str, Any]]) -> dict[str, Any] | None:
        resp = self._inner.post_batch(events)
        self._notifier.record(resp is not None, reason="events/batch POST failed")
        return resp

    def post_heartbeat(self) -> bool:
        ok = bool(self._inner.post_heartbeat())
        self._notifier.record(ok, reason="heartbeats POST failed")
        return ok


# ---------------------------------------------------------------------------
# 로그 로테이션 — launchd plist는 stdout/stderr를 collector.log에 계속
# append하므로 상한 초과 시 1세대 로테이션한다(기동 시 1회, best-effort).
# ---------------------------------------------------------------------------

_LOG_PATH_ENV = "AGENTCENTER_LOCAL_LOG_PATH"
_LOG_MAX_MB_ENV = "AGENTCENTER_LOCAL_LOG_MAX_MB"
_LOG_MAX_MB_DEFAULT = 10


def _state_path() -> Path:
    """영속 상태 파일 경로 — --status와 main이 공유하는 단일 기준."""
    return Path(
        os.environ.get("AGENTCENTER_LOCAL_STATE_PATH")
        or (Path.home() / ".agentcenter-local-collector" / "state.json")
    )


def _collector_log_path() -> Path:
    """로테이션 대상 로그 — env override, 기본은 <state_dir>/collector.log."""
    raw = os.environ.get(_LOG_PATH_ENV, "").strip()
    if raw:
        return Path(raw).expanduser()
    return _state_path().expanduser().parent / "collector.log"


def _log_max_bytes() -> int:
    return max(1, _env_int(_LOG_MAX_MB_ENV, _LOG_MAX_MB_DEFAULT)) * 1024 * 1024


def _log_needs_rotation(path: Path, max_bytes: int) -> bool:
    """파일이 존재하고 상한을 초과하는지만 판단 — 읽기/쓰기 없음."""
    try:
        return path.stat().st_size > max_bytes
    except OSError:
        return False


def _rotate_collector_log(
    path: Path | None = None,
    max_bytes: int | None = None,
) -> bool:
    """collector.log가 상한 초과면 ``<name>.1``로 rename 후 새 빈 파일 생성.

    크기를 먼저 확인하고, rename은 원자적 os.replace로 수행한다 — 다른
    프로세스가 쓰는 중인 파일을 truncate하지 않는다(rename은 기존 fd가
    계속 옛 inode를 가리키게 해 진행 중 쓰기를 보존한다). 1세대만 유지."""
    log_path = path or _collector_log_path()
    limit = _log_max_bytes() if max_bytes is None else max_bytes
    if not _log_needs_rotation(log_path, limit):
        return False
    rotated = log_path.with_name(log_path.name + ".1")
    try:
        os.replace(log_path, rotated)
    except OSError as e:
        logger.warning("collector log rotation failed for %s: %s", log_path, e)
        return False
    try:
        log_path.touch()
    except OSError as e:
        # launchd가 다음 write 때 새로 만들므로 실패해도 계속 진행한다.
        logger.warning("collector log recreate failed for %s: %s", log_path, e)
    logger.warning(
        "rotated oversized collector log %s (> %d bytes) -> %s",
        log_path,
        limit,
        rotated,
    )
    return True


# ---------------------------------------------------------------------------
# --status — 일회성 상태 리포트
# ---------------------------------------------------------------------------


def _base_url_host() -> str:
    """설정된 base_url의 호스트명만 — 자격증명·경로·토큰은 절대 반환 안 함."""
    raw = os.environ.get("AGENTCENTER_BASE_URL", "").strip()
    if not raw:
        return ""
    try:
        host = urllib.parse.urlsplit(raw).hostname or ""
    except ValueError:
        return ""
    return host


def _status_state_summary(state_path: Path) -> list[str]:
    """state 파일 요약 — 읽기 전용. 락을 잡지 않고 내용을 파싱만 한다."""
    if not state_path.exists():
        return [f"  state: {state_path} (not found — collector never ran?)"]
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        return [f"  state: {state_path} (unreadable: {e})"]
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if not isinstance(sessions, dict):
        return [f"  state: {state_path} (no sessions)"]
    last_push = 0.0
    for v in sessions.values():
        if isinstance(v, dict):
            try:
                last_push = max(last_push, float(v.get("last_push") or 0.0))
            except (TypeError, ValueError):
                continue
    lines = [f"  state: {state_path}", f"    tracked sessions: {len(sessions)}"]
    if last_push:
        lines.append(f"    last emit: {_iso(last_push)}")
    return lines


def _status_source_counts(now: float, max_sessions: int) -> list[str]:
    """소스별 감지 디렉터리 + 살아있는 세션 수 — best-effort 스캔."""
    lines: list[str] = []
    for src in default_sources():
        exists = src.root.exists()
        count_txt = "?"
        try:
            found = src.scanner(src.root, now, max_sessions=max_sessions) or []
            count_txt = str(len(list(found)))
        except Exception as e:
            count_txt = f"scan failed: {e}"
        mark = "" if exists else " (missing)"
        lines.append(f"  {src.name}: {src.root}{mark} — sessions: {count_txt}")
    return lines


def _print_status() -> int:
    """--status 본체 — env 없이도 동작, 토큰은 절대 출력하지 않는다."""
    now = time.time()
    hostname = _hostname()
    label = _host_label()
    state_path = _state_path()
    max_sessions = _env_int("AGENTCENTER_LOCAL_MAX_SESSIONS", 50)

    print(f"host: {hostname}" + (f" ({label})" if label else ""))
    print(f"host session key: local:host:{hostname}")
    print("sources:")
    print("\n".join(_status_source_counts(now, max_sessions)))
    try:
        procs = sorted(scan_agent_processes())
        print(f"agent processes: {', '.join(procs) if procs else '(none detected)'}")
    except Exception as e:
        print(f"agent processes: scan failed: {e}")
    print("state:")
    print("\n".join(_status_state_summary(state_path)))
    print("config:")
    host = _base_url_host()
    print(f"  base_url: {host if host else '(unset)'}")
    print(
        "  token: "
        + ("(set)" if os.environ.get("AGENTCENTER_CONNECTOR_TOKEN", "").strip() else "(unset)")
    )
    print(
        "  poll_seconds:"
        f" {_env_float('AGENTCENTER_LOCAL_POLL_SECONDS', 30.0)}"
        f"  heartbeat_seconds:"
        f" {_env_float('AGENTCENTER_LOCAL_HEARTBEAT_SECONDS', 60.0)}"
        f"  max_sessions: {max_sessions}"
    )
    print(
        "  sources:"
        f" {','.join(sorted(_enabled_source_names()))}"
        f"  process_names: {','.join(sorted(_process_names())) or '(disabled)'}"
    )
    print(
        "  notify:"
        f" {'off' if not _notify_enabled() else 'on'}"
        f" after {_notify_after()} consecutive failures"
    )
    print(f"  log_path: {_collector_log_path()}")
    print(f"  log_max_mb: {_env_int(_LOG_MAX_MB_ENV, _LOG_MAX_MB_DEFAULT)}")
    return 0


# 호스트 헬스 지표 — stdlib만 사용, best-effort, 자주 호출되지 않는다
# (AGENTCENTER_LOCAL_HEALTH_SECONDS 주기, 기본 300초)
# ---------------------------------------------------------------------------

_HEALTH_TIMEOUT_SECONDS = 5.0
# vm_stat의 "page size of N bytes" / sysctl hw.memsize 파싱용.
_PAGE_SIZE_RE = re.compile(r"page size of (\d+) bytes")


def _capture_text(argv: list[str]) -> str | None:
    """읽기 전용 서브프로세스 1회 — 실패/타임아웃 시 None."""
    try:
        proc = subprocess.run(  # noqa: S603 - 고정 argv, 읽기 전용 조회
            argv,
            capture_output=True,
            text=True,
            timeout=_HEALTH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("health probe %s failed: %s", argv[0], e)
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _cpu_metrics() -> dict[str, Any]:
    """load average + cpu 수 — Unix 공통(os.getloadavg)."""
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        return {}
    ncpu = os.cpu_count() or 1
    # load1/cpu_count를 대략적 포화율(%)로 환산 — 100% 초과도 허용.
    return {
        "load1": round(load1, 2),
        "cpu_count": ncpu,
        "cpu_load_pct": round(load1 / ncpu * 100.0, 1),
    }


def _meminfo_metrics() -> dict[str, Any]:
    """Linux /proc/meminfo — MemTotal/MemAvailable."""
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    vals: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            vals[key.strip()] = int(parts[0])
    total_kb = vals.get("MemTotal", 0)
    avail_kb = vals.get("MemAvailable", 0)
    if total_kb <= 0:
        return {}
    used_pct = round((total_kb - avail_kb) / total_kb * 100.0, 1) if avail_kb else None
    out: dict[str, Any] = {"mem_total_mb": round(total_kb / 1024.0, 1)}
    if used_pct is not None:
        out["mem_used_pct"] = used_pct
    return out


def _vm_stat_metrics() -> dict[str, Any]:
    """macOS vm_stat + sysctl hw.memsize — best-effort 근사.

    used ≈ active + wired + compressor 페이지. Apple의 공식 memory
    pressure 계산과 다르므로 대략치로만 사용한다."""
    out = _meminfo_metrics()
    if out:
        return out
    vm_stat = shutil.which("vm_stat")
    sysctl = shutil.which("sysctl")
    if not vm_stat or not sysctl:
        return {}
    stat_out = _capture_text([vm_stat])
    mem_out = _capture_text([sysctl, "-n", "hw.memsize"])
    if not stat_out or not mem_out:
        return {}
    try:
        total_bytes = int(mem_out.strip().splitlines()[0])
    except (ValueError, IndexError):
        return {}
    if total_bytes <= 0:
        return {}
    m = _PAGE_SIZE_RE.search(stat_out)
    page_size = int(m.group(1)) if m else 16384
    pages: dict[str, int] = {}
    for line in stat_out.splitlines():
        key, _, rest = line.partition(":")
        num = rest.strip().rstrip(".").replace(",", "").split()
        if num and num[0].isdigit():
            pages[key.strip().lower()] = int(num[0])
    used_pages = (
        pages.get("pages active", 0)
        + pages.get("pages wired down", 0)
        + pages.get("pages occupied by compressor", 0)
    )
    total_pages = total_bytes // page_size
    if total_pages <= 0:
        return {}
    return {
        "mem_total_mb": round(total_bytes / (1024.0 * 1024.0), 1),
        "mem_used_pct": round(min(used_pages / total_pages * 100.0, 100.0), 1),
    }


def _disk_metrics() -> dict[str, Any]:
    try:
        usage = shutil.disk_usage("/")
    except OSError:
        return {}
    if usage.total <= 0:
        return {}
    return {
        "disk_used_pct": round(usage.used / usage.total * 100.0, 1),
        "disk_total_gb": round(usage.total / (1024.0**3), 1),
    }


def collect_host_health() -> dict[str, Any]:
    """호스트 헬스 지표 수집 — 각 항목 독립 best-effort.

    수집 불가 항목은 키 자체가 빠진다(빈 dict가 아닌 부분 dict 반환).
    값은 모두 수치 — 프롬프트·경로·프로세스 정보는 절대 포함하지 않는다."""
    out: dict[str, Any] = {}
    out.update(_cpu_metrics())
    out.update(_vm_stat_metrics())
    out.update(_disk_metrics())
    return out


# ---------------------------------------------------------------------------
# 세션 활동 신호 — event_at(파일 mtime/DB 행 시각) 전진 여부만 비교.
# 파일 콘텐츠는 읽지 않는다.
# ---------------------------------------------------------------------------


def _event_at_ts(event_at: str) -> float:
    """스냅샷 event_at(ISO8601) → epoch 초. 파싱 실패 시 0.0."""
    try:
        return datetime.fromisoformat(event_at.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return 0.0


# ---------------------------------------------------------------------------
# Collector — CollectorEngine 상속
# ---------------------------------------------------------------------------


class LocalAgentCollector(CollectorEngine):
    """로컬 소스 스캔 + 호스트 세션을 diff해 events/batch로 emit한다.

    세션 이벤트는 원래 도구 identity를 유지하고(session_id는 원래 키),
    호스트 세션 ``local:host:<hostname>``이 머신 생존 신호를 담당한다.
    usage_reported는 기본적으로 발생시키지 않는다(스냅샷의 토큰 계열을
    None으로 내려 엔진의 델타 계산을 비활성화 — 사용량 계량은 전용 커넥터
    소유). ``usage_sources``에 명시한 소스만 이 수집기가 계량한다."""

    tool = "local-agent"
    client_name = "local-agent"
    provider_family = "local"
    surface = "local-host"
    evidence = "local-host"
    event_prefix = "local-"
    session_cls = SessionSnapshot
    adapter_cls = LocalAgentAdapter

    def __init__(
        self,
        *,
        sources: list[LocalSource] | None = None,
        process_scanner: Callable[[], Iterable[Any]] | None = None,
        hostname: str | None = None,
        host_label: str | None = None,
        notifier: _FailureNotifier | None = None,
        health_seconds: float | None = None,
        activity_enabled: bool | None = None,
        health_probe: Callable[[], dict[str, Any]] | None = None,
        skill_action_interval: float | None = None,
        usage_sources: Iterable[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        # usage를 이 수집기가 계량하는 소스 — 기본은 전부 억제(전용 커넥터 소유).
        self._usage_sources = (
            _usage_source_names()
            if usage_sources is None
            else frozenset(str(n).strip().lower() for n in usage_sources)
        )
        self._sources = tuple(sources) if sources is not None else tuple(default_sources())
        self._process_scanner = process_scanner or scan_agent_process_details
        self._hostname = hostname or _hostname()
        # 장기 실행 추적 — 임계가 0(off)이면 트래커를 만들지 않는다.
        self._longrun_seconds = _longrun_threshold_seconds()
        self._run_tracker = (
            _LocalRunTracker(_local_state_path(self._state_path), self._longrun_seconds)
            if self._longrun_seconds > 0
            else None
        )
        self._host_label = _host_label() if host_label is None else host_label
        # host_metric emit 주기 — 0 이하이면 해제. 미지정 시 env/default.
        self._health_seconds = (
            _env_float("AGENTCENTER_LOCAL_HEALTH_SECONDS", 300.0)
            if health_seconds is None
            else health_seconds
        )
        self._health_probe = health_probe or collect_host_health
        self._last_health_emit = 0.0
        # 세션 활동 집계 — AGENTCENTER_LOCAL_ACTIVITY=off 이면 해제.
        if activity_enabled is None:
            self._activity_enabled = os.environ.get(
                "AGENTCENTER_LOCAL_ACTIVITY", ""
            ).strip().lower() not in ("off", "none", "0", "-")
        else:
            self._activity_enabled = activity_enabled
        # 내부 세션키 → 마지막으로 관측한 event_at epoch. 첫 관측은
        # 기준선만 기록하고 active로 세지 않는다(기동 직후 스파이크 방지).
        self._activity_prev: dict[str, float] = {}
        # 서버 배치 상한 대응 — 소스×max_sessions 합산 세션 수가 커도
        # events/batch 422 거부로 롤백 루프에 빠지지 않게 청크 분할한다.
        self.http = _ChunkedHTTP(self.http)
        # 연속 POST 실패 추적 — 임계 도달 시 로컬 OS 알림/경고 1회/streak.
        self.http = _FailureTrackingHTTP(self.http, notifier or _FailureNotifier())
        # SkillRadar 스킬 액션 폴링 — install/delete/scan 큐를 이 머신에서
        # 실행한다(레포 코드는 절대 실행하지 않음 — connector/skill_actions).
        # AGENTCENTER_SKILL_ACTION_SECONDS 간격(0/none이면 해제), 기본 60s.
        self._skill_action_runner = SkillActionRunner(self.http)
        # skill_action_interval 명시 시 env(AGENTCENTER_SKILL_ACTION_SECONDS)를
        # 무시 — 통합 수집기(pc_collector)가 자체 SkillActionLoop로 폴링을
        # 소유할 때 0을 넘겨 이중 폴링을 끈다(spec 009 US4 T032).
        self._skill_action_interval = (
            _env_float("AGENTCENTER_SKILL_ACTION_SECONDS", 60.0)
            if skill_action_interval is None
            else skill_action_interval
        )
        self._last_skill_action_poll = 0.0
        # git clone 최대 120s×대기 액션 수만큼 스캔 루프가 블록되는 것을
        # 막기 위해 실행은 단일 워커 스레드에서 — 이전 폴링이 진행 중이면
        # 건너뛴다(락은 스레드 간 중복 실행만 막고, claim CAS가 액션
        # 중복 실행은 서버 측에서 이미 차단한다).
        self._skill_action_lock = threading.Lock()
        # 로컬 스킬 인벤토리 sync + 관리 ops — workmateboard skill_bridge
        # 포팅(connector/skill_inventory, connector/skill_ops). sync는
        # 변경 해시 스로틀이 있어 주기를 길게(기본 300s), ops는 서버 큐
        # 지연을 줄이기 위해 짧게(기본 60s) 둔다. 0/none이면 각각 해제.
        self._skill_sync = SkillInventorySync(self.http)
        self._skill_sync_interval = _env_float("AGENTCENTER_SKILL_SYNC_SECONDS", 300.0)
        self._last_skill_sync = 0.0
        self._skill_ops_runner = SkillOpsRunner(self.http)
        self._skill_ops_interval = _env_float("AGENTCENTER_SKILL_OPS_SECONDS", 5.0)
        self._last_skill_ops_poll = 0.0
        self._skill_ops_lock = threading.Lock()
        # 변경 운영(approved v2) Skill 설치 실행기 — 기본 비활성(opt-in).
        # AGENTCENTER_SKILL_INSTALL_SECONDS>0 그리고 AGENTCENTER_SKILL_INSTALL_SOURCE가
        # AGENTCENTER_SKILL_DIRS의 소스 키일 때만 켠다. 패키지는 서버가 승인 재검증 후
        # 전달하고, authorize-write가 해시를 다시 대조한다. 기존 Skill은 덮어쓰지 않는다.
        self._skill_install_interval = _env_float("AGENTCENTER_SKILL_INSTALL_SECONDS", 0.0)
        self._last_skill_install_poll = 0.0
        self._skill_install_lock = threading.Lock()
        self._skill_install_runner: SkillInstallCommandRunner | None = None
        # radar-install-v1 R3: 개인 설치가 지정할 수 있는 소스 허용 목록
        # AGENTCENTER_SKILL_INSTALL_SOURCES(쉼표, 기본 codex,claude,agents) ∩ SKILL_DIRS 키.
        # 기존 단일 AGENTCENTER_SKILL_INSTALL_SOURCE는 소스를 지정하지 않는 패키지의 기본값.
        skill_dirs = parse_skill_dirs_env()
        install_source = os.environ.get("AGENTCENTER_SKILL_INSTALL_SOURCE", "").strip()
        install_dir = skill_dirs.get(install_source) if install_source else None
        allowed = os.environ.get("AGENTCENTER_SKILL_INSTALL_SOURCES", "codex,claude,agents")
        source_dirs = {
            key: skill_dirs[key]
            for key in (part.strip() for part in allowed.split(","))
            if key and key in skill_dirs
        }
        if self._skill_install_interval > 0 and (install_dir is not None or source_dirs):
            self._skill_install_runner = SkillInstallCommandRunner(
                self.http,
                "self",
                install_dir,
                stage=ServerPackageStager(self.http),
                source_dirs=source_dirs,
                after_install=lambda: self._skill_sync.sync_once(force=True),
            )
        elif self._skill_install_interval > 0:
            self._log.warning(
                "skill install executor disabled: no install source matches a configured "
                "skill source (AGENTCENTER_SKILL_INSTALL_SOURCE / _SOURCES)"
            )

    # -- 스킬 인벤토리 sync ------------------------------------------------

    def _maybe_poll_skill_sync(self) -> None:
        """스킬 인벤토리 sync — 지정 간격마다, 실패해도 수집 루프는 계속."""
        interval = self._skill_sync_interval
        if interval <= 0:
            return
        now = self._clock()
        if (now - self._last_skill_sync) < interval:
            return
        self._last_skill_sync = now
        try:
            self._skill_sync.sync_once()
        except Exception as e:  # noqa: BLE001 — sync 실패가 수집을 죽이지 않게
            self._log.warning("skill inventory sync failed: %s", e)

    # -- 스킬 관리 ops ------------------------------------------------------

    def _maybe_poll_skill_ops(self) -> None:
        """스킬 관리 ops 폴링 — 지정 간격마다, 실패해도 수집 루프는 계속."""
        interval = self._skill_ops_interval
        if interval <= 0:
            return
        now = self._clock()
        if (now - self._last_skill_ops_poll) < interval:
            return
        self._last_skill_ops_poll = now
        if not self._skill_ops_lock.acquire(blocking=False):
            return  # 이전 폴링 스레드가 아직 실행 중
        threading.Thread(target=self._run_skill_ops, daemon=True).start()

    def _run_skill_ops(self) -> None:
        try:
            self._skill_ops_runner.poll_once()
        except Exception as e:  # noqa: BLE001 — ops 폴링 실패가 수집을 죽이지 않게
            self._log.warning("skill ops poll failed: %s", e)
        finally:
            self._skill_ops_lock.release()

    # -- 변경 운영 Skill 설치 ----------------------------------------------

    def _maybe_poll_skill_install(self) -> None:
        """승인된 Skill 설치 명령 폴링 — opt-in, 실패해도 수집 루프는 계속."""
        runner = self._skill_install_runner
        if runner is None:
            return
        now = self._clock()
        if (now - self._last_skill_install_poll) < self._skill_install_interval:
            return
        self._last_skill_install_poll = now
        if not self._skill_install_lock.acquire(blocking=False):
            return
        threading.Thread(target=self._run_skill_install, args=(runner,), daemon=True).start()

    def _run_skill_install(self, runner: SkillInstallCommandRunner) -> None:
        try:
            runner.poll_once()
        except Exception as e:  # noqa: BLE001 — 설치 폴링 실패가 수집을 죽이지 않게
            self._log.warning("skill install poll failed: %s", e)
        finally:
            self._skill_install_lock.release()

    # -- 스킬 액션 폴링 ---------------------------------------------------

    def _maybe_poll_skill_actions(self) -> None:
        """스킬 액션 큐 폴링 — 지정 간격마다, 실패해도 수집 루프는 계속."""
        interval = self._skill_action_interval
        if interval <= 0:
            return
        now = self._clock()
        if (now - self._last_skill_action_poll) < interval:
            return
        self._last_skill_action_poll = now
        if not self._skill_action_lock.acquire(blocking=False):
            return  # 이전 폴링 스레드가 아직 실행 중
        threading.Thread(target=self._run_skill_actions, daemon=True).start()

    def _run_skill_actions(self) -> None:
        try:
            self._skill_action_runner.poll_once()
        except Exception as e:  # noqa: BLE001 — 액션 폴링 실패가 수집을 죽이지 않게
            self._log.warning("skill action poll failed: %s", e)
        finally:
            self._skill_action_lock.release()

    # -- 스캔 -------------------------------------------------------------

    def prepare_gemini_baseline(self) -> int:
        """Prepare ALL known app/CLI DB marks in memory, without enabling usage.

        Scan everything before changing the ledger; source failures abort the
        preparation instead of seeding partial totals. Caller saves a copy and
        verifies it before any separately approved production activation.
        """
        from connector.scanners.gemini import scan_gemini_all

        if not any(source.name == "gemini" for source in self._sources):
            raise ValueError("gemini source must be configured before baseline preparation")
        states = []
        for source in self._sources:
            if source.name == "gemini":
                found = scan_gemini_all(
                    source.root, self._clock(), max_sessions=0, include_inactive=True,
                )
                for state in found:
                    state.session_key = f"gemini:{state.session_key}"
                states.extend(found)
        return self.seed_accounting_baseline(states)

    def _accounting_allowed(self, item: dict[str, Any]) -> bool:
        return item.get("source") in self._usage_sources

    def _scan_sessions(self, now: float) -> list[SessionSnapshot]:
        states: list[SessionSnapshot] = []
        per_tool: dict[str, int] = {}
        per_tool_active: dict[str, int] = {}
        any_decision = False
        any_working = False
        seen_keys: set[str] = set()
        for src in self._sources:
            try:
                found = src.scanner(src.root, now, max_sessions=self.max_sessions)
            except Exception as e:  # 한 소스 실패가 전체 스캔을 죽이지 않게
                self._log.warning("local source %s scan failed: %s", src.name, e)
                continue
            count = 0
            active_count = 0
            for s in found or []:
                orig = str(getattr(s, "session_key", "") or "")
                if not orig:
                    continue
                # 내부 키에 도구 접두사 — 도구 간 session_key 충돌 방지.
                # 이벤트의 session_id/run_id는 _record에서 원래 키로 복원한다.
                s.session_key = f"{src.name}:{orig}"
                seen_keys.add(s.session_key)
                # 사용량 계량은 기본적으로 전용 커넥터가 단일 소유 — 이중 집계
                # 방지로 델타 계산 입력을 비운다(usage_reported 미발생).
                # usage_sources에 명시된 소스만 카운터를 유지해 이 수집기가 계량한다.
                if src.name not in self._usage_sources:
                    s.tokens_in = None
                    s.tokens_out = None
                    s.tokens_cached = None
                    s.requests = None
                    s.tool_calls = None
                    for turn in getattr(s, "turns", None) or ():
                        turn.tokens_in = None
                        turn.tokens_out = None
                        turn.tokens_cached = None
                    # Accounting-only runs are useful only when this source
                    # owns usage. Actual user turn observations remain intact.
                    s.turns = [t for t in s.turns if not getattr(t, "is_accounting", False)]
                if s.status == "decision":
                    any_decision = True
                elif s.status == "working":
                    any_working = True
                if self._activity_enabled and self._note_activity(s.session_key, s.event_at):
                    active_count += 1
                states.append(s)
                count += 1
            if count:
                per_tool[src.name] = count
            if active_count:
                per_tool_active[src.name] = active_count
        if self._activity_enabled:
            # 사라진 세션의 기준선은 버린다 — 재등장 시 첫 관측으로
            # 다시 기록되고, dict가 세션 churn만큼 무한 성장하지 않게.
            self._activity_prev = {k: v for k, v in self._activity_prev.items() if k in seen_keys}
        long_run = self._mark_long_running(states, now)
        states.append(
            self._host_snapshot(now, per_tool, per_tool_active, any_working, any_decision, long_run)
        )
        return states

    def _mark_long_running(self, states: list[SessionSnapshot], now: float) -> int:
        """running 지속 임계 초과 세션에 doing 접미사를 붙이고 개수를 반환."""
        if self._run_tracker is None:
            return 0
        try:
            return self._run_tracker.apply(states, now)
        except Exception as e:  # 추적 실패가 스캔을 죽이지 않게
            self._log.debug("long-run tracking failed: %s", e)
            return 0

    def _note_activity(self, key: str, event_at: str) -> bool:
        """세션 event_at이 이전 관측 대비 전진했으면 True — 활동 신호.

        scanner가 이미 stat한 파일 mtime/DB 행 시각을 event_at으로
        노출하므로 여기서는 파싱·비교만 한다(콘텐츠 미열람). 첫 관측은
        기준선만 기록하고 False — 기동 직후 모든 세션이 active로
        찍히는 것을 막는다."""
        ts = _event_at_ts(event_at)
        if ts <= 0:
            return False
        prev = self._activity_prev.get(key)
        self._activity_prev[key] = ts
        return prev is not None and ts > prev

    def _host_snapshot(
        self,
        now: float,
        per_tool: dict[str, int],
        per_tool_active: dict[str, int],
        any_working: bool,
        any_decision: bool,
        long_run: int = 0,
    ) -> SessionSnapshot:
        """머신 생존 신호용 항상-존재 호스트 세션.

        doing에 도구별 세션 수·감지 프로세스 요약(cpu/mem·프로젝트
        basename)을 실어 세션 이벤트 사이 공백에서도 호스트 상태가
        서버에 보이게 한다. status는 관측된 세션의 최악 상태를 집계한다
        (decision > working > rest)."""
        try:
            raw_procs = self._process_scanner() or ()
        except Exception as e:
            self._log.warning("process scan failed: %s", e)
            raw_procs = ()
        # allowlist 재검증 — 주입된 스캐너가 임의 이름을 넣어도
        # AGENTCENTER_LOCAL_PROCESS_NAMES 기준을 벗어나지 않는다.
        allowed = _process_names()
        infos: list[AgentProcessInfo] = []
        for p in raw_procs:
            if isinstance(p, AgentProcessInfo):
                info = p
            else:
                # 호환 경로 — set[str]을 반환하는 구형 스캐너/테스트 목.
                name = _comm_basename(str(p))
                info = AgentProcessInfo(name=name) if name else None
            if info is not None and info.name in allowed:
                infos.append(info)
        infos = infos[:20]
        if per_tool:
            sess_txt = " ".join(f"{k}×{v}" for k, v in sorted(per_tool.items()))
        else:
            sess_txt = "none"
        proc_txt = _format_process_summary(infos) or "-"
        projects = _project_basenames(infos)
        parts = [f"sessions {sess_txt}"]
        if per_tool_active:
            parts.append(
                "active " + " ".join(f"{k}×{v}" for k, v in sorted(per_tool_active.items()))
            )
        parts.append(f"procs {proc_txt}")
        if projects:
            parts.append(f"projects {','.join(projects)}")
        if long_run:
            parts.append(f"⚠{long_run} long-run")
        doing = _clip(" · ".join(parts), 80)
        status = "decision" if any_decision else ("working" if any_working else "rest")
        # 세션키는 hostname만으로 안정적으로 유지하고, 사람용 라벨은
        # 제목에만 붙인다 — 라벨 변경이 ended/started 재생을 유발하지 않게.
        title = f"{self._hostname} ({self._host_label})" if self._host_label else self._hostname
        return SessionSnapshot(
            session_key=f"local:host:{self._hostname}",
            title=title,
            status=status,
            doing=doing,
            project=platform.system() or sys.platform,
            event_at=_iso(now),
        )

    # -- 레코드 identity ---------------------------------------------------

    def _step_session_id(self, state: Any) -> str:
        """내부 접두어 ``<tool>:<external>``에서 원래 external 세션 id를 복원한다."""
        tool, _, external = str(state.session_key).partition(":")
        if tool in _TOOL_IDENTITIES and external:
            return external
        return str(state.session_key)

    def _record(
        self,
        state: SessionSnapshot,
        *,
        kind: str,
        occurred_at: str,
        status: str = "",
        usage: dict[str, Any] | None = None,
        run_id: str | None = None,
        doing: str | None = None,
    ) -> dict[str, Any]:
        """내부 키 ``<tool>:<external>``에서 서버 identity/session_id를 복원한다.

        session_id/run_id는 원래 external 키로 되돌려 보낸다 — 서버 측
        (agent, external_session_id) 해석이 전용 커넥터와 동일해지도록.
        알 수 없는 접두사(방어 경로)는 엔진 기본 identity와 내부 키를
        그대로 유지한다."""
        rec = super()._record(
            state,
            kind=kind,
            occurred_at=occurred_at,
            status=status,
            usage=usage,
            run_id=run_id,
            doing=doing,
        )
        tool, _, external = str(state.session_key).partition(":")
        ident = _TOOL_IDENTITIES.get(tool)
        if ident is None:
            return rec
        client_name, provider_family, surface, evidence = ident
        external_id = external or str(state.session_key)
        rec["session_id"] = external_id
        # 세션 run은 원래 키, 턴 run(엔진이 turn_id를 run_id로 넘김)은 그대로 둔다.
        rec["run_id"] = (
            external_id if run_id is None or run_id == state.session_key else run_id
        )
        # 스캐너가 세션별로 출처를 분류한 경우(Claude CLI/데스크톱, Codex
        # CLI/데스크톱 등)는 그 값을 유지한다 — 소스 기본 identity로 덮으면
        # 데스크톱 세션이 CLI 에이전트로 귀속된다.
        rec["client_name"] = str(getattr(state, "client_name", "") or client_name)
        rec["provider_family"] = provider_family
        rec["surface"] = str(getattr(state, "surface", "") or surface)
        rec["evidence"] = str(getattr(state, "evidence", "") or evidence)
        return rec

    # -- host_metric emit --------------------------------------------------

    def cycle(self) -> dict[str, int]:
        counts = super().cycle()
        self._maybe_emit_health()
        self._maybe_poll_skill_actions()
        self._maybe_poll_skill_sync()
        self._maybe_poll_skill_ops()
        self._maybe_poll_skill_install()
        return counts

    def idle_tick(self) -> None:
        """Skill ops (delete, enable, ...) are claimed between cycles, not once per poll_seconds."""
        try:
            self._maybe_poll_skill_ops()
        except Exception as e:  # noqa: BLE001 — never break the wait loop
            self._log.warning("skill ops idle tick failed: %s", e)

    def _maybe_emit_health(self) -> None:
        """주기적으로 호스트 헬스 지표를 custom:host_metric 이벤트로 emit.

        서버는 미지 type을 이벤트 이력으로만 저장한다(투영 없음) —
        어댑터의 kind→``custom:<kind>`` 규칙을 그대로 사용하므로 서버
        스키마 변경 없이 확장 경로에 올라간다. 이벤트는 호스트 세션
        (``local:host:<hostname>``)에 귀속된다. POST 실패 시 seq만
        롤백하고 다음 주기에 동일 id로 재시도한다."""
        if self._health_seconds <= 0:
            return
        now = self._clock()
        if (now - self._last_health_emit) < self._health_seconds:
            return
        key = f"local:host:{self._hostname}"
        tr = self._track(key)
        # 호스트 session_started가 아직 한 번도 emit되지 않은 상태
        # (seq==0 — 첫 배치 실패 롤백 직후 등)에서는 health 이벤트를
        # 미룬다. seq만 증가하면 다음 사이클의 is_new 판정이 어긋나
        # session_started가 영구 누락된다. _last_health_emit을 갱신하지
        # 않아 다음 사이클에 즉시 재시도된다.
        if tr.seq == 0:
            return
        try:
            metrics = self._health_probe() or {}
        except Exception as e:
            self._log.warning("host health probe failed: %s", e)
            metrics = {}
        self._last_health_emit = now  # 실패해도 주기는 유지 — 매 사이클 재시도 방지
        if not metrics:
            return
        pseudo = SessionSnapshot(
            session_key=key,
            title=self._hostname,
            status="rest",
            event_at=_now_iso(),
        )
        seq0 = tr.seq
        rec = self._record(pseudo, kind="host_metric", occurred_at=_now_iso())
        rec["metrics"] = metrics
        event = self.adapter.normalize(rec)
        resp = self.http.post_batch([event])
        # 이 이벤트는 사이클 diff 밖에서 emit되므로 _pending 커밋 대상이
        # 아니다 — seq 증가분만 유지(성공) 또는 복원(실패)한다.
        self._backup.pop(key, None)
        if resp is None:
            tr.seq = seq0
            self._log.warning("host_metric emit failed — will retry next interval")
            return
        accepted = 0
        results = resp.get("results") if isinstance(resp, dict) else None
        if isinstance(results, list):
            accepted = sum(
                1
                for r in results
                if isinstance(r, dict) and r.get("status") in ("accepted", "duplicate")
            )
        # 사이클 diff 밖 emit이라 super().cycle()의 저장 시점을 놓친다 —
        # seq 증가분을 즉시 영속화해야 재시작 후 동일 event_id 재사용
        # (서로 다른 metrics → 서버 conflict)을 막는다.
        self._maybe_save()
        self._log.info("host_metric emitted: keys=%d accepted=%d", len(metrics), accepted)


def _load_local_env() -> None:
    env_file = os.environ.get("AGENTCENTER_LOCAL_AGENT_ENV")
    if env_file:
        load_env_file(Path(env_file))


def main() -> int:
    # --status는 env 검증·인스턴스 락·이벤트 emit 없이 즉시 리포트하고
    # 종료한다 — 실행 중 데몬과 무관하게 진단용으로 쓸 수 있어야 한다.
    if "--status" in sys.argv[1:]:
        _load_local_env()
        return _print_status()
    # env 파일을 먼저 로드해야 로그 로테이션·상태 경로가 파일 내
    # AGENTCENTER_LOCAL_* 설정을 반영한다.
    _load_local_env()
    # launchd가 무한 append하는 stdout/stderr 로그의 크기 상한 가드 —
    # logging 설정 전에 수행해 회전 사실도 로그에 남길 수 있게 한다.
    _rotate_collector_log()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    base_url = os.environ.get("AGENTCENTER_BASE_URL", "").strip()
    token = os.environ.get("AGENTCENTER_CONNECTOR_TOKEN", "").strip()
    if not base_url or not token:
        logger.error("AGENTCENTER_BASE_URL and AGENTCENTER_CONNECTOR_TOKEN are required")
        return 2
    state_path = _state_path()
    # 단일 인스턴스 보장 — launchd/cron 중복 기동 시 seq 기준선이
    # 서로를 덮어쓰지 않게 state 파일 옆 락을 잡는다.
    lock_fh = acquire_instance_lock(state_path.with_name(state_path.name + ".lock"), "local-agent")
    if lock_fh is None:
        return 3
    collector = LocalAgentCollector(
        base_url=base_url,
        token=token,
        data_dir=Path.home(),
        state_path=state_path,
        poll_seconds=_env_float("AGENTCENTER_LOCAL_POLL_SECONDS", 30.0),
        heartbeat_seconds=_env_float("AGENTCENTER_LOCAL_HEARTBEAT_SECONDS", 60.0),
        max_sessions=_env_int("AGENTCENTER_LOCAL_MAX_SESSIONS", 50),
    )
    collector.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
