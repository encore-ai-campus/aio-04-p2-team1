"""Windows Skill 어댑터 — 계약 우선(fake-first) 구현 (spec 003 US3, T042).

02_시스템상세설계서 §5.2 계약:
- 명령은 install/remove/enable/disable/requery 등 허용 작업으로 한정.
- 어댑터가 실행할 수 있는 바이너리와 인자를 구성하고 **셸 문자열 보간을
  피한다** — argv는 항상 ``list[str]``이며 단일 문자열·셸 명령 행은
  받지 않는다. ``subprocess`` 호출은 ``shell=False``가 전제다.
- 적용 범위 밖 경로·심볼릭 링크 우회·압축 경로 탈출은 거부한다.
- 적용 전 구성 백업과 현재 해시 비교를 수행하고, 외부 수동 변경이
  감지되면 덮어쓰지 않고 차단한다(``ConfigurationDrift``).
- 완료 판정은 명령 종료 코드가 아니라 **클라이언트 재조회(re-query)
  일치**로만 한다 — exit 0만으로 completed가 되지 않는다(US3 AC-1).

실제 Windows 실행은 IT-022 opt-in 실험(별도 승인·임시 대상) 범위다.
본 모듈은 인터페이스와 ``FakeSkillAdapter``만 제공한다.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any, Protocol, runtime_checkable

# 허용 작업 enum — 02 §5.2 "허용된 작업 유형·인자·대상만 처리".
ACTIONS = frozenset({"install", "remove", "enable", "disable", "requery"})

# 계약상 허용 바이너리 기본값. 실제 대상 버전의 공식 명령은 IT-022
# 실험에서 확인해 인스턴스별로 좁혀 구성한다(문서 확인만으로 verified_auto
# 부여 금지 — capability_exp 모듈 참조).
DEFAULT_ALLOWED_BINARIES = frozenset(
    {
        "claude",
        "claude.exe",
        "claude.cmd",
        "gemini",
        "gemini.cmd",
        "gemini.exe",
        "powershell.exe",
        "pwsh.exe",
        "pwsh",
        "fake-skill",
    }
)

# 인자 안전 상한 — 비정상적으로 긴 인자·NUL 바이트는 argv 구성 단계에서 거부.
_MAX_ARG_LEN = 4096
_ARG_FORBIDDEN_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 상태 변경을 일으키는 쓰기 작업 — requery는 읽기 전용.
_WRITE_ACTIONS = frozenset({"install", "remove", "enable", "disable"})


class AdapterReject(Exception):
    """어댑터 계약 거부 — 허용 바이너리/인자/경로 이탈 등."""


class ConfigurationDrift(AdapterReject):
    """적용 전 현재 구성 해시가 기대와 다름 — 외부 수동 변경 감지.

    덮어쓰기 금지 원칙(02 §5.2): drift가 있으면 쓰기 명령을 발행하지 않는다.
    """


@dataclass(frozen=True)
class CommandArgv:
    """검증된 argv — 항상 리스트 형태. 셸 문자열은 표현 불가."""

    action: str
    argv: tuple[str, ...]

    def as_list(self) -> list[str]:
        return list(self.argv)


@dataclass(frozen=True)
class BackupRecord:
    """적용 전 구성 백업 — 복원 계획·drift 비교의 기준."""

    backup_id: str
    configuration_hash: str
    taken_at: str
    state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandResult:
    """외부 실행기 반환 — exit_code만으로 완료를 판정하지 않는다."""

    argv: tuple[str, ...]
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


@dataclass
class AdapterContext:
    """한 번의 변경 시도에 필요한 대상·범위 컨텍스트.

    state_provider는 클라이언트의 현재 구성(설치된 skill 목록 등)을
    반환하는 읽기 콜백 — 재조회(re-query) 증거의 원천이다.
    """

    client_id: str
    client_version: str
    os_name: str
    asset_id: str = ""
    machine_id: str = ""
    allowed_roots: tuple[str, ...] = ()
    state_provider: Callable[[], Mapping[str, Any]] | None = None
    # 변경 후 기대 상태 — install이면 True(존재해야 함), remove면 False.
    expect_present: bool = True


@dataclass
class ChangeResult:
    """변경 시도 결과 — status는 재조회 일치로만 completed가 된다."""

    status: str  # completed | failed | partial | blocked
    action: str
    exit_code: int | None
    requery_matched: bool
    backup: BackupRecord | None
    evidence: dict[str, Any] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "action": self.action,
            "exit_code": self.exit_code,
            "requery_matched": self.requery_matched,
            "backup_id": self.backup.backup_id if self.backup else "",
            "evidence": dict(self.evidence),
            "reasons": list(self.reasons),
        }


class SkillRunner(Protocol):
    """실행기 계약 — argv 리스트만 받고 셸을 경유하지 않는다."""

    def run(self, argv: list[str], *, timeout_s: float) -> CommandResult: ...


@runtime_checkable
class SkillRunnerFn(Protocol):
    """동일 계약의 함수형 실행기 — ``adapter.runner()``가 반환하는 형태."""

    def __call__(self, argv: list[str], *, timeout_s: float) -> CommandResult: ...


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_arg(arg: str) -> str:
    if not isinstance(arg, str):
        raise AdapterReject(f"argv 항목은 str이어야 한다: {type(arg).__name__}")
    if len(arg) > _MAX_ARG_LEN:
        raise AdapterReject("argv 항목이 최대 길이를 초과했다")
    if _ARG_FORBIDDEN_RE.search(arg):
        raise AdapterReject("argv 항목에 제어 문자가 포함됐다")
    return arg


def _is_within(root: str, candidate: str) -> bool:
    """candidate가 root 아래인지 — realpath 기준·대소문자 무시(Windows)."""
    try:
        return os.path.commonpath([root, candidate]) == root
    except ValueError:
        return False


def assert_allowed_path(path: str, allowed_roots: Sequence[str]) -> str:
    """대상 경로가 허용 루트 안인지 검증하고 정규화된 경로를 반환한다.

    거부 조건(02 §5.2):
    - ``..`` 구성요소를 포함한 상위 탈출
    - 허용 루트 밖의 절대 경로(다른 드라이브·UNC 포함)
    - 심볼릭 링크/정션을 통한 실경로 탈출(realpath 비교)
    - 빈 경로·NUL 바이트
    """
    if not isinstance(path, str) or not path.strip():
        raise AdapterReject("대상 경로가 비어 있다")
    if "\x00" in path:
        raise AdapterReject("대상 경로에 NUL 바이트가 있다")
    pure = PurePath(path)
    if ".." in pure.parts:
        raise AdapterReject(f"경로 상위 탈출(..) 거부: {path!r}")
    if not allowed_roots:
        raise AdapterReject("허용 루트가 지정되지 않았다 — deny-by-default")

    # realpath로 심볼릭 링크·정션을 해소한 뒤 루트 포함 여부를 비교한다.
    resolved = os.path.realpath(path)
    roots = [os.path.realpath(r) for r in allowed_roots]
    norm_resolved = os.path.normcase(resolved)
    for root in roots:
        norm_root = os.path.normcase(root)
        if _is_within(norm_root, norm_resolved):
            return resolved
    raise AdapterReject(f"허용 루트 밖 경로 거부: {path!r}")


def configuration_hash(state: Mapping[str, Any]) -> str:
    """구성 상태의 정규화 JSON SHA-256 — 스냅샷 비교용."""
    canonical = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class WindowsSkillAdapter:
    """Windows Skill 변경 계약 어댑터.

    실제 실행 없이 argv 구성·경로 검증·백업·해시 비교·재조회 증거
    수집의 계약만 정의한다. ``runner``는 호출자가 주입하며(실행은
    IT-022 opt-in 실험), ``FakeSkillAdapter``가 테스트용 구현이다.
    """

    def __init__(
        self,
        *,
        allowed_binaries: frozenset[str] | set[str] | None = None,
        default_timeout_s: float = 60.0,
    ) -> None:
        self.allowed_binaries = frozenset(
            allowed_binaries if allowed_binaries is not None else DEFAULT_ALLOWED_BINARIES
        )
        self.default_timeout_s = default_timeout_s
        self._backup_seq = 0

    # ---- argv 구성 (셸 문자열 보간 금지) ----

    def build_argv(
        self,
        action: str,
        *,
        binary: str,
        args: Sequence[str] = (),
    ) -> CommandArgv:
        """허용 바이너리·인자로 argv를 구성한다.

        ``args``는 해당 클라이언트 버전의 공식 문서가 지정한 인자다 —
        어댑터는 임의 명령을 만들지 않고 바이너리 allowlist·인자 안전성만
        검증한다. 문자열 하나를 넘기면(셸 행위) 거부한다.
        """
        if action not in ACTIONS:
            raise AdapterReject(f"허용되지 않은 작업: {action!r}")
        if isinstance(args, (str, bytes)):
            raise AdapterReject("args는 문자열이 아니라 인자 시퀀스여야 한다")
        if binary not in self.allowed_binaries:
            raise AdapterReject(f"허용되지 않은 바이너리: {binary!r}")
        argv = [binary, action, *[_validate_arg(a) for a in args]]
        return CommandArgv(action=action, argv=tuple(argv))

    # ---- 적용 전 백업·현재 해시 비교 ----

    def capture_backup(self, ctx: AdapterContext) -> BackupRecord:
        """현재 구성을 읽어 백업 레코드를 만든다 — 쓰기 전 항상 호출."""
        state = self._read_state(ctx)
        self._backup_seq += 1
        return BackupRecord(
            backup_id=f"bak-{self._backup_seq:04d}",
            configuration_hash=configuration_hash(state),
            taken_at=_utc_now_iso(),
            state=copy.deepcopy(dict(state)),
        )

    def verify_current(self, ctx: AdapterContext, expected_hash: str) -> None:
        """현재 구성 해시가 기대와 다르면 ConfigurationDrift — 쓰기 차단."""
        if not expected_hash:
            return
        current = configuration_hash(self._read_state(ctx))
        if current != expected_hash:
            raise ConfigurationDrift(
                f"구성 drift 감지: expected={expected_hash[:12]}… "
                f"current={current[:12]}… — 외부 변경을 덮어쓰지 않는다"
            )

    def _read_state(self, ctx: AdapterContext) -> Mapping[str, Any]:
        if ctx.state_provider is None:
            raise AdapterReject("state_provider 없음 — 구성 조회 불가")
        state = ctx.state_provider()
        if not isinstance(state, Mapping):
            raise AdapterReject("state_provider는 Mapping을 반환해야 한다")
        return state

    # ---- 재조회(re-query) 증거 ----

    def requery(self, ctx: AdapterContext) -> dict[str, Any]:
        """클라이언트 재조회 — 실제 인식·잔여 구성을 읽는 증거 인터페이스.

        완료 판정의 유일한 근거다. 서브클래스/실행 어댑터는 클라이언트의
        공식 조회 경로(목록 명령·설정 파일 재읽기)를 구현한다.
        """
        state = self._read_state(ctx)
        return {
            "client_id": ctx.client_id,
            "client_version": ctx.client_version,
            "os": ctx.os_name,
            "asset_id": ctx.asset_id,
            "state": copy.deepcopy(dict(state)),
            "queried_at": _utc_now_iso(),
        }

    def requery_matched(self, evidence: Mapping[str, Any], ctx: AdapterContext) -> bool:
        """재조회 결과가 기대 상태와 일치하는지 — 완료 판정 기준.

        기본 구현: state["skills"](또는 state 최상위 asset 키)에서
        ``ctx.asset_id``의 존재 여부가 ``ctx.expect_present``와 같은지 본다.
        실제 클라이언트별 인식 형식은 실험에서 확정한다.
        """
        state = evidence.get("state")
        if not isinstance(state, Mapping):
            return False
        skills = state.get("skills")
        if isinstance(skills, Mapping):
            present = ctx.asset_id in skills
        elif isinstance(skills, (list, tuple)):
            present = any(
                isinstance(item, Mapping) and str(item.get("id") or item.get("name") or "")
                == ctx.asset_id
                for item in skills
            ) or ctx.asset_id in skills
        else:
            present = ctx.asset_id in state
        return present == ctx.expect_present

    # ---- 변경 오케스트레이션 (계약 수준) ----

    def apply(
        self,
        ctx: AdapterContext,
        *,
        action: str,
        binary: str,
        args: Sequence[str] = (),
        runner: SkillRunner | SkillRunnerFn,
        expected_configuration_hash: str = "",
        timeout_s: float | None = None,
    ) -> ChangeResult:
        """install/remove 등의 변경을 계약 순서로 수행한다.

        1. argv 구성 검증(허용 바이너리·인자)
        2. 적용 전 백업 캡처
        3. ``expected_configuration_hash``가 있으면 현재 해시 비교 —
           drift 시 쓰기 없이 blocked
        4. runner로 argv 실행(종료 코드만으로는 완료 판정 안 함)
        5. 재조회로 실제 인식·잔여 구성 확인 → 일치 시에만 completed
        """
        if action not in _WRITE_ACTIONS:
            raise AdapterReject(f"쓰기 작업이 아니다: {action!r}")
        cmd = self.build_argv(action, binary=binary, args=args)

        backup = self.capture_backup(ctx)
        try:
            self.verify_current(ctx, expected_configuration_hash)
        except ConfigurationDrift as exc:
            return ChangeResult(
                status="blocked",
                action=action,
                exit_code=None,
                requery_matched=False,
                backup=backup,
                reasons=["configuration_drift", str(exc)],
            )

        # SkillRunner 프로토콜 또는 argv→CommandResult 콜백 모두 허용.
        run_impl: Callable[..., CommandResult]
        if isinstance(runner, SkillRunnerFn):
            run_impl = runner
        else:
            run_impl = runner.run
        result = run_impl(cmd.as_list(), timeout_s=timeout_s or self.default_timeout_s)
        evidence = self.requery(ctx)
        matched = self.requery_matched(evidence, ctx)

        reasons: list[str] = []
        if result.timed_out:
            reasons.append("command_timed_out")
        if result.exit_code != 0:
            reasons.append(f"exit_code={result.exit_code}")
        if not matched:
            reasons.append("requery_mismatch")

        if result.timed_out or result.exit_code != 0:
            status = "failed"
        elif matched:
            status = "completed"
        else:
            # 종료 코드는 성공했지만 재조회가 기대 상태와 다름 —
            # 부분 반영 가능성이 있으므로 completed로 승격하지 않는다.
            status = "partial"
        return ChangeResult(
            status=status,
            action=action,
            exit_code=result.exit_code,
            requery_matched=matched,
            backup=backup,
            evidence={
                "argv": list(cmd.argv),
                "stdout": result.stdout,
                "stderr": result.stderr,
                "timed_out": result.timed_out,
                "requery": evidence,
            },
            reasons=reasons,
        )


class FakeSkillAdapter(WindowsSkillAdapter):
    """테스트용 in-memory Skill 클라이언트 — 실제 프로세스 실행 없음.

    ``client_state``는 ``{"skills": {asset_id: {...}}}`` 형태의 가짜
    클라이언트 상태다. ``runner()``가 반환하는 실행기는 argv의 action과
    마지막 인자(asset id)를 해석해 상태를 변경하고 ``executed``에 기록한다.
    """

    def __init__(
        self,
        *,
        allowed_roots: Sequence[str] = ("/",),
        state: Mapping[str, Any] | None = None,
        allowed_binaries: frozenset[str] | set[str] | None = None,
    ) -> None:
        super().__init__(allowed_binaries=allowed_binaries or {"fake-skill"})
        self.client_state: dict[str, Any] = {
            "skills": dict((state or {}).get("skills") or {})
        }
        self.executed: list[list[str]] = []
        self._allowed_roots = tuple(allowed_roots)

    def context(self, asset_id: str, *, expect_present: bool = True) -> AdapterContext:
        return AdapterContext(
            client_id="fake-client",
            client_version="0.0.0-fake",
            os_name="windows",
            asset_id=asset_id,
            allowed_roots=self._allowed_roots,
            state_provider=lambda: self.client_state,
            expect_present=expect_present,
        )

    def runner(self):
        """argv를 해석해 client_state를 변경하는 가짜 실행기."""

        def run(argv: list[str], *, timeout_s: float) -> CommandResult:
            self.executed.append(list(argv))
            action = argv[1] if len(argv) > 1 else ""
            asset_id = argv[-1] if argv else ""
            if action == "install":
                self.client_state["skills"][asset_id] = {"id": asset_id}
            elif action == "remove":
                self.client_state["skills"].pop(asset_id, None)
            return CommandResult(argv=tuple(argv), exit_code=0)

        return run

    def install_asset(self, asset_id: str, path: str | None = None) -> None:
        """테스트 편의 — 가짜 클라이언트에 자산을 직접 등록한다."""
        entry: dict[str, Any] = {"id": asset_id}
        if path is not None:
            entry["path"] = path
        self.client_state["skills"][asset_id] = entry

    def remove_asset(self, asset_id: str) -> None:
        self.client_state["skills"].pop(asset_id, None)
