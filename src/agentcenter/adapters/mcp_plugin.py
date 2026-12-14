"""MCP·플러그인/확장 관리 어댑터 골격 (spec 003 US3, T043).

19_플랫폼_연동_가이드 §6.2 계약:
- MCP ``disconnect``는 **연결 설정 해제(detach)만** 수행한다 — 원격 서버
  삭제·원격 프로세스 종료·토큰 폐기를 자동으로 의미하거나 수행하지
  않는다. 결과 객체에 이 의미를 명시한다(US3 AC-3, FR-015).
- 같은 endpoint라도 사용자·OAuth scope·인증 identity가 다르면 별도
  연결로 유지한다 — 한 주체의 disconnect가 다른 인증의 연결을 건드리지
  않는다(IT-020).
- 공유 MCP·플러그인 하위 자산을 참조하는 대상의 remove 계획은 공유
  의존성과 다른 인증의 동일 endpoint 연결을 ``preserved``로 표시하고,
  무단 삭제는 ``shared_dependency``로 차단한다(US3 AC-2).
- 토큰 공유·코드 자동 병합 경로는 제공하지 않는다 — ``merge_apply``의
  자동 병합 실행은 M4 범위이며 본 어댑터는 merge 제안 생성만 다룬다.

본 모듈은 골격(계약)이다 — 실제 플랫폼 API 호출은 capability 실험
결과(verified_auto)에 따라 별도 구현한다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# T043 명시 — 본 어댑터가 제공하지 않는 경로.
TOKEN_SHARING_SUPPORTED = False
"""자격증명·토큰 공유 경로 없음 — 연결마다 독립 identity."""
AUTOMATIC_CODE_MERGE_SUPPORTED = False
"""코드 자동 병합 경로 없음 — merge_apply는 제안·승인 절차를 거친다."""

# disconnect 결과에 항상 포함되는 의미 명시 — 클라이언트가 원격 삭제·
# 프로세스 종료·토큰 폐기로 오해하지 않도록 계약으로 고정한다.
DISCONNECT_SEMANTICS: dict[str, Any] = {
    "performs": "connection_detach_only",
    "remote_server_deleted": False,
    "remote_process_terminated": False,
    "token_revoked": False,
    "note": (
        "disconnect는 클라이언트 측 연결 설정 해제만 의미한다. "
        "원격 MCP 서버 삭제·프로세스 종료·토큰 폐기를 자동으로 수행하거나 "
        "의미하지 않는다(19_플랫폼_연동_가이드 §6.2, FR-015)."
    ),
}


class SharedDependencyError(Exception):
    """공유 의존성이 있는 자산의 무단 삭제 시도 — shared_dependency 규칙."""

    code = "shared_dependency"

    def __init__(self, asset_id: str, preserved: list[dict[str, Any]]) -> None:
        super().__init__(f"공유 의존성이 남아 제거할 수 없다: {asset_id}")
        self.asset_id = asset_id
        self.preserved = preserved


@dataclass(frozen=True)
class SharedDependency:
    """공유 자산 의존 레코드 — asset_id 기준."""

    asset_id: str
    kind: str = "mcp"  # mcp | plugin | skill | extension
    endpoint: str = ""
    # 이 자산을 참조하는 주체 identity 목록(인증 단위 — P1/P2 등).
    consumers: tuple[str, ...] = ()
    # 같은 endpoint를 공유하지만 인증 identity가 다른 연결 목록.
    other_auth_connections: tuple[str, ...] = ()


@dataclass
class RemovalPlan:
    """remove 계획 분류 결과 — preserved/blocked를 명시한다."""

    removals: list[str] = field(default_factory=list)
    preserved: list[dict[str, Any]] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_blocked(self) -> bool:
        return bool(self.blocked)

    def to_dict(self) -> dict[str, Any]:
        return {
            "removals": list(self.removals),
            "preserved": list(self.preserved),
            "blocked": list(self.blocked),
        }


@dataclass(frozen=True)
class DisconnectResult:
    """disconnect 적용 결과 — 연결 해제만, 원격 부작용 없음을 명시."""

    connection_id: str
    detached: bool
    semantics: dict[str, Any] = field(default_factory=lambda: dict(DISCONNECT_SEMANTICS))
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "detached": self.detached,
            "semantics": dict(self.semantics),
            "detail": self.detail,
        }


def classify_removal_plan(
    requested_asset_ids: Iterable[str],
    dependencies: Mapping[str, SharedDependency] | Iterable[SharedDependency],
    *,
    requester_identity: str = "",
    permit_shared_removal: bool = False,
) -> RemovalPlan:
    """remove 대상 목록을 공유 의존성 기준으로 분류한다.

    - ``dependencies``가 없는 자산: 그대로 ``removals``.
    - 공유 자산(``consumers``가 요청자 외에 존재하거나
      ``other_auth_connections``가 있음):
      - ``permit_shared_removal=False``(기본)이면 ``blocked``에
        ``reason="shared_dependency"``로 기록 — 409 매핑은 호출부
        (operations 계층, T039)가 수행한다.
      - ``True``여도 다른 인증의 동일 endpoint 연결과 다른 소비자의
        참조는 ``preserved``로 표시한다 — 제거가 그들을 깨지 않는다.
    - 요청자 자기 연결의 disconnect는 별도 계획이며 이 함수의 제거
      대상이 아니다.
    """
    if isinstance(dependencies, Mapping):
        dep_map = dict(dependencies)
    else:
        dep_map = {d.asset_id: d for d in dependencies}

    plan = RemovalPlan()
    for asset_id in requested_asset_ids:
        dep = dep_map.get(asset_id)
        if dep is None:
            plan.removals.append(asset_id)
            continue

        other_consumers = tuple(c for c in dep.consumers if c != requester_identity)
        preserved_entries: list[dict[str, Any]] = []
        if other_consumers:
            preserved_entries.append(
                {
                    "asset_id": asset_id,
                    "kind": "shared_sub_asset",
                    "reason": "other_consumers_reference",
                    "consumers": list(other_consumers),
                }
            )
        for conn in dep.other_auth_connections:
            preserved_entries.append(
                {
                    "asset_id": asset_id,
                    "kind": "connection",
                    "reason": "other_auth_same_endpoint",
                    "connection": conn,
                    "endpoint": dep.endpoint,
                }
            )
        plan.preserved.extend(preserved_entries)

        if preserved_entries and not permit_shared_removal:
            plan.blocked.append(
                {
                    "asset_id": asset_id,
                    "reason": "shared_dependency",
                    "preserved": preserved_entries,
                }
            )
        else:
            plan.removals.append(asset_id)
    return plan


class MCPPluginAdapter:
    """MCP·플러그인/확장 관리 어댑터 골격.

    실제 플랫폼 연동은 capability 실험 결과에 따라 별도 구현한다.
    ``disconnect``는 연결 레코드의 detach만 표현하며 원격 서버·프로세스·
    토큰에 대한 어떤 조치도 암시하지 않는다.
    """

    def disconnect(
        self,
        *,
        connection_id: str,
        identity: str = "",
        endpoint: str = "",
    ) -> DisconnectResult:
        """연결 해제 — detach 의미만. 원격 삭제·종료·토큰 폐기 없음.

        ``identity``·``endpoint``는 기록용 — 같은 endpoint의 다른 인증
        연결은 이 호출의 영향 범위 밖이다.
        """
        return DisconnectResult(
            connection_id=connection_id,
            detached=True,
            semantics=dict(DISCONNECT_SEMANTICS),
            detail=(
                f"연결 {connection_id} 해제(identity={identity or 'unknown'}, "
                f"endpoint={endpoint or 'unknown'}) — 로컬 연결 설정만 "
                "해제되며 원격 서버·프로세스·토큰은 변경되지 않는다."
            ),
        )

    def record_capability(
        self,
        record_fn: Any,
        *,
        combo: Mapping[str, Any],
        verdict: str,
        evidence_ref: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """조합별 capability 기록 훅 — ``record_fn``은 experiment dict를
        받아 저장 결과를 반환하는 콜백이다(예:
        ``lambda exp: record_capability_experiment(store, exp)`` —
        순환 import 방지로 콜백 주입).

        ``combo`` 키: service, client, version, os, asset_type, action.
        ``verdict``는 support_level(verified_auto/guided/manual/
        investigating/unsupported). evidence_ref 없는 verified_auto는
        record_capability_experiment가 거부한다.
        """
        experiment = {
            "service": str(combo.get("service") or ""),
            "client": str(combo.get("client") or combo.get("client_family") or ""),
            "version": str(combo.get("version") or ""),
            "os": str(combo.get("os") or ""),
            "asset_type": str(combo.get("asset_type") or ""),
            "action": str(combo.get("action") or ""),
            "support_level": verdict,
            "evidence_ref": evidence_ref,
        }
        experiment.update(kwargs)
        return record_fn(experiment)


def preserved_for_other_auth(
    dependencies: Iterable[SharedDependency],
    *,
    identity: str,
) -> list[dict[str, Any]]:
    """주어진 identity의 disconnect/remove 계획에서 보존해야 할
    다른 인증의 동일 endpoint 연결 목록을 반환한다(IT-020)."""
    preserved: list[dict[str, Any]] = []
    for dep in dependencies:
        for conn in dep.other_auth_connections:
            preserved.append(
                {
                    "asset_id": dep.asset_id,
                    "kind": "connection",
                    "reason": "other_auth_same_endpoint",
                    "connection": conn,
                    "endpoint": dep.endpoint,
                }
            )
        others = [c for c in dep.consumers if c != identity]
        if others:
            preserved.append(
                {
                    "asset_id": dep.asset_id,
                    "kind": "shared_sub_asset",
                    "reason": "other_consumers_reference",
                    "consumers": others,
                }
            )
    return preserved
