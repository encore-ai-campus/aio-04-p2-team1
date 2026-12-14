"""기존 수집기 상태 → pc_collector 소스별 상태 이식 (B07).

pc_collector는 소스별로 `<state_dir>/<source>.json`을 쓰고 세션 키에 도구 접두어가
없다. 기존 통합 수집기(local_agent)는 `<tool>:<id>` 키로 한 파일에 담는다.
이식하지 않으면 새 수집기가 기준선 없이 시작해 누적 사용량을 전부 다시 보낸다.

- 기본은 미리보기(dry-run)다. 아무 파일도 쓰지 않는다. `--apply`일 때만 쓴다.
- 원본 상태 파일은 읽기만 한다(수정·삭제 없음).
- 모델별 원장은 새 세션 범위로 키를 바꾸고, 대기 이벤트의 ID·본문은 그대로 보존한다.
- 복원할 수 없는 원장 키는 거부한다. --accounting-scopes JSON 목록으로 원래 범위를 제공할 수 있다.
- 대상 파일이 이미 있으면 거부한다. 덮어쓰려면 `--force`(기존 파일은 .bak-<시각>으로 보존).
- Devin 키(`devin:`)는 이식하지 않는다(보류 방침).
- 통합 상태의 `codex:` 키는 토큰 기준선이 없어 이식하지 않는다(전용 Codex 상태가 기준).
- 통합 상태 옆의 `<이름>_local.json`(실행 추적용 소형 상태)도
  `local_agent_local.json`으로 같이 옮긴다.

사용 예:
  python scripts/migrate_collector_state.py --local-agent STATE.json \\
      --codex CODEX_STATE.json --dest DIR            # 미리보기
  ... --apply                                         # 실제 쓰기
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

# 접두어 → pc_collector 소스 이름. 나머지(local:…)는 local_agent로 둔다.
PREFIX_SOURCE = {"claude": "claude", "gemini": "gemini"}
# codex: 는 통합 상태가 세션 존재만 추적한다(WSL 실측).
# 토큰 기준선은 전용 Codex 상태가 기준이다.
SKIP_PREFIX = {"devin", "codex"}
ACCOUNTING_FIELDS = {"accounting_usage", "accounting_outbox", "accounting_baseline_prepared"}


def _vector(value: object) -> bool:
    return (isinstance(value, list) and len(value) == 3
            and all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x < (1 << 63)
                    for x in value))


def _validate_accounting(data: dict) -> None:
    if not isinstance(data.get("sessions"), dict):
        raise ValueError("sessions 객체가 필요하다")
    ledger, outbox = data.get("accounting_usage", {}), data.get("accounting_outbox", {})
    if not isinstance(ledger, dict) or not isinstance(outbox, dict):
        raise ValueError("accounting 원장/대기함은 객체여야 한다")
    if not isinstance(data.get("accounting_baseline_prepared", False), bool):
        raise ValueError("accounting 준비 표시는 bool이어야 한다")
    for key, value in ledger.items():
        if not isinstance(key, str) or not _vector(value):
            raise ValueError("잘못된 accounting 기준선")
    for key, item in outbox.items():
        if (not isinstance(key, str) or not isinstance(item, dict)
                or not _vector(item.get("totals")) or not isinstance(item.get("event"), dict)
                or not isinstance(item["event"].get("id"), str) or not item["event"]["id"]
                or item["event"].get("type") != "usage_reported"):
            raise ValueError("잘못된 accounting 전송 대기 자료")


def _destination(key: str) -> tuple[str, str]:
    prefix, sep, rest = key.partition(":")
    if sep and prefix in SKIP_PREFIX:
        raise ValueError("제외된 출처의 accounting 자료를 버릴 수 없다")
    if sep and prefix in PREFIX_SOURCE:
        if not rest:
            raise ValueError("빈 세션 키")
        return PREFIX_SOURCE[prefix], rest
    return "local_agent", key


def _scope_key(session_key: str, surface: str, turn_id: str) -> str:
    # CollectorEngine.accounting_key와 같은 JSON/해시 규약이다.
    return hashlib.sha256(json.dumps([session_key, surface, turn_id]).encode()).hexdigest()


def _accounting_routes(data: dict, scopes: list[dict] | None) -> dict[str, tuple[str, str]]:
    """해시를 추측하지 않고 확인 가능한 원래 범위로 재계산한다."""
    routes: dict[str, tuple[str, str]] = {}

    def add(session: str, surface: str, turn: str) -> None:
        source, new_session = _destination(session)
        old_key = _scope_key(session, surface, turn)
        route = (source, _scope_key(new_session, surface, turn))
        if old_key in routes and routes[old_key] != route:
            raise ValueError("accounting 범위 충돌")
        routes[old_key] = route

    models: set[str] = {"unknown"}
    for track in data["sessions"].values():
        if not isinstance(track, dict):
            raise ValueError("세션 상태는 객체여야 한다")
        models.update(v for k in ("model", "requested_model")
                      if isinstance(v := track.get(k), str) and v)
    for old_key, item in data.get("accounting_outbox", {}).items():
        event = item["event"]
        payload = event.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("대기 이벤트 payload는 객체여야 한다")
        model = payload.get("response_model")
        if isinstance(model, str) and model:
            models.add(model)
        # 관측 세션이 정리돼도 대기 봉투의 출처/세션/모델은 남아 있다.
        sid, surface, source = event.get("session_id"), payload.get("surface"), item.get("source")
        if source == "gemini":
            if (not isinstance(surface, str)
                    or not all(isinstance(x, str) and x for x in (sid, model))):
                raise ValueError("대기 이벤트의 원래 세션/출처/모델 범위가 없다")
            turn = f"antigravity-usage:{sid}:{hashlib.sha256(model.encode()).hexdigest()[:16]}"
            if _scope_key(f"gemini:{sid}", surface, turn) != old_key:
                raise ValueError("대기 이벤트 내용과 원장 키의 범위가 다르다")
            add(f"gemini:{sid}", surface, turn)
    for session, track in data["sessions"].items():
        if not session.startswith("gemini:"):
            continue
        sid, surface = session.partition(":")[2], track.get("surface", "")
        if not isinstance(surface, str):
            raise ValueError("잘못된 surface")
        turns = set()
        for field in ("turn_usage", "turn_seen_usage"):
            prior_turns = track.get(field, {})
            if not isinstance(prior_turns, dict):
                raise ValueError("잘못된 턴 원장")
            turns.update(t for t in prior_turns
                         if isinstance(t, str) and t.startswith(f"antigravity-usage:{sid}:"))
        turns.update(f"antigravity-usage:{sid}:{hashlib.sha256(m.encode()).hexdigest()[:16]}"
                     for m in models)
        for turn in turns:
            add(session, surface, turn)
    required = set(data.get("accounting_usage", {})) | set(data.get("accounting_outbox", {}))
    if scopes is not None:
        if not isinstance(scopes, list):
            raise ValueError("--accounting-scopes는 JSON 목록이어야 한다")
        for scope in scopes:
            if (not isinstance(scope, dict)
                    or set(scope) != {"session_key", "surface", "turn_id"}
                    or not all(isinstance(v, str) for v in scope.values())
                    or not scope["session_key"] or not scope["turn_id"]):
                raise ValueError("scope에는 session_key/surface/turn_id 문자열이 필요하다")
            if _scope_key(scope["session_key"], scope["surface"], scope["turn_id"]) not in required:
                raise ValueError("제공한 scope와 일치하는 원장/대기함 키가 없다")
            add(scope["session_key"], scope["surface"], scope["turn_id"])
    missing = required - routes.keys()
    if missing:
        raise ValueError(f"범위를 복원할 수 없는 accounting 키 {len(missing)}개: "
                         "--accounting-scopes로 원래 session_key/surface/turn_id를 제공해야 한다")
    return routes


def _load(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        raise SystemExit(f"상태 형식이 아님(sessions 객체 없음): {path}")
    _validate_accounting(data)
    return data


def split_local_agent(
    data: dict, accounting_scopes: list[dict] | None = None,
) -> tuple[dict[str, dict], list[str]]:
    """통합 상태를 소스별 문서로 나눈다. (문서들, 건너뛴 키 목록)."""
    _validate_accounting(data)
    meta = {k: v for k, v in data.items() if k != "sessions" and k not in ACCOUNTING_FIELDS}
    parts: dict[str, dict] = {
        name: {**copy.deepcopy(meta), "sessions": {}, "accounting_usage": {},
               "accounting_outbox": {}, "accounting_baseline_prepared": False}
        for name in ("claude", "gemini", "local_agent")
    }
    skipped: list[str] = []
    for key, val in data["sessions"].items():
        prefix, sep, rest = key.partition(":")
        if sep and prefix in SKIP_PREFIX:
            skipped.append(key)
        elif sep and prefix in PREFIX_SOURCE:
            if not rest:
                raise ValueError("빈 세션 키")
            parts[PREFIX_SOURCE[prefix]]["sessions"][rest] = copy.deepcopy(val)
        else:
            parts["local_agent"]["sessions"][key] = copy.deepcopy(val)
    routes = _accounting_routes(data, accounting_scopes)
    for field in ("accounting_usage", "accounting_outbox"):
        for old_key, value in data.get(field, {}).items():
            source, new_key = routes[old_key]
            if new_key in parts[source][field]:
                raise ValueError("이식할 accounting 키가 충돌한다")
            if field == "accounting_outbox":
                allowed = {source} if source != "local_agent" else {"local_agent", "local"}
                if value.get("source") not in allowed:
                    raise ValueError("대기 자료의 출처와 원장 범위가 다르다")
            parts[source][field][new_key] = copy.deepcopy(value)
    for source, doc in parts.items():
        if source == "gemini" or doc["accounting_usage"] or doc["accounting_outbox"]:
            doc["accounting_baseline_prepared"] = data.get("accounting_baseline_prepared", False)
    return parts, skipped


def build(
    local_agent: Path | None, codex: Path | None, accounting_scopes: list[dict] | None = None,
) -> tuple[dict[str, dict], list[str]]:
    docs: dict[str, dict] = {}
    skipped: list[str] = []
    if local_agent:
        docs, skipped = split_local_agent(_load(local_agent), accounting_scopes)
    if codex:
        docs["codex"] = _load(codex)  # Codex는 접두어 없는 키 그대로 복사
    return docs, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--local-agent", type=Path, help="기존 local_agent 상태 파일")
    ap.add_argument("--codex", type=Path, help="기존 codex 수집기 상태 파일")
    ap.add_argument("--dest", type=Path, required=True, help="pc_collector 상태 폴더")
    ap.add_argument("--accounting-scopes", type=Path,
                    help="불명확한 원장 키의 원래 범위 JSON 목록(session_key/surface/turn_id)")
    ap.add_argument("--apply", action="store_true", help="실제로 쓴다(없으면 미리보기)")
    ap.add_argument("--force", action="store_true", help="대상 파일이 있어도 백업 후 덮어씀")
    args = ap.parse_args(argv)

    if not args.local_agent and not args.codex:
        ap.error("--local-agent 또는 --codex 중 하나는 필요하다")
    for p in (args.local_agent, args.codex):
        if p and not p.is_file():
            raise SystemExit(f"원본 상태 파일이 없다: {p}")

    try:
        scopes = (json.loads(args.accounting_scopes.read_text(encoding="utf-8"))
                  if args.accounting_scopes else None)
        docs, skipped = build(args.local_agent, args.codex, scopes)
    except ValueError as exc:
        print(f"거부: {exc}", file=sys.stderr)
        return 2
    sidecars: dict[str, str] = {}
    if args.local_agent:
        side = args.local_agent.with_name(f"{args.local_agent.stem}_local.json")
        if side.is_file():
            sidecars["local_agent_local.json"] = side.read_text(encoding="utf-8")
    mode = "APPLY" if args.apply else "DRY-RUN(쓰지 않음)"
    print(f"[{mode}] 대상 폴더: {args.dest}")
    conflicts = []
    for name, doc in docs.items():
        target = args.dest / f"{name}.json"
        exists = target.exists()
        if exists:
            conflicts.append(target)
        print(f"  {name}.json: 세션 {len(doc['sessions'])}개"
              + (" (대상 파일 이미 있음)" if exists else ""))
        print(f"    모델별 원장 {len(doc.get('accounting_usage', {}))}개, "
              f"전송 대기 {len(doc.get('accounting_outbox', {}))}개")
    for name in sidecars:
        t = args.dest / name
        print(f"  {name}: 실행 추적 상태" + (" (대상 파일 이미 있음)" if t.exists() else ""))
        if t.exists():
            conflicts.append(t)
    if skipped:
        print(f"  건너뜀(Devin 보류·codex: 접두어): {len(skipped)}개")
    inputs = [p.resolve() for p in (args.local_agent, args.codex) if p]
    if args.local_agent:
        inputs.append(args.local_agent.with_name(f"{args.local_agent.stem}_local.json").resolve())
    targets = [args.dest / f"{name}.json" for name in docs]
    targets.extend(args.dest / name for name in sidecars)
    if any(t.resolve() == p or (t.exists() and p.exists() and t.samefile(p))
           for t in targets for p in inputs):
        print("거부: 대상 파일이 원본 상태 파일과 같다.", file=sys.stderr)
        return 2
    if conflicts and not args.force:
        print("거부: 대상 파일이 이미 있다. 덮어쓰려면 --force.", file=sys.stderr)
        return 2
    if not args.apply:
        return 0

    args.dest.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S") + f"-{time.time_ns()}"
    outputs = [(args.dest / f"{name}.json", json.dumps(doc, ensure_ascii=False))
               for name, doc in docs.items()]
    outputs.extend((args.dest / name, text) for name, text in sidecars.items())
    forbidden = {p.resolve() for p in inputs}
    forbidden |= {t.resolve() for t in targets}

    def _tmp_for(target: Path) -> Path:
        cand = target.with_name(f"{target.name}.tmp")
        n = 0
        while cand.exists() or cand.resolve() in forbidden:
            n += 1
            cand = target.with_name(f"{target.name}.{n}.tmp")
        return cand

    tmps = [_tmp_for(target) for target, _ in outputs]
    prepared: list[tuple[Path, Path]] = []
    done: list[tuple[Path, Path | None]] = []
    try:
        # 먼저 모든 출력을 임시 파일로 완성한다. 이 단계 실패는 대상에 손대지 않는다.
        for (target, text), tmp in zip(outputs, tmps, strict=True):
            tmp.write_text(text, encoding="utf-8")
            prepared.append((target, tmp))
        for target, tmp in prepared:
            # 백업은 rename이 아니라 복사다. 교체가 끝날 때까지 원본이 제자리에 남는다.
            backup = None
            if target.exists():
                backup = target.with_name(f"{target.name}.bak-{stamp}")
                shutil.copy2(target, backup)
            os.replace(tmp, target)
            done.append((target, backup))
    except OSError as exc:
        rollback_failed = False
        for target, backup in reversed(done):
            try:
                if backup is None:
                    target.unlink(missing_ok=True)
                else:
                    os.replace(backup, target)
            except OSError:
                rollback_failed = True
        # 부분 기록된 임시 파일까지 전부 정리한다(쓰기 도중 실패 포함).
        for tmp in tmps:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        if rollback_failed:
            print(f"실패: 일부 대상 복구에 실패했다 — 수동 확인 필요: {exc}", file=sys.stderr)
            return 2
        print(f"실패: 기존 대상 파일을 되돌렸다: {exc}", file=sys.stderr)
        return 1
    print("완료. 수집기가 꺼져 있는 상태에서 옮겨야 한다(실행 중이면 덮어써짐).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
