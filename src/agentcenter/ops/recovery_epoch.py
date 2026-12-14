"""recovery_epoch 외부 제어 저장소 — 발급·조회·검증 (FR-OPS-009, T007).

계약 (15 §7, 16 §4):
- epoch는 DB 백업과 "독립된" 운영 제어 저장소에서 발급·관리한다.
  기본 저장소는 `RECOVERY_EPOCH_FILE`(또는
  `AGENTCENTER_RECOVERY_EPOCH_FILE`)이 가리키는 파일 — DB와 다른
  볼륨/시크릿 경로에 둔다. compose.yml은 /run/secrets/recovery_epoch로
  주입한다.
- 파일이 설정되지 않은 환경(로컬 개발·테스트)은 Settings.recovery_epoch
  정수값으로 폴백한다 — 기존 spec 003 동작과 동일.
- 복원 시 epoch를 "증가"시켜 발급한다 — 옛 DB의 epoch 값으로 덮어쓰지
  않는다. 증가분만 허용하고 감소·동일 값 재발급은 거부한다.
- 실제 거부 판정은 services 계층이 settings.recovery_epoch과
  command/approval/connector 행의 epoch를 비교해 수행한다
  (recovery_epoch_mismatch 409 — spec 003 구현 재사용). 이 모듈은
  "현재 epoch의 원천"과 "복원 후 새 epoch 발급"만 담당한다.
- epoch 파일 쓰기는 임시 파일 + os.replace로 원자적이다 — 크래시 시
  반쪽 파일이 읽히지 않는다.
"""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

logger = logging.getLogger("agentcenter.ops.recovery_epoch")

EPOCH_ENV_NAMES = ("RECOVERY_EPOCH_FILE", "AGENTCENTER_RECOVERY_EPOCH_FILE")


class RecoveryEpochError(Exception):
    """epoch 제어 저장소 오류 — reason: missing | invalid | regression |
    not_configured | io_error."""

    def __init__(self, reason: str, message: str = "") -> None:
        self.reason = reason
        super().__init__(message or reason)


def epoch_file_path(settings: Any = None, env: dict[str, str] | None = None) -> str:
    """epoch 제어 파일 경로 해석 — 우선순위:
    settings.recovery_epoch_file → RECOVERY_EPOCH_FILE →
    AGENTCENTER_RECOVERY_EPOCH_FILE → "" (미설정)."""
    if settings is not None:
        configured = str(getattr(settings, "recovery_epoch_file", "") or "").strip()
        if configured:
            return configured
    src = os.environ if env is None else env
    for name in EPOCH_ENV_NAMES:
        value = str(src.get(name, "") or "").strip()
        if value:
            return value
    return ""


def _parse_epoch(raw: str, *, source: str) -> int:
    text = raw.strip()
    try:
        value = int(text)
    except ValueError as e:
        raise RecoveryEpochError(
            "invalid", f"recovery epoch file {source} does not contain an integer"
        ) from e
    if value < 1:
        raise RecoveryEpochError(
            "invalid", f"recovery epoch file {source} contains non-positive epoch"
        )
    return value


def read_epoch_file(path: str | os.PathLike[str]) -> int:
    """epoch 파일 읽기 — 없거나 비정상이면 fail-closed로 예외."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        raise RecoveryEpochError(
            "missing", f"recovery epoch control file unreadable: {p.name} ({type(e).__name__})"
        ) from e
    return _parse_epoch(raw, source=str(p))


def write_epoch_file(path: str | os.PathLike[str], epoch: int) -> None:
    """epoch 원자적 기록 — 같은 디렉터리 임시 파일 + os.replace."""
    if epoch < 1:
        raise RecoveryEpochError("invalid", "epoch must be >= 1")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=p.name + ".", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"{epoch}\n")
        os.replace(tmp_name, p)
    except OSError as e:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise RecoveryEpochError(
            "io_error", f"failed to write recovery epoch file {p.name} ({type(e).__name__})"
        ) from e


def initialize_epoch_file(
    path: str | os.PathLike[str], epoch: int = 1, *, force: bool = False
) -> int:
    """epoch 파일 최초 생성 — 이미 있으면 force 없이는 거부(덮어쓰기 금지).

    복원 리허설·신규 배포의 bootstrap 전용. 기존 epoch를 낮추거나
    같은 값으로 '재발급'하는 것은 이 함수의 책임이 아니다 — 복원 후
    전환은 bump_epoch을 사용한다."""
    p = Path(path)
    if p.exists() and not force:
        existing = read_epoch_file(p)
        raise RecoveryEpochError(
            "invalid",
            f"epoch file already exists with epoch={existing}; use bump_epoch",
        )
    write_epoch_file(p, epoch)
    return epoch


@contextmanager
def _epoch_lock(path: str | os.PathLike[str]) -> Iterator[None]:
    """epoch 파일 read-modify-write 구간의 프로세스 간 잠금.

    `<epoch>.lock` 파일에 flock(LOCK_EX)을 건다 — restore 절차와
    운영 중인 api/worker가 동시에 bump/read하지 않게 하기 위함이다.
    fcntl이 없는 플랫폼(Windows 개발)은 잠금 없이 진행한다 —
    단일 프로세스 테스트·개발 환경에서는 경합이 없다."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def current_epoch(settings: Any = None, env: dict[str, str] | None = None) -> int:
    """현재 유효 epoch — 파일 제어 저장소가 설정돼 있으면 그 값을 읽고,
    아니면 settings.recovery_epoch(기본 1)를 반환한다.

    파일이 있으면 파일이 진실의 원천이다 — DB 복원으로 옛 epoch가
    되살아나도 이 함수는 파일 값을 반환한다(15 §7 '과거 DB 값으로
    덮어쓰지 않는다')."""
    path = epoch_file_path(settings, env)
    if path:
        return read_epoch_file(path)
    if settings is not None:
        try:
            return int(getattr(settings, "recovery_epoch", 1) or 1)
        except (TypeError, ValueError):
            return 1
    return 1


def bump_epoch(
    settings: Any = None,
    env: dict[str, str] | None = None,
    *,
    actor: str = "",
    reason: str = "",
    store: Any = None,
) -> int:
    """새 epoch 발급 — 현재 값 +1을 제어 저장소에 기록한다.

    - 파일 미설정 + settings.recovery_epoch만 있으면 settings 객체의
      값을 증가시킨다(테스트·파일 없는 배포용 — 재시작 필요).
    - store가 주어지면 audit_logs에 epoch_bump 기록을 남긴다 —
      복원 절차의 감사 요건(15 §8 '복구 제어 상태·무효화 이력').
    반환: 새 epoch."""
    path = epoch_file_path(settings, env)
    if path:
        # read-modify-write를 lock 안에서 수행 — 동시 bump·읽기와의
        # 경합으로 epoch가 뒤로 가거나 같은 값으로 덮이는 것을 막는다.
        with _epoch_lock(path):
            current = read_epoch_file(path)
            new_epoch = current + 1
            write_epoch_file(path, new_epoch)
    else:
        if settings is None:
            raise RecoveryEpochError(
                "not_configured",
                "no recovery epoch control file and no settings — cannot issue epoch",
            )
        try:
            current = int(getattr(settings, "recovery_epoch", 1) or 1)
        except (TypeError, ValueError):
            current = 1
        new_epoch = current + 1
        try:
            settings.recovery_epoch = new_epoch
        except Exception:
            raise RecoveryEpochError(
                "not_configured",
                "settings.recovery_epoch is not writable — configure RECOVERY_EPOCH_FILE",
            ) from None

    logger.warning(
        "recovery epoch bumped %s -> %s actor=%s reason=%s",
        current if path else "settings",
        new_epoch,
        actor or "-",
        reason or "-",
    )
    if store is not None:
        try:
            store.audit(
                "",
                "system",
                actor or "recovery",
                "recovery_epoch_bump",
                {
                    "from_epoch": current,
                    "to_epoch": new_epoch,
                    "reason": reason or "",
                    "control": "file" if path else "settings",
                },
                decision="applied",
            )
        except Exception:
            # 감사 기록 실패가 epoch 전이를 롤백하지는 않는다 — epoch는
            # 이미 원자적으로 기록됐다. 실패는 로그로만 남긴다.
            logger.exception("failed to audit recovery_epoch_bump")
    return new_epoch


def assert_epoch_not_regressed(path: str | os.PathLike[str], candidate: int) -> None:
    """후보 epoch가 현재보다 작으면 거부 — 복원 DB의 옛 epoch를
    제어 저장소에 되돌리는 경로를 차단한다(방어용 보조 API)."""
    current = read_epoch_file(path)
    if candidate < current:
        raise RecoveryEpochError("regression", f"candidate epoch {candidate} < current {current}")
