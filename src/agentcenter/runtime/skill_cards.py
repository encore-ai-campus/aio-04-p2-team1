"""Assistant 답변별 Skill 카드 — 계약 docs/assistant-skill-cards-v1.json (2026-12-13).

흐름
1. 그래프 tools 노드가 스킬 도구를 실행해 ok인 결과(권한 검사를 통과한 서버 dict)만
   `collect()`로 정규화해 실행 문맥에 모은다. 모델이 쓴 답변 문장·JSON은 카드에 쓰지 않는다.
2. finish 노드가 검증을 통과한 최종 답변일 때만 `runtime.skill_cards` 이벤트 1건으로 저장한다.
   검증 실패·근거 없음·검증 불가·실행 실패에서는 카드를 붙이지 않는다(status=withheld).
3. 읽는 쪽(스트림 done·GET·세션 이력)은 `load_for_reader()`로 최신 이벤트를 읽고
   요청자 기준으로 다시 검사한다(본인 기기·본인 동의·레이더 접근 게이트). 통과하지 못한 카드는
   빼고 개수만 `redacted_count`로 알린다. 저장된 카드는 과거 조회 스냅샷(snapshot=true)이다.

외부 텍스트(설명·저장소 설명·토픽·이름)는 데이터일 뿐이다. 이동 정보(navigation)는 서버가
확인한 식별자만 담고 URL은 만들지 않는다(UI가 검증 후 조합).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from ..services import radar_access

CONTRACT = "assistant-skill-cards-v1"
EVENT_TYPE = "runtime.skill_cards"
MAX_CARDS = 30
MAX_NOTICES = 12
_PINNED = re.compile(r"[0-9a-f]{40}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GITHUB = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_FAILED_OPERATION = frozenset({"failed", "blocked", "rolled_back", "partial", "cancelled"})
_DISPLAY_FROM_INSTALL = {
    "not_started": "not_started",
    "awaiting_inventory": "awaiting_inventory",
    "verified_installed": "verified_installed",
    "inventory_mismatch": "inventory_mismatch",
}
# 표시 상태의 뜻 — 도구 결과(생성 근거), 서버 작성 답, 검증 지침이 함께 쓰는 한 곳의 정의.
INSTALL_STATE_TEXT = {
    "not_started": "설치를 시작하지 않았습니다.",
    "processing": ("설치 요청 처리 중입니다. "
                   "파일 설치가 실제로 진행 중인지는 서버가 확인하지 못합니다."),
    "awaiting_inventory": ("설치 확인 중(인벤토리 반영 대기)입니다. "
                   "설치 완료로 확인되지 않았습니다."),
    "verified_installed": "서버 인벤토리에서 설치를 확인했습니다.",
    "inventory_mismatch": "설치 결과가 인벤토리와 일치하지 않아 검토가 필요합니다.",
    "failed": "설치 요청이 실패했거나 중단됐습니다.",
    "unknown": "설치 상태를 확인할 수 없습니다. 다시 조회해 주세요.",
}
# 도구가 "정상 결과가 아님"을 알리는 status 값 — 빈 정상 결과와 구분해 notices로 전한다.
_NOTICE_STATUSES = frozenset({
    "collector_required", "machine_not_found", "machine_required", "candidates_not_requested",
    "candidates_not_ready", "candidate_not_found",
})  # fmt: skip


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _s(value: Any, limit: int = 300) -> str | None:
    if value is None:
        return None
    text = str(value)[:limit]
    return text or None


def _sha(value: Any) -> str | None:
    text = str(value or "")
    return text if _SHA256.fullmatch(text) else None


def _pinned(value: Any) -> str | None:
    text = str(value or "")
    return text if _PINNED.fullmatch(text) else None


def _url(value: Any) -> str | None:
    text = str(value or "")
    return text if _GITHUB.fullmatch(text) else None


# ---- 도구 결과 → 카드 ----


def _own_skill(item: dict[str, Any], *, detail: bool) -> dict[str, Any]:
    ident = {
        "machine_id": str(item.get("machine_id") or ""),
        "source_id": str(item.get("source_id") or ""),
        "name": str(item.get("name") or ""),
    }
    digest = _sha(item.get("package_sha256"))
    inspection = item.get("inspection") or {}
    card: dict[str, Any] = {
        "kind": "own_skill",
        "key": "own_skill:" + ":".join(ident.values()),
        "identity": ident,
        "machine_name": _s(item.get("machine_name"), 120),
        "enabled": bool(item.get("enabled")),
        "version": _s(item.get("version"), 80),
        "description": {"text": _s(item.get("description")), "provenance": "skill_frontmatter"},
        "description_ko": (
            {"text": _s(item.get("description_ko")), "basis": item.get("description_ko_basis")}
            if item.get("description_ko")
            else None
        ),
        "package": {"sha256": digest, "identifiable": digest is not None},
        "inspection": {
            "state": inspection.get("state") or "uninspected",
            "risk": inspection.get("risk"),
            "completeness": inspection.get("completeness"),
            "finding_count": inspection.get("finding_count"),
            "stale": inspection.get("uninspected_reason") == "stale",
            "uninspected_reason": inspection.get("uninspected_reason"),
            "inspected_at": inspection.get("inspected_at"),
        },
        "observed_at": item.get("synced_at"),
        "detail": detail,
        "navigation": {"target": "skill_manager", **ident, "package_sha256": digest},
    }
    if detail:
        card["file_count"] = item.get("file_count")
        card["license"] = _s(item.get("license"), 80)
    return card


def _radar_repo(item: dict[str, Any]) -> dict[str, Any]:
    repo = str(item.get("repo") or "")
    return {
        "kind": "radar_repo",
        "key": f"radar_repo:{repo}",
        "repo": repo,
        "url": _url(item.get("url")),
        "platform": _s(item.get("platform"), 40),
        "collected_date": _s(item.get("collected_date"), 20),
        "stars": item.get("stars") if isinstance(item.get("stars"), int) else None,
        "license": _s(item.get("license"), 80),
        "topics": [str(t)[:40] for t in (item.get("topics") or [])][:10],
        "description": _s(item.get("description")),
        "match": {"method": "keyword_contains", "fields": list(item.get("matched_fields") or [])},
        # 고정 commit·경로가 없으므로 탐색용 이동만 허용한다(설치 준비 아님).
        "install_ready": False,
        "navigation": {"target": "radar", "repo": repo, "commit": None, "path": None},
    }


def _catalog(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "catalog_candidate",
        "key": f"catalog_candidate:{item.get('version_id')}",
        "name": _s(item.get("name"), 200),
        "asset_id": _s(item.get("asset_id"), 128),
        "version_id": _s(item.get("version_id"), 128),
        "source_ref": _s(item.get("source_ref"), 200),
        "repo": _s(item.get("repo"), 200),
        "match": {"method": "keyword_bm25f", "rank": item.get("keyword_rank")},
        "install_ready": False,
        "navigation": None,
    }


def _radar_install_nav(repo: str, commit: Any, path: Any) -> dict[str, Any] | None:
    pinned = _pinned(commit)
    if not repo or not pinned or not path:
        return None
    return {"target": "radar_install", "repo": repo, "commit": pinned, "path": str(path)[:300]}


def _comparison(result: dict[str, Any], cand: dict[str, Any]) -> dict[str, Any]:
    repo = str(result.get("repo") or "")
    machine_id = str(result.get("machine_id") or "")
    path = cand.get("skill_path")
    return {
        "kind": "candidate_comparison",
        "key": f"candidate_comparison:{machine_id}:{repo}:{path}",
        "repo": repo,
        "commit_sha": _pinned(result.get("commit_sha")),
        "skill_path": _s(path, 300),
        "folder_name": _s(cand.get("folder_name"), 128),
        "local_target": {"machine_id": machine_id},
        "machine_name": None,
        "classification": cand.get("classification"),
        "basis": (result.get("basis") or {}).get(str(cand.get("classification"))),
        "matched_local": [
            {
                "name": _s(m.get("name"), 128),
                "source_id": _s(m.get("source_id"), 64),
                "enabled": bool(m.get("enabled")),
            }
            for m in cand.get("matched_local") or []
        ][:10],  # fmt: skip
        "same_name_different_package": [
            str(s)[:64] for s in cand.get("same_name_different_package") or []
        ],
        "package_identity_available": bool(cand.get("package_identity_available")),
        "functional_equivalence": "unverified",
        "navigation": _radar_install_nav(repo, result.get("commit_sha"), path),
    }


def _install_target(result: dict[str, Any]) -> dict[str, Any]:
    handoff = result.get("handoff") or {}
    repo = str(handoff.get("repo") or "")
    machine_id = str(handoff.get("machine_id") or "")
    return {
        "kind": "install_target",
        "key": (
            f"install_target:{machine_id}:{handoff.get('source_id')}:{repo}:"
            f"{handoff.get('skill_path')}"
        ),
        "status": result.get("status"),
        "repo": repo,
        "commit_sha": _pinned(handoff.get("commit_sha")),
        "skill_path": _s(handoff.get("skill_path"), 300),
        "machine_id": machine_id,
        "machine_name": None,
        "source_id": _s(handoff.get("source_id"), 64),
        "asset_version_id": _s(handoff.get("asset_version_id"), 128),
        "package_sha256": _sha(handoff.get("package_sha256")),
        "planned_folder_name": _s(handoff.get("planned_folder_name"), 128),
        "license_state": _s(handoff.get("license_state"), 80),
        "blockers": [{"code": str(b.get("code") or "")[:64]} for b in result.get("blockers") or []],
        "checks": {
            k: (result.get("checks") or {}).get(k)
            for k in (
                "server_feature",
                "install_capability",
                "collector_install_executor",
                "requires_license_acknowledgment",
            )
        },  # fmt: skip
        "classification": result.get("candidate_classification"),
        "navigation": _radar_install_nav(
            repo, handoff.get("commit_sha"), handoff.get("skill_path")
        ),
    }


def install_display(install: dict[str, Any]) -> str:
    """install.state → 표시 enum. 완료는 verified_installed(인벤토리 확인)일 때만."""
    state = str(install.get("state") or "")
    if state in _DISPLAY_FROM_INSTALL:
        return _DISPLAY_FROM_INSTALL[state]
    if not state or state == "unknown":
        return "unknown"
    if state in _FAILED_OPERATION:
        return "failed"
    # planned/scanning/awaiting_approval/applying/verifying 등 — 수집기 대기와 파일 설치 중을
    # 구분할 근거가 없으므로 일반 처리 중. completed 작업도 인벤토리 확인 전에는 완료가 아니다.
    return "processing"


def install_status_card(entry: dict[str, Any]) -> dict[str, Any]:
    install = entry.get("install") or {}
    consent_id = str(entry.get("id") or "")
    return {
        "kind": "install_status",
        "key": f"install_status:{consent_id}",
        "consent_id": consent_id,
        "consent_state": entry.get("state"),
        "expires_at": entry.get("expires_at"),
        "machine_id": _s(entry.get("machine_id"), 128),
        "machine_name": None,
        "source_id": _s(entry.get("skill_source_id"), 64),
        "planned_folder_name": _s(entry.get("planned_folder_name"), 128),
        "asset_version_id": _s(entry.get("asset_version_id"), 128),
        "package_sha256": _sha(entry.get("package_sha256")),
        "scan": {
            "scan_report_id": entry.get("scan_report_id"),
            "risk": entry.get("risk"),
            "completeness": entry.get("completeness"),
        },
        "license_state": _s(entry.get("license_state"), 80),
        "operation_id": install.get("operation_id"),
        "operation_status": install.get("operation_status"),
        "install_state": install.get("state"),
        "display": install_display(install),
        "observed_at": _now(),
        "refresh": {
            "method": "GET",
            "path": f"/api/v1/runtime/skill-cards/install-status/{consent_id}",
        },
        "navigation": None,
    }


def collect(tool: str, result: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """도구 결과 dict → (cards, notices). 모르는 도구·모양은 빈 값."""
    if not isinstance(result, dict):
        return [], []
    notices: list[dict[str, Any]] = []
    status = result.get("status")
    if status in _NOTICE_STATUSES:
        notices.append({"tool": tool, "status": status, "reason": _s(result.get("reason"), 64)})
    cards: list[dict[str, Any]] = []
    if tool == "skill_list_own":
        cards = [_own_skill(i, detail=False) for i in result.get("items") or []]
        if result.get("machine_found") is False:
            notices.append({"tool": tool, "status": "machine_not_found", "reason": None})
        elif not cards and status != "machine_required":
            notices.append({"tool": tool, "status": "empty", "reason": None})
        if (result.get("total") or 0) > len(cards):
            notices.append({"tool": tool, "status": "truncated", "reason": None})
    elif tool == "skill_detail_own":
        if result.get("found"):
            cards = [_own_skill(result, detail=True)]
        elif status != "machine_required":
            notices.append(
                {"tool": tool, "status": "not_found", "reason": _s(result.get("reason"), 64)}
            )
    elif tool == "radar_search" and status == "completed":
        radar = (result.get("radar") or {}).get("items") or []
        catalog = (result.get("catalog") or {}).get("items") or []
        cards = [_radar_repo(i) for i in radar] + [_catalog(i) for i in catalog]
        catalog_status = (result.get("catalog") or {}).get("status")
        if catalog_status and catalog_status != "completed":
            notices.append({"tool": tool, "status": "partial", "reason": _s(catalog_status, 64)})
        if not cards:
            notices.append({"tool": tool, "status": "empty", "reason": None})
    elif tool == "skill_compare_own" and status == "completed":
        cards = [_comparison(result, c) for c in result.get("candidates") or []]
        if not cards:
            notices.append({"tool": tool, "status": "empty", "reason": None})
        if (result.get("candidate_count") or 0) > len(cards):
            notices.append({"tool": tool, "status": "truncated", "reason": None})
    elif tool == "skill_install_target_own" and status in ("blocked", "ready_for_consent_screen"):
        cards = [_install_target(result)]
    elif tool == "skill_install_status_own":
        if result.get("found") is True:
            cards = [install_status_card(result)]
        elif result.get("found") is False:
            notices.append(
                {"tool": tool, "status": "not_found", "reason": _s(result.get("reason"), 64)}
            )
        else:
            cards = [install_status_card(e) for e in result.get("items") or []]
            if not cards:
                notices.append({"tool": tool, "status": "empty", "reason": None})
    return cards, notices


def server_answer_notices(answer: str) -> list[str]:
    """Keep server-written non-list lines; new notices need no client-side string list."""
    lines: list[str] = []
    for line in answer.splitlines():
        text = line.strip()
        if not text or re.match(r"^(?:[-*]\s+|\d+[.)]\s+)", text):
            continue
        if re.match(r"^(?:#{1,3}\s*|\*\*)?근거(?:\*\*)?(?:\s*:|\s*$)", text):
            break
        lines.append(text)
        if len(lines) == 30:
            break
    return lines


class CardCollector:
    """한 실행의 카드·알림 모음 — 키로 중복 제거, 상세 카드가 목록 카드를 대체한다."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.notices: list[dict[str, Any]] = []
        self.used = False
        self.truncated = False

    def add_result(self, tool: str, content: str, ok: bool) -> None:
        self.used = True
        if not ok:
            self._notice({"tool": tool, "status": "error", "reason": None})
            return
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            self._notice({"tool": tool, "status": "error", "reason": "unparsable_result"})
            return
        cards, notices = collect(tool, data)
        for notice in notices:
            self._notice(notice)
        for card in cards:
            key = card["key"]
            if key in self.cards and not card.get("detail"):
                continue
            if key not in self.cards and len(self.cards) >= MAX_CARDS:
                self.truncated = True
                continue
            self.cards[key] = card

    def _notice(self, notice: dict[str, Any]) -> None:
        if notice not in self.notices and len(self.notices) < MAX_NOTICES:
            self.notices.append(notice)

    def envelope(
        self, run_id: str, *, attach: bool, withheld_reason: str = "",
        answer_notices: list[str] | None = None,
    ) -> dict[str, Any]:
        cards = list(self.cards.values()) if attach else []
        status = "attached" if cards else ("empty" if attach else "withheld")
        return {
            "contract": CONTRACT,
            "run_id": run_id,
            "bundle_id": f"{run_id}:skill_cards",
            "status": status,
            "withheld_reason": None if attach else (withheld_reason or "answer_not_verified"),
            "snapshot": True,
            "observed_at": _now(),
            "cards": cards,
            "notices": self.notices if attach else [],
            **({"answer_notices": answer_notices if attach else []}
               if answer_notices is not None else {}),
            "truncated": self.truncated if attach else False,
            "limits": {"max_cards": MAX_CARDS, "max_notices": MAX_NOTICES},
            "redacted_count": 0,
        }


# ---- 읽기 시점 재검증 ----


def _latest_envelope(store: Any, org: str, run_id: str) -> dict[str, Any] | None:
    rows = store.list_events(org, resolved_run_id=run_id, type=EVENT_TYPE, limit=1)
    if not rows:
        return None
    try:
        payload = json.loads(rows[0].get("payload") or "{}")
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) and payload.get("contract") == CONTRACT else None


def _machine_if_owned(
    store: Any, org: str, user_id: str, machine_id: str
) -> dict[str, Any] | None:
    machine = store.get_machine(machine_id) if machine_id else None
    if (
        not machine
        or str(machine.get("organization_id") or "") != org
        or str(machine.get("owner_user_id") or "") != user_id
    ):
        return None
    return machine


def with_machine_name(
    store: Any, org: str, user_id: str, card: dict[str, Any], machine_id: str
) -> dict[str, Any]:
    """읽는 시점의 기기 이름 — 요청자가 지금 소유한 기기일 때만, 아니면 null."""
    machine = _machine_if_owned(store, org, user_id, machine_id)
    return {**card, "machine_name": _s(machine.get("name"), 120) if machine else None}


def _withheld(base: dict[str, Any], reason: str) -> dict[str, Any]:
    return {**base, "status": "withheld", "withheld_reason": reason, "cards": [], "notices": [],
            "answer_notices": [], "redacted_count": len(base.get("cards") or [])}  # fmt: skip


def revalidate(
    store: Any, org: str, user_id: str, envelope: dict[str, Any], settings: Any
) -> dict[str, Any]:
    """요청자 기준으로 카드를 다시 거른다. 실패는 닫힌 쪽(카드 제거)으로 처리한다."""
    if not user_id:
        return _withheld(envelope, "user_session_required")
    membership = store.get_membership(org, user_id) or {}
    if membership.get("status") != "active":
        return _withheld(envelope, "access_revoked")
    owned: dict[str, bool] = {}

    def own(machine_id: str) -> bool:
        if machine_id not in owned:
            owned[machine_id] = _machine_if_owned(store, org, user_id, machine_id) is not None
        return owned[machine_id]

    radar_allowed: bool | None = None
    kept: list[dict[str, Any]] = []
    redacted = 0
    for card in envelope.get("cards") or []:
        kind = card.get("kind")
        allow = True
        if kind == "own_skill":
            ident = card.get("identity") or {}
            allow = own(str(ident.get("machine_id") or ""))
            if allow:
                row = store.get_local_skill(org, machine_id=ident.get("machine_id", ""),
                                            source_id=ident.get("source_id", ""),
                                            name=ident.get("name", ""))  # fmt: skip
                if row is None:
                    current = "missing"
                elif _sha(row.get("package_sha256")) != (card.get("package") or {}).get("sha256"):
                    current = "changed"
                else:
                    current = "present"
                card = {**card, "current_state": current}
                if current == "present" and "enabled" in card:
                    # 조작 단추가 쓰는 값 — 답변 시점이 아니라 지금 인벤토리를 준다.
                    card["enabled"] = bool(row.get("enabled"))
        elif kind == "candidate_comparison":
            machine_id = str((card.get("local_target") or {}).get("machine_id") or "")
            allow = own(machine_id)
            if allow:
                card = with_machine_name(store, org, user_id, card, machine_id)
        elif kind == "install_target":
            allow = own(str(card.get("machine_id") or ""))
            if allow:
                card = with_machine_name(
                    store, org, user_id, card, str(card.get("machine_id") or "")
                )
        elif kind == "install_status":
            row = store.get_personal_install_consent(str(card.get("consent_id") or ""))
            allow = bool(
                row and row.get("organization_id") == org and row.get("user_id") == user_id
            )
            if allow:
                card = with_machine_name(
                    store, org, user_id, card, str(card.get("machine_id") or "")
                )
        elif kind in ("radar_repo", "catalog_candidate"):
            # catalog_candidate도 radar_search 결과로만 만들어진다 — 조회 시점에 레이더 접근이
            # 막히면 카탈로그 항목이 빈 채 돌아오므로(skill_tools), 읽기 재검증도 같은 게이트다.
            if radar_allowed is None:
                scope = SimpleNamespace(kind="session", user_id=user_id, org_id=org)
                radar_allowed = bool(
                    radar_access.safe_evaluate(store, settings, scope).get("allowed")
                )
            allow = radar_allowed
        else:
            allow = False  # 모르는 kind는 내보내지 않는다
        if allow:
            kept.append(card)
        else:
            redacted += 1
    status = envelope.get("status")
    if status == "attached" and not kept:
        status = "empty"
    return {**envelope, "status": status, "cards": kept, "redacted_count": redacted}


def load_for_reader(
    store: Any, org: str, run_id: str, user_id: str, settings: Any
) -> dict[str, Any] | None:
    """저장된 카드 묶음(없으면 None — 이 답변에는 구조화 결과가 없음)."""
    envelope = _latest_envelope(store, org, run_id)
    if envelope is None:
        return None
    return revalidate(store, org, user_id, envelope, settings)
