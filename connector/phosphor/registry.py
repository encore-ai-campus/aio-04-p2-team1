"""ProviderRegistry — phosphor-hud Registry.swift 포팅 (spec 011 T037).

카탈로그 프로바이더 중 네이티브 리더가 아닌 것의 설치 여부를 탐지하고,
사용자가 More Providers에서 켜고 끈 override를 계산한다. 탐지 근거·
프로바이더 오버라이드는 리포트의 detected/provider_overrides_seen에
그대로 들어간다.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from connector.phosphor import _core as core
from connector.phosphor import accounts as accounts_mod

logger = logging.getLogger("agentcenter.phosphor.registry")

NATIVE_PROVIDERS = frozenset(
    {"claude", "codex", "antigravity", "grok", "grokbot", "copilot", "muse"}
)


@dataclass
class ProviderRegistry:
    """탐지 결과 + 활성 extras + 멀티계정 프로필."""

    home: Path = field(default_factory=lambda: Path.home())
    config_dir: Path = field(default_factory=lambda: accounts_mod.CONFIG_DIR)
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    detected: dict[str, str] = field(default_factory=dict)
    detected_at: Any = None
    profiles: list[Any] = field(default_factory=list)
    profile_problems: list[str] = field(default_factory=list)
    _probe: Any = None

    # -- 카탈로그 ------------------------------------------------------------

    @property
    def extras(self) -> list[Any]:
        """네이티브 리더가 아닌 카탈로그 프로바이더."""
        return [s for s in core.catalog_specs() if s.id not in NATIVE_PROVIDERS]

    # -- 탐지 ----------------------------------------------------------------

    def rescan(self, *, now: Any = None) -> dict[str, str]:
        """설치 감지 재실행 — 탐지는 싼 파일 검사만, 키는 속성만 조회."""
        detector = core.Detector(
            home=self.home, environment_path=self.env.get("PATH"), probe=self._probe
        )
        found = detector.detected()
        all_: dict[str, str] = dict(found)
        for spec in core.catalog_specs():
            if not core.has_source(spec, "apiKey"):
                continue
            env_name = getattr(spec, "api_key_env", None)
            if env_name and self.env.get(env_name, "").strip():
                all_[spec.id] = f"${env_name}"
            elif core.api_key_exists(spec):
                all_[spec.id] = "key in Keychain"
        # billing-screen만 있는 서비스도 화면을 읽었으면 "사용 중"으로 친다.
        screens = accounts_mod.screen_readings_all(self.config_dir)
        for spec in core.catalog_specs():
            if spec.id not in all_ and spec.id in screens:
                all_[spec.id] = "billing-screens.json"
        self.detected = all_
        self.detected_at = now
        self.load_profiles()
        return all_

    def load_profiles(self) -> None:
        result = accounts_mod.load_profiles(self.config_dir, home=str(self.home))
        self.profiles = result.profiles
        self.profile_problems = result.problems

    # -- 활성 계산 ------------------------------------------------------------

    def enabled_extras(self, overrides: dict[str, bool] | None = None) -> list[Any]:
        """ProviderSelection.enabled — override 우선, 없으면 detected."""
        on = set(core.ProviderSelection.enabled(self.extras, set(self.detected), overrides or {}))
        return [s for s in self.extras if s.id in on]

    def is_enabled(
        self,
        provider_id: str,
        overrides: dict[str, bool] | None = None,
        detected: dict[str, str] | None = None,
    ) -> bool:
        """Registry.isEnabled — override가 없으면 detected 기준."""
        overrides = overrides or {}
        detected = self.detected if detected is None else detected
        if provider_id in overrides:
            return bool(overrides[provider_id])
        return provider_id in detected

    @staticmethod
    def toggle(
        provider_id: str,
        overrides: dict[str, bool] | None = None,
        detected: dict[str, str] | None = None,
    ) -> dict[str, bool]:
        """Registry.toggle — 새 overrides dict 반환(원본 불변)."""
        overrides = dict(overrides or {})
        detected = detected or {}
        current = overrides.get(provider_id, provider_id in detected)
        overrides[provider_id] = not current
        return overrides

    # -- 보고 -----------------------------------------------------------------

    def report(self) -> dict[str, Any]:
        """detected + enabled extras + profiles — 리포트 섹션용."""
        return {
            "detected": dict(self.detected),
            "enabled_extras": [s.id for s in self.enabled_extras()],
            "profiles": [
                {
                    "id": p.id,
                    "provider": p.provider,
                    "name": p.name,
                    "home": p.home,
                    "config_dir": p.config_dir,
                    "keychain_service": p.keychain_service,
                }
                for p in self.profiles
            ],
            "profile_problems": list(self.profile_problems),
        }
