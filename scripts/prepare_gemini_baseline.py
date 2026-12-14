"""Antigravity(gemini) 모델별 기준선 준비 (B07).

pc_collector의 gemini 소스는 모델별 사용량 원장(`accounting_usage`)을 상태 파일에
둔다. 기준선이 없는 상태로 처음 수집하면 Antigravity의 과거 누적 사용량 전체가
"오늘 새로 쓴 것"으로 서버에 전송된다. 이 스크립트는 이미 쓴 만큼을 기준선으로
기록해 그 재전송을 막는다. 상태 이식 도구(`migrate_collector_state.py`) 뒤에 쓴다.

- 기본은 미리보기(dry-run)다. 아무 파일도 쓰지 않는다. `--apply`일 때만 쓴다.
- 읽기 대상(Antigravity 대화 폴더)은 수정하지 않는다.
- 상태 파일(`<state-dir>/gemini.json`)에서는 `accounting_usage`·
  `accounting_baseline_prepared` 두 항목만 바꾼다. 세션 추적, 전송 대기함은 그대로다.
- 이미 준비된 상태면 아무것도 하지 않는다(재실행해도 과거분·새 증가분이 중복·누락되지 않는다).
- 쓰기 전에 `gemini.json.bak-<시각>` 백업을 만든다. 쓰기는 임시 파일 → 교체 방식이다.
- 스캔이 실패하거나 계량 대상이 하나도 없으면 아무것도 쓰지 않고 중단한다.
- 수집기가 실행 중이면(상태 보고 파일이 최근에 갱신됨) 중단한다. 반드시 수집기를 끄고 실행한다.
- 대상 상태 파일이 없으면 중단한다(`--allow-new`로 새로 만들 수 있다).

사용 예(저장소 루트에서):
  python scripts/prepare_gemini_baseline.py --state-dir DIR           # 미리보기
  python scripts/prepare_gemini_baseline.py --state-dir DIR --apply   # 실제 쓰기
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

RUNNING_WINDOW_SECONDS = 120  # 상태 보고 파일이 이보다 최근이면 수집기가 도는 것으로 본다.


class PrepareError(Exception):
    """사용자에게 그대로 보여 줄 중단 사유."""


class _NoNetwork:
    def __getattr__(self, name: str):
        raise RuntimeError("기준선 준비 중에는 네트워크를 쓰지 않는다")


def _read_state(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PrepareError(
            f"{path} 가 깨져 있다. 검증된 사본으로 복구한 뒤 다시 실행한다."
        ) from exc
    if not isinstance(raw, dict):
        raise PrepareError(f"{path} 는 JSON 객체여야 한다.")
    return raw


def _check_not_running(state_dir: Path, ignore_running: bool) -> None:
    status = state_dir / "pc-status.json"
    if ignore_running or not status.exists():
        return
    age = time.time() - status.stat().st_mtime
    if age < RUNNING_WINDOW_SECONDS:
        raise PrepareError(
            f"수집기가 실행 중으로 보인다(pc-status.json이 {age:.0f}초 전에 갱신됨). "
            "수집기를 끈 뒤 다시 실행한다(확인했다면 --ignore-running)."
        )


def prepare(
    state_dir: Path,
    data_dir: Path | None,
    *,
    apply: bool,
    allow_new: bool,
    allow_empty: bool,
    ignore_running: bool,
) -> int:
    import connector.pc_collector as pcc
    from connector.collector_common import CollectorState
    from connector.scanners.gemini import scan_gemini_all

    if not state_dir.is_dir():
        raise PrepareError(f"상태 폴더가 없다: {state_dir}")
    state_path = state_dir / "gemini.json"
    if state_path.exists():
        raw = _read_state(state_path)
        try:
            CollectorState.from_dict(raw)  # 기존 상태가 정상인지 검증(원장·대기함 포함)
        except ValueError as exc:
            raise PrepareError(f"기존 상태 검증 실패: {exc}") from exc
    elif allow_new:
        raw = {
            "version": 1,
            "sessions": {},
            "accounting_usage": {},
            "accounting_outbox": {},
            "accounting_baseline_prepared": False,
        }
    else:
        raise PrepareError(
            f"{state_path} 가 없다. 먼저 migrate_collector_state.py로 상태를 이식한다"
            "(처음부터 새로 시작하려면 --allow-new)."
        )
    _check_not_running(state_dir, ignore_running)

    spec = pcc.SOURCE_REGISTRY["gemini"]
    source_dir = data_dir or pcc._resolve_data_dir(spec)
    if source_dir is None or not Path(source_dir).is_dir():
        raise PrepareError(f"Antigravity 대화 폴더가 없다: {source_dir}")

    print(f"상태 파일 : {state_path}{'' if state_path.exists() else ' (새로 만듦)'}")
    print(f"읽는 폴더 : {source_dir}")
    print(
        f"기존 상태 : 세션 {len(raw.get('sessions', {}))}개, "
        f"원장 {len(raw.get('accounting_usage', {}))}키, "
        f"전송 대기 {len(raw.get('accounting_outbox', {}))}건, "
        f"준비 표시 {raw.get('accounting_baseline_prepared') is True}"
    )

    if raw.get("accounting_baseline_prepared") is True:
        print("이미 기준선이 준비돼 있다. 변경 없음.")
        return 0

    # 엔진을 쓰기용이 아니라 키 계산·검증용으로만 쓴다(상태는 복사본 파일이 아니라 raw에서 로드).
    engine = spec.factory(
        http=_NoNetwork(),
        base_url="http://127.0.0.1:1",
        token="x",  # noqa: S106
        state_path=state_path,
        data_dir=source_dir,
        poll_seconds=30,
        heartbeat_seconds=60,
    )
    try:
        states = scan_gemini_all(
            Path(source_dir), time.time(), max_sessions=0, include_inactive=True
        )
    except Exception as exc:  # 스캔 실패를 0으로 간주하지 않는다.
        raise PrepareError(f"대화 폴더 스캔 실패, 아무것도 쓰지 않는다: {exc}") from exc
    buckets = [
        (s, b) for s in states for b in (s.turns or ()) if getattr(b, "is_accounting", False)
    ]
    sessions_with = len({s.session_key for s, _ in buckets})
    print(
        f"스캔      : 세션 {len(states)}개(비활성 포함), "
        f"계량 대상 세션 {sessions_with}개, 모델 항목 {len(buckets)}개"
    )
    if not buckets and not allow_empty:
        raise PrepareError(
            "계량 대상이 하나도 없다. 비어 있는 기준선은 과거분 재전송을 막지 못하므로 "
            "쓰지 않는다(의도한 경우 --allow-empty)."
        )

    seeded = engine.seed_accounting_baseline(states)
    if not engine.state.accounting_baseline_prepared:
        raise PrepareError("기준선 준비가 완료로 표시되지 않았다. 아무것도 쓰지 않는다.")
    new_ledger = {
        k: v
        for k, v in engine.state.accounting_usage.items()
        if k not in raw.get("accounting_usage", {})
    }
    totals = [sum(v[i] for v in new_ledger.values()) for i in range(3)]
    print(
        f"추가될 기준선: 모델 항목 {seeded}개 "
        f"(입력 {totals[0]:,} / 출력 {totals[1]:,} / 캐시 {totals[2]:,})"
    )

    if not apply:
        print("미리보기만 했다. 쓰려면 --apply를 붙인다.")
        return 0

    merged = dict(raw)
    merged["accounting_usage"] = dict(engine.state.accounting_usage)
    merged["accounting_baseline_prepared"] = True
    merged.setdefault("sessions", {})
    merged.setdefault("accounting_outbox", {})
    # 쓰기 전 마지막 검증: 합친 결과가 수집기가 읽을 수 있는 형태여야 한다.
    CollectorState.from_dict(merged)
    if state_path.exists():
        backup = state_path.with_name(f"{state_path.name}.bak-{time.strftime('%Y%m%dT%H%M%S')}")
        backup.write_bytes(state_path.read_bytes())
        print(f"백업      : {backup}")
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state_path)
    print(f"완료. 기준선 {seeded}개를 기록했다. 수집기를 시작해도 이 분량은 다시 전송되지 않는다.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity 모델별 기준선 준비(기본 미리보기)")
    parser.add_argument("--state-dir", required=True, type=Path, help="pc_collector 상태 폴더")
    parser.add_argument(
        "--data-dir", type=Path, help="Antigravity 대화 폴더(기본: 수집기와 같은 규칙)"
    )
    parser.add_argument("--apply", action="store_true", help="실제로 쓴다(기본은 미리보기)")
    parser.add_argument("--allow-new", action="store_true", help="gemini.json이 없으면 새로 만든다")
    parser.add_argument(
        "--allow-empty", action="store_true", help="계량 대상이 0개여도 기준선을 쓴다"
    )
    parser.add_argument("--ignore-running", action="store_true", help="수집기 실행 감지를 무시한다")
    args = parser.parse_args(argv)
    try:
        return prepare(
            args.state_dir,
            args.data_dir,
            apply=args.apply,
            allow_new=args.allow_new,
            allow_empty=args.allow_empty,
            ignore_running=args.ignore_running,
        )
    except PrepareError as exc:
        print(f"중단: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
