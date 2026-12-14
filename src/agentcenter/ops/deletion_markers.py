"""삭제표식 별도 내구 저장소 — FR-OPS-012, T024 (15 §5·§7).

계약:
- 삭제표식은 "백업보다 최신"일 수 있으므로 DB 백업과 분리된 내구
  저장소에서 관리한다. 기본 위치는 artifact_root와 같은 상위의
  `deletion_markers.jsonl`(append-only JSONL) — compose에서는
  `AGENTCENTER_DELETION_MARKER_PATH`로 별도 마운트를 지정할 수 있다.
- 마커에는 삭제한 "원문"을 저장하지 않는다 — 최소 메타데이터만:
  marker_id·recorded_at·organization_id·대상 종류·대상 식별자·
  삭제 범위·보존 근거·접근 정책 분류(15 §3 '삭제표식' 행).
- 복원 시 apply_markers가 최신 마커를 DB/artifact에 재적용한다 —
  백업 시점 이후의 삭제 요구가 되살아나지 않게 한다.
- 마커 파일은 append-only — 기존 행 수정·삭제 API를 제공하지 않는다.
  유출 방지를 위해 조직 ID·객체 ID 이상의 개인 식별자는 기록하지 않는다.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from ..store.util import _iso, _now

logger = logging.getLogger("agentcenter.ops.deletion_markers")

MARKER_SCHEMA_VERSION = 1


def marker_store_path(settings: Any = None, env: dict[str, str] | None = None) -> Path:
    """삭제표식 저장소 경로 — 우선순위:
    AGENTCENTER_DELETION_MARKER_PATH → <artifact_root>/../deletion_markers.jsonl
    → ./data/deletion_markers.jsonl."""
    src = os.environ if env is None else env
    explicit = str(src.get("AGENTCENTER_DELETION_MARKER_PATH", "") or "").strip()
    if explicit:
        return Path(explicit)
    if settings is not None:
        root = getattr(settings, "artifact_root", None)
        if root:
            return Path(root).parent / "deletion_markers.jsonl"
    return Path("data/deletion_markers.jsonl")


def record_marker(
    *,
    organization_id: str,
    target_kind: str,
    target_id: str,
    deleted_at: str = "",
    scope: str = "",
    retention_basis: str = "",
    access_policy: str = "ops-restricted",
    path: str | os.PathLike[str] | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """삭제표식 1건 append — 반환은 기록된 마커 dict.

    target_kind: 'artifact' | 'organization' | 'object' 등 도메인 분류.
    target_id: artifact_refs.id / organization id / asset id 등.
    개인정보 원문·파일 내용은 받지 않는다(계약상 입력 금지)."""
    marker = {
        "v": MARKER_SCHEMA_VERSION,
        "marker_id": uuid.uuid4().hex,
        "recorded_at": _iso(_now()) or "",
        "deleted_at": deleted_at or (_iso(_now()) or ""),
        "organization_id": organization_id or "",
        "target_kind": target_kind,
        "target_id": target_id,
        "scope": scope,
        "retention_basis": retention_basis,
        "access_policy": access_policy,
    }
    p = Path(path) if path else marker_store_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(marker, ensure_ascii=False, sort_keys=True) + "\n")
    logger.info(
        "deletion marker recorded id=%s kind=%s org=%s",
        marker["marker_id"],
        target_kind,
        organization_id or "-",
    )
    return marker


def iter_markers(path: str | os.PathLike[str] | None = None, *, settings: Any = None):
    """마커 파일을 순서대로 읽는다 — 손상 행은 건너뛰고 로그만 남긴다
    (복원 경로에서 부분 손상이 전체 복원을 막지 않게)."""
    p = Path(path) if path else marker_store_path(settings)
    if not p.exists():
        return
    with p.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                marker = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("deletion marker line %d unreadable — skipped", lineno)
                continue
            if isinstance(marker, dict):
                yield marker


def list_markers(
    *, organization_id: str = "", path: str | os.PathLike[str] | None = None, settings: Any = None
) -> list[dict[str, Any]]:
    """마커 전체 조회 — organization_id를 주면 해당 조직만."""
    out = []
    for m in iter_markers(path, settings=settings):
        if organization_id and str(m.get("organization_id") or "") != organization_id:
            continue
        out.append(m)
    return out


def apply_markers(store: Any, markers: list[dict[str, Any]]) -> dict[str, int]:
    """삭제표식을 DB/artifact에 재적용 — 복원 후 호출(15 §6-6).

    - target_kind='artifact': store.mark_artifact_deleted(target_id) —
      이미 삭제됐으면 rowcount 0으로 집계만 한다.
    - target_kind='organization': 조직 단위 삭제 — 소속 artifact_ref를
      일괄 삭제 표식한다(조직 자체 삭제는 도메인 서비스 책임 — 여기서는
      복원 재적용 관점의 artifact 차단만 수행).
    반환: {"artifact_marked": n, "organization_marked": n, "skipped": n}."""
    stats = {"artifact_marked": 0, "organization_marked": 0, "skipped": 0}
    for m in markers:
        kind = str(m.get("target_kind") or "")
        target_id = str(m.get("target_id") or "")
        org = str(m.get("organization_id") or "")
        if not target_id:
            stats["skipped"] += 1
            continue
        if kind == "artifact":
            try:
                if store.mark_artifact_deleted(target_id):
                    stats["artifact_marked"] += 1
            except Exception:
                logger.exception("failed to re-apply deletion marker %s", m.get("marker_id"))
                stats["skipped"] += 1
        elif kind == "organization":
            # 조직 삭제 마커 — 해당 조직의 미삭제 artifact_ref를 전부 표식.
            # limit 상한을 넘는 조직도 누락 없이 처리하기 위해
            # keyset 페이지네이션으로 끝까지 순회한다(단일 페이지면
            # 앞쪽만 재적용되고 나머지 삭제 요구가 되살아난다).
            try:
                # keyset 페이지네이션 — mark_artifact_deleted가 deleted_at을
                # 바꾸므로 OFFSET은 행이 빠진다. id 커서로 끝까지 순회한다.
                last_id = ""
                page = 500
                while True:
                    rows = store._conn.execute(
                        "SELECT id FROM artifact_refs"
                        " WHERE organization_id=? AND deleted_at IS NULL AND id>?"
                        " ORDER BY id LIMIT ?",
                        (org, last_id, page),
                    ).fetchall()
                    if not rows:
                        break
                    for r in rows:
                        rid = str(r["id"] or "")
                        if store.mark_artifact_deleted(rid):
                            stats["artifact_marked"] += 1
                        if rid > last_id:
                            last_id = rid
                    if len(rows) < page:
                        break
                stats["organization_marked"] += 1
            except Exception:
                logger.exception("failed to re-apply organization marker %s", m.get("marker_id"))
                stats["skipped"] += 1
        else:
            # 'object' 등 비-artifact 대상 — 도메인별 삭제 경로가 복원
            # 절차에 연결돼 있지 않으면 재적용 불가 → skipped로 보고한다
            # (성공으로 집계하지 않는다).
            stats["skipped"] += 1
    return stats


def main() -> int:
    """`python -m agentcenter.ops.deletion_markers <cmd>` — 마커 CLI.

    삭제 API/도메인 서비스가 아직 없는 단계에서도 ops가 수동으로
    삭제표식을 기록·조회할 수 있게 한다(백업 후 삭제 재적용의 입력).
    복원 시 재적용은 scripts/restore.sh → run_post_restore가 수행한다."""
    import argparse

    parser = argparse.ArgumentParser(prog="agentcenter.ops.deletion_markers")
    parser.add_argument("--path", default="", help="마커 파일 경로(기본: 계약 경로)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="삭제표식 1건 append")
    p_rec.add_argument("--org", required=True, dest="organization_id")
    p_rec.add_argument("--kind", required=True, dest="target_kind")
    p_rec.add_argument("--target-id", required=True, dest="target_id")
    p_rec.add_argument("--scope", default="")
    p_rec.add_argument("--retention-basis", default="")
    p_rec.add_argument("--access-policy", default="ops-restricted")

    p_list = sub.add_parser("list", help="마커 조회")
    p_list.add_argument("--org", default="", dest="organization_id")

    args = parser.parse_args()
    path = args.path or None

    if args.cmd == "record":
        marker = record_marker(
            organization_id=args.organization_id,
            target_kind=args.target_kind,
            target_id=args.target_id,
            scope=args.scope,
            retention_basis=args.retention_basis,
            access_policy=args.access_policy,
            path=path,
        )
        print(json.dumps(marker, ensure_ascii=False, sort_keys=True))
        return 0

    markers = list_markers(organization_id=args.organization_id, path=path)
    print(json.dumps({"count": len(markers), "markers": markers}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
