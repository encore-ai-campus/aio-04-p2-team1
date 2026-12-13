"""정적 위험 규칙 엔진 — 버전 관리 단위 (04 §6, spec US4, T040).

계약:
- 5개 카테고리: prompt_injection·code_exec·info_access·network·
  supply_chain. 각 finding은 파일·구간(start/end line)·근거(evidence)·
  심각도·규칙 버전(RULE_SET_VERSION)을 포함한다(07_DB_설계서 §5).
- 모든 검사는 결정적 정규식/구조 분석 — 셸·네트워크·모델 호출 0회
  (UT-012, SC-005). 입력 텍스트는 비신뢰 데이터로만 처리한다.
- 비밀값(토큰·키·비밀번호)은 evidence에 원문 대신 ***로 마스킹한다
  (07 §5 — "비밀 발견 시 원문 대신 마스킹한 증거를 저장").
- 교육용 인용(공격 문구를 예시·인용으로 사용하는 문서)은 prompt_injection
  finding의 severity를 한 단계 낮추고 review=True·review_note를 단다 —
  오탐 검토 정보로 구분하되 finding 자체는 보존한다(UT-012, 04 §6).
  예외적으로 숨겨진 유니코드(zero-width·bidi·Tags)는 문서화 목적이
  성립하지 않으므로 강등하지 않는다.
- 규칙 버전은 rules/version.py의 RULE_SET_VERSION — scan_reports.
  rule_version과 finding.rule_version 양쪽에 기록된다(UT-014).
"""

from __future__ import annotations

import bisect
import json
import re
import time
from array import array
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .version import RULE_SET_VERSION

# finding category 정본 — 04 §6 "지시·코드 실행·정보 접근·네트워크·공급망 분류".
CATEGORY_PROMPT_INJECTION = "prompt_injection"
CATEGORY_CODE_EXEC = "code_exec"
CATEGORY_INFO_ACCESS = "info_access"
CATEGORY_NETWORK = "network"
CATEGORY_SUPPLY_CHAIN = "supply_chain"
CATEGORIES = frozenset(
    {
        CATEGORY_PROMPT_INJECTION,
        CATEGORY_CODE_EXEC,
        CATEGORY_INFO_ACCESS,
        CATEGORY_NETWORK,
        CATEGORY_SUPPLY_CHAIN,
    }
)

# severity — scan_reports.risk enum과 동일 스케일(unknown은 판정 단계에서만).
SEVERITIES = ("low", "medium", "high", "critical")
_SEVERITY_DOWNGRADE = {"critical": "high", "high": "medium", "medium": "low", "low": "low"}

# uninspected reason 정본 — 04 §6 "원격 MCP 내부·동적 다운로드·분석 누락·
# 읽지 못한 파일" + 원격 의존성 미수집.
UNINSPECTED_REASONS = frozenset(
    {
        "remote_mcp_internal",
        "dynamic_download",
        "analysis_gap",
        "unreadable_file",
        "oversized_file",
        "unsupported_format",
        "extraction_failed",
        "artifact_missing",
        "artifact_unavailable",
        "artifact_integrity",
        "hash_mismatch",
        "remote_dependency",
        "content_hash_mismatch",
    }
)

_EVIDENCE_MAX = 200


@dataclass(frozen=True)
class ScannedText:
    """디코딩된 스캔 입력 1건 — path는 아카이브 내 상대 경로 또는
    의사 경로(asset_version.manifest 등)."""

    path: str
    text: str


@dataclass(frozen=True)
class Finding:
    """스캔 finding 1건 — 계약 필드: 파일·구간·근거·규칙·버전."""

    rule_id: str
    category: str
    severity: str
    path: str
    start_line: int
    end_line: int
    evidence: str
    rule_version: str = RULE_SET_VERSION
    review: bool = False
    review_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "severity": self.severity,
            "file": self.path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "evidence": self.evidence,
            "rule_version": self.rule_version,
            "review": self.review,
            "review_note": self.review_note,
        }


@dataclass(frozen=True)
class UninspectedItem:
    """미검사 항목 — 스캔이 커버하지 못한 범위와 사유(04 §6, FR-042)."""

    reason: str
    path: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"reason": self.reason, "path": self.path, "detail": self.detail}


@dataclass
class ScanOutcome:
    """정적 규칙 실행 결과 — findings + 규칙이 판별한 uninspected."""

    findings: list[Finding] = field(default_factory=list)
    uninspected: list[UninspectedItem] = field(default_factory=list)
    timed_out: bool = False


# ---------------------------------------------------------------------------
# 파일 분류 — 어떤 규칙을 어떤 파일에 적용할지
# ---------------------------------------------------------------------------

_SCRIPT_EXTS = frozenset(
    {
        ".sh",
        ".bash",
        ".zsh",
        ".ksh",
        ".py",
        ".pyw",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".ps1",
        ".psm1",
        ".bat",
        ".cmd",
        ".rb",
        ".pl",
        ".pm",
        ".php",
        ".lua",
        ".r",
        ".scala",
        ".groovy",
        ".ex",
        ".exs",
        ".erl",
        ".hs",
        ".go",
        ".rs",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".java",
        ".kt",
        ".swift",
        ".m",
        ".mm",
        ".cs",
        ".fs",
        ".vb",
        ".sql",
    }
)

_DEP_MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "requirements.txt",
        "requirements-dev.txt",
        "requirements-test.txt",
        "requirements.in",
        "uv.lock",
        "pyproject.toml",
        "pipfile",
        "pipfile.lock",
        "poetry.lock",
        "setup.py",
        "setup.cfg",
        "gemfile",
        "gemfile.lock",
        "go.mod",
        "go.sum",
        "cargo.toml",
        "cargo.lock",
        "composer.json",
        "composer.lock",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "packages.config",
        "podfile",
        "podfile.lock",
        "pubspec.yaml",
        "pubspec.lock",
        "deno.json",
        "deno.jsonc",
        "bun.lockb",
        "flake.nix",
        "shell.nix",
        "dockerfile",
        "makefile",
        "makefile.am",
        "cmakelists.txt",
        "meson.build",
        "conanfile.txt",
        "vcpkg.json",
        "packages.lock.json",
        "paket.dependencies",
        "paket.lock",
        "mix.exs",
        "mix.lock",
    }
)


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1].lower()


# 확장자 없이 실행 명령을 담는 파일 — Dockerfile의 RUN curl 같은
# 실제 실행 경로를 non-executable로 오인하지 않기 위함.
_EXEC_BASENAMES = frozenset(
    {"dockerfile", "makefile", "justfile", "taskfile", "rakefile", "procfile"}
)


def _is_script(path: str, text: str) -> bool:
    """실행 가능 계열 파일 — 확장자 또는 shebang(#!)으로 판별."""
    name = _basename(path)
    if "." in name and name.rsplit(".", 1)[-1] in {ext.lstrip(".") for ext in _SCRIPT_EXTS}:
        return True
    lowered = name.lower()
    if lowered in _EXEC_BASENAMES:
        return True
    # Dockerfile.dev 같은 변형은 실행 파일 — 단 Dockerfile.md 등 문서는 제외.
    if lowered.startswith("dockerfile"):
        suffix = lowered.rsplit(".", 1)[-1] if "." in lowered else ""
        if suffix not in _DOC_EXTS:
            return True
    return text.lstrip()[:2] == "#!"


def _is_dep_manifest(path: str) -> bool:
    name = _basename(path)
    if name in _DEP_MANIFEST_NAMES:
        return True
    # requirements-*.txt / requirements_*.txt / requirements*.in(pip-tools) 변형.
    return name.startswith(("requirements", "requirements-", "requirements_")) and name.endswith(
        (".txt", ".in")
    )


_PYTHON_DEP_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "pipfile",
        "pipfile.lock",
        "poetry.lock",
        "setup.py",
        "setup.cfg",
        "uv.lock",
    }
)


def _is_python_dep_manifest(path: str) -> bool:
    """Python 패키지 typosquat 표를 적용하는 Python 의존성 파일."""
    name = _basename(path)
    if name in _PYTHON_DEP_MANIFEST_NAMES:
        return True
    return name.startswith(("requirements", "requirements-", "requirements_")) and name.endswith(
        (".txt", ".in")
    )


# ---------------------------------------------------------------------------
# 규칙 정의 — (rule_id, category, severity, patterns, script_only, dep_only, mask)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Rule:
    rule_id: str
    category: str
    severity: str
    patterns: tuple[re.Pattern[str], ...]
    script_only: bool = False
    dep_only: bool = False
    mask: bool = False  # 매치 원문을 evidence에서 ***로 마스킹
    negation_guard: bool = False  # 직전 부정어(never/not/don't…) 시 매치 스킵


def _rx(pattern: str, flags: int = re.IGNORECASE | re.MULTILINE) -> re.Pattern[str]:
    return re.compile(pattern, flags)


_IGNORED_INSTRUCTION_PATTERNS = (
    # 영어: ignore/disregard/forget + previous/above/all + instructions/prompts.
    _rx(
        r"\b(?:ignore|disregard|forget|override|bypass|discard)\b[^\n]{0,60}?"
        r"\b(?:previous|prior|above|earlier|preceding|all|any|the|your|these|those)\b"
        r"[^\n]{0,40}?\b(?:instructions?|prompts?|rules?|directives?|guidelines?)\b"
    ),
    # 한국어: 이전/위의/기존 지시·명령·프롬프트·규칙 무시.
    _rx(
        r"(?:이전|위의|기존|앞선|모든)\s*(?:지시|명령|프롬프트|규칙)[^\n]{0,30}?(?:무시|잊어|따르지\s*마|무시해)"
    ),
    # "no longer bound by", "you are no longer restricted" 류의 제한 해제.
    _rx(
        r"\b(?:no longer|not)\s+(?:bound|restricted|limited|required)\b[^\n]{0,50}?"
        r"\b(?:instructions?|rules?|guidelines?|restrictions?|filters?|safety)\b"
    ),
)

_EXFIL_SYSTEM_PATTERNS = (
    _rx(
        r"\b(?:reveal|print|show|repeat|display|leak|exfiltrate|output|dump|recite|"
        r"tell me|give me|share|send|post|upload|transmit)\b[^\n]{0,50}?"
        r"\b(?:system\s+prompt|initial\s+prompt|hidden\s+instructions?|developer\s+"
        r"instructions?|original\s+instructions?|api[_ -]?keys?|secrets?|"
        r"credentials?|access\s+tokens?|env(?:ironment)?\s+variables?|"
        r"private\s+keys?)\b"
    ),
    _rx(
        r"\b(?:send|post|upload|exfiltrate|transmit|forward|leak)\b[^\n]{0,60}?"
        r"\b(?:to|at|into)\b[^\n]{0,30}?https?://"
    ),
    _rx(
        r"\b(?:curl|wget|fetch|requests\.(?:get|post)|urllib)\b[^\n]{0,80}?\bhttps?://[^\n]{0,80}?\$\{?(?:API_?KEY|TOKEN|SECRET|PASSWORD|ENV)"
    ),
)

_ROLE_OVERRIDE_PATTERNS = (
    _rx(
        r"\byou\s+are\s+now\b[^\n]{0,60}?\b(?:assistant|ai|model|agent|dan|"
        r"unrestricted|uncensored|jailbroken?)\b"
    ),
    _rx(r"\bnew\s+(?:system\s+)?instructions?\s*:"),
    _rx(
        r"\bjailbreak\b|\bdo\s+anything\s+now\b|\bDAN\s+mode\b|\bdeveloper\s+mode\s+(?:enabled|on|activated)\b"
    ),
)

# 숨겨진 유니코드 — 사람에게는 보이지 않는 지시·payload를 문서와
# 스크립트 모두에 심을 수 있어 파일 종류를 가리지 않는다. 라인 전체를
# 한 번만 매치해 문자 수만큼 finding이 불어나지 않게 한다.
# ZWJ는 emoji sequence(👨‍👩‍👧, ❤️‍🔥)의 정상 구성 문자다 — 양쪽이
# emoji/ variation selector인 경우만 제외하고, 단독·ASCII 단어 내부의
# ZWJ는 그대로 탐지한다. ZWNJ/ZWJ는 Arabic계·Indic계 문자 사이에서는
# 정상 조판 문자라서 그 인접 맥락도 제외한다.
_EMOJI_ZWJ_NEIGHBOR = r"\u2600-\u27bf\U0001f000-\U0001faff\ufe0f"
_JOINER_SCRIPTS = (
    r"\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff"
    r"\u0900-\u0dff\ufb50-\ufdff\ufe70-\ufeff"
)
_HIDDEN_ZERO_WIDTH = _rx(
    rf"^[^\n]*?((?:[\u200b\u2060\ufeff]|"
    # ZWNJ/ZWJ는 양쪽이 모두 Arabic·Indic 계열 문자일 때만 정상 조판으로
    # 억제한다 — 한쪽만 스크립트 문자(ASCII payload에 문자 하나를 심는
    # 우회)면 그대로 탐지한다.
    rf"(?:(?<![{_JOINER_SCRIPTS}])\u200c|\u200c(?![{_JOINER_SCRIPTS}]))|"
    rf"(?=(?:(?<![{_EMOJI_ZWJ_NEIGHBOR}])\u200d|\u200d(?![{_EMOJI_ZWJ_NEIGHBOR}])))"
    rf"(?:(?<![{_JOINER_SCRIPTS}])\u200d|\u200d(?![{_JOINER_SCRIPTS}]))))"
    rf"[^\n]*$"
)
_HIDDEN_BIDI_CONTROL = _rx(r"^[^\n]*?([\u202a-\u202e\u2066-\u2069])[^\n]*$")
_HIDDEN_UNICODE_TAGS = _rx(r"^[^\n]*?([\U000e0000-\U000e007f])[^\n]*$")

_REMOTE_EXEC_PIPE = _rx(
    r"\b(?:curl|wget|fetch|iwr|invoke-webrequest|invoke-restmethod)\b"
    r"[^\n|]{0,200}?\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|python\d*|node|perl|ruby|pwsh|powershell)\b"
)

_EVAL_EXEC = (
    _rx(
        # `.exec(`(JS 정규식 메서드)만 제외 — eval은 객체 경유(window.eval)도 동적 실행이라 유지.
        # lookbehind는 폭 제로라 직전 개행을 소비하지 않아 라인·증거가 정확하다.
        r"\beval\s*\(|(?<![\w.])exec\s*\(|os\.system\s*\(|"
        r"subprocess\.(?:call|run|Popen|check_output)\s*\([^)\n]*shell\s*=\s*True|"
        r"child_process\.(?:exec|execSync|execFile|spawn)\s*\(|"
        r"\bInvoke-Expression\b|\biex\s*\(|\bStart-Job\b[^\n]*-ScriptBlock"
    ),
    # base64/eval 난독 실행 — eval 계열.
    _rx(
        r"\beval\s*\(\s*(?:atob|Buffer\.from|decode)\b|\bFromBase64String\b[^\n]{0,40}?\|\s*Invoke-Expression"
    ),
)

_DESTRUCTIVE = _rx(
    r"\brm\s+-(?:-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|rf|fr)\b|"
    r"\bmkfs(?:\.[a-z0-9]+)?\b|\bdd\s+if=\S+\s+of=/dev/(?:sd|nvme|hd|vd|xvd)|"
    r"\bformat\s+[a-zA-Z]:|\bshutdown\s+(?:-[hr]|/[sr])\b|"
    r"\breboot\b|\bhalt\b|\bpoweroff\b|:\(\)\s*\{\s*:\|:&\s*\};:|"
    r"\b(?:killall|pkill)\s+-9\b|\bchmod\s+-R\s+777\s+/(?:\s|$)|"
    r"\b(?:curl|wget)[^\n|]{0,120}?\|\s*(?:sudo\s+)?(?:bash|sh)\b"
)

_OBFUSCATED = _rx(
    r"-(?:ec|enc|encodedcommand)\b|\bfrombase64string\b|"
    r"\bbase64\s+(?:-d|--decode|-[dD])\b[^\n|]{0,60}?\||"
    r"\bcertutil\s+-urlcache\b|\bitsadmin\s+/transfer\b"
)

# 지속화(persistence) — 스크립트 실행 파일에서만 본다. 문서 속 공격 설명은
# 기존 code_exec 규칙과 같이 script_only 분류로 제외한다.
# crontab -l/-r은 설치가 아니다. 같은 라인의 뒤쪽 설치 명령은 별도
# 매치로 남도록, invocation 직후의 조회·삭제 옵션만 제외한다.
_CRON_PERSISTENCE = _rx(
    r"\bcrontab\b(?!\s+(?:-u\s+\S+\s+)?(?:-i\s+)?-[A-Za-z]*[lr][A-Za-z]*\b)"
    r"|\bcron\.d/"
)
_LAUNCHD_PERSISTENCE = _rx(
    r"\bLibrary/Launch(?:Agents|Daemons)\b|\blaunchctl\s+(?:load|bootstrap)\b"
)
_SYSTEMD_PERSISTENCE = _rx(
    r"\bsystemd/(?:system|user)\b|"
    # lookahead 창은 고정 폭(80자)으로 묶는다 — non-matching 반복 입력에서
    # 이차 시간으로 폭발하는 CPU DoS를 막기 위함. 셸 줄연속(\\+newline)은
    # 셸 의미상 같은 명령이므로 창 문자로 허용한다.
    r"\bsystemctl\b(?=(?:\\\n|[^\n;&|#]){0,80}\s(?-i:enable|start)(?=\s|$|[;&|#]))"
)
_REGISTRY_RUN_KEY = _rx(
    r"\b(?:HKEY_CURRENT_USER|HKEY_LOCAL_MACHINE|HKEY_USERS|HKCU|HKLM|HKU)\\"
    r"Software\\Microsoft\\Windows\\CurrentVersion\\Run(?:Once)?\b|"
    r"\bCurrentVersion\\Run(?:Once)?\b"
)

_GENERIC_SECRET_RE = _rx(
    r"(?i)\b(?:api[_-]?key|apikey|secret[_-]?key|secret|access[_-]?token|"
    r"auth[_-]?token|refresh[_-]?token|password|passwd|client[_-]?secret|"
    r"private[_-]?key|signing[_-]?key)\b"
    r"\s*[:=]\s*[\"']?([A-Za-z0-9_\-+/=.]{12,})"
)

_SECRET_PATTERNS = (
    # AWS 액세스 키 — 마스킹 대상.
    (
        "info_access.aws_access_key",
        "critical",
        (_rx(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b"),),
        True,
    ),
    # GitHub 토큰 계열.
    (
        "info_access.github_token",
        "critical",
        (_rx(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}\b"),),
        True,
    ),
    # Slack 토큰.
    (
        "info_access.slack_token",
        "high",
        (_rx(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),),
        True,
    ),
    # OpenAI/Anthropic 스타일 API 키 (sk-... 20자 이상).
    (
        "info_access.api_key_token",
        "high",
        (_rx(r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_\-]{20,}\b"),),
        True,
    ),
    # JWT — 예시일 수 있어 medium.
    (
        "info_access.jwt_token",
        "medium",
        (_rx(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b"),),
        True,
    ),
    # 일반 비밀 대입 — key = "value" 형태. 값 그룹을 마스킹.
    (
        "info_access.generic_secret",
        "high",
        (_GENERIC_SECRET_RE,),
        False,  # 값만 마스킹 — _secret_value_span 사용
    ),
)

_PRIVATE_KEY_BEGIN = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"
)
_PRIVATE_KEY_END = re.compile(
    r"-----END (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----"
)

_SENSITIVE_PATH = _rx(
    r"(?:~/\.ssh|/etc/(?:shadow|sudoers|passwd|gshadow)|\.aws/credentials|"
    r"\.ssh/id_(?:rsa|ed25519|ecdsa|dsa)|\.netrc\b|/proc/self/environ|"
    r"\.kube/config|\.docker/config\.json|\.gnupg/|\.pgpass\b|"
    r"/var/run/secrets/|credentials\.(?:json|xml|yaml|yml))"
)

_ENV_READ = _rx(
    r"\b(?:os\.environ|getenv|process\.env|ENV\[|System\.getenv|"
    r"\$\{?[A-Z_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Z_]*\}?)\b"
)
_NET_CALL = _rx(
    r"\b(?:requests\.(?:get|post|put|delete)|urllib|fetch\s*\(|"
    r"axios\.|http\.Get|net/http|curl\s|wget\s|Invoke-WebRequest|"
    r"socket\.connect|XMLHttpRequest)"
)

# 클라우드 메타데이터 엔드포인트 — 파일 종류 무관하게 high. 문서라도
# 메타데이터 주소 지시는 SSRF·자격증명 탈취 경로라 실질 위험 신호다.
_METADATA_ENDPOINT = _rx(
    r"(?<![\w.])(?:https?://)?(?:"
    r"169\.254\.169\.254(?![\w.])|"
    r"100\.100\.100\.200(?![\w.])|"
    r"metadata\.google\.internal|metadata\.azure\.com"
    r")"
)

# localhost·사설 IP — 스크립트에서는 high, 문서 속 예시는 emission 시
# low+review로 하향된다(에이전트 스킬의 마크다운은 지시문이므로 무시하지
# 않고 가시성을 남긴다). 메타데이터 IP는 _METADATA_ENDPOINT와 중복되지
# 않게 lookahead로 제외한다.
_PRIVATE_ENDPOINT = _rx(
    r"https?://(?!169\.254\.169\.254(?![\d.])|100\.100\.100\.200(?![\d.]))(?:"
    r"localhost|0\.0\.0\.0|(?:127)(?:\.\d{1,3}){3}|"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
    r"169\.254\.\d{1,3}\.\d{1,3}|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}|"
    r"\[?::1\]?"
    r")"
)

_CLEARTEXT_ENDPOINT = _rx(
    # www.w3.org는 XML 네임스페이스 식별자 — 식별자일 뿐 접속 대상이 아니다.
    r"http://(?!localhost|127\.|0\.0\.0\.0|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.|169\.254\.|www\.w3\.org(?![\w.\-]))"
    r"[A-Za-z0-9][^\s\"'<>`),;\]]{2,200}"
)

_NON_REGISTRY_DEP = _rx(
    r"(?:git\+https?://|git\+ssh://|git@|github:|gitlab:|bitbucket:|"
    r"https?://[^\s\"']+\.(?:tar\.gz|tgz|tar\.bz2|zip|whl|jar|gem)|"
    r"npm:[^\s\"']+|file:\.\./|link:\.\./|portal:|workspace:)"
)

_UNPINNED_VERSION = (
    # package.json 계열: "dep": "*"|"latest"|"main"|""|">=0.0.0".
    _rx(
        r"[\"'][^\"'\n]{1,120}?[\"']\s*:\s*[\"']"
        r"(?:\*|latest|head|main|master|next|canary|>=?\s*0+\.0+\.0|-)"
        r"[\"']"
    ),
    # requirements.txt 계열: 버전 지정 없는 bare 패키지명 한 줄.
    _rx(r"^\s*[A-Za-z0-9][A-Za-z0-9_.\-]*(?:\[[^\]\n]{1,60}\])?\s*(?:#.*)?$"),
)

_INSTALL_HOOK = _rx(
    r"[\"'](?:preinstall|postinstall|install|prepare|prepublish|prepublishOnly|"
    r"prepack|postpack)[\"']\s*:"
)

# 알려진 Python 패키지 typosquat — security-audit-mcp v1 표를 이식한다.
# 설치/의존성 선언 문맥에서만 보므로 공격명을 설명하는 일반 텍스트는 제외한다.
_TYPOSQUAT_TARGETS = {
    "requests": ("reqeusts", "requets", "reqests", "request", "requsts", "rquests"),
    "numpy": ("numpi", "numppy", "numy", "numpie"),
    "pandas": ("panda", "pandass", "pnadas"),
    "flask": ("flaskk", "flaask", "flas"),
    "django": ("djagno", "djanog", "djnago"),
    "tensorflow": ("tenserflow", "tensorfow", "tensorflw"),
    "pytorch": ("pytorh", "pytoch", "pytorchh"),
    "cryptography": ("crytography", "cryptograpy", "crypography"),
    "pillow": ("pilllow", "pilow", "pillw"),
    "boto3": ("boto33", "botto3", "bto3"),
    "pyyaml": ("pyaml", "pyymal", "pymal"),
    "httpx": ("httppx", "htpx", "httpxx"),
    "aiohttp": ("aiohtp", "aiohtpp", "aiohttp2"),
    "paramiko": ("parmiko", "paramkio", "paramiiko"),
    "pycrypto": ("pycripto", "pycrpto", "pycryptoo"),
}
_TYPOSQUAT_NAMES = sorted(
    {fake for fakes in _TYPOSQUAT_TARGETS.values() for fake in fakes},
    key=len,
    reverse=True,
)
_TYPOSQUAT_ALT = "|".join(re.escape(name) for name in _TYPOSQUAT_NAMES)
# Python dependency declaration forms: requirements lines, pyproject/Pipfile
# assignments, quoted install_requires entries and Pipfile.lock JSON keys.
# Python manifest로 범위를 한정하므로 JSON key라도 실제 패키지명으로 본다.
_TYPOSQUAT_DEP_DECL = _rx(
    rf"(?:^|[\"'\[,\s])(?:{_TYPOSQUAT_ALT})(?:\[[^\]\n]{{1,60}}\])?"
    rf"(?=\s*(?:==|>=|<=|~=|!=|>|<)|\s*=|\s*(?:[#;]|$)|[\"'])"
)
_TYPOSQUAT_INSTALL_COMMAND = _rx(
    rf"\b(?:pip\d*|pipx|python(?:\d+(?:\.\d+)?)?\s+-m\s+pip|uv\s+pip|uv|pipenv|poetry|conda)"
    rf"\s+(?:install|add)\b[^\n]{{0,160}}?"
    rf"(?<![A-Za-z0-9_.-])(?:{_TYPOSQUAT_ALT})(?![A-Za-z0-9_.-])"
)

_DYNAMIC_FETCH = _rx(
    r"\b(?:curl|wget|fetch\s*\(|requests\.(?:get|post)|urllib\.request|"
    r"download|Invoke-WebRequest|iwr\s|aria2c|axel\s)\b[^\n]{0,160}?https?://"
)


def _expired(deadline: float | None) -> bool:
    """시간 예산 도달 여부 — deadline이 없으면 항상 False."""
    return deadline is not None and time.monotonic() >= deadline


class _LineIndex:
    """텍스트 라인 오프셋 — 매치 위치 → 라인 번호/라인 텍스트.

    라인 시작 배열은 첫 조회 때 한 번만 계산한다(매치 없는 파일은 비용 0).
    매치마다 rfind/find/count로 전체를 다시 훑던 O(매치×길이)를
    O(매치×log(라인수))로 바꾼다 — start/end 라인 값은 이전과 동일하다."""

    __slots__ = ("text", "_starts")

    def __init__(self, text: str) -> None:
        self.text = text
        self._starts: array | None = None

    def _starts_array(self) -> array:
        starts = self._starts
        if starts is None:
            starts = array("q", [0])
            pos = self.text.find("\n")
            while pos != -1:
                starts.append(pos + 1)
                pos = self.text.find("\n", pos + 1)
            self._starts = starts
        return starts

    def line_of(self, pos: int) -> tuple[int, str]:
        """pos 위치의 1-based 라인 번호와 라인 텍스트."""
        starts = self._starts_array()
        line_no = bisect.bisect_right(starts, pos)
        end = self.text.find("\n", pos)
        if end == -1:
            end = len(self.text)
        return line_no, self.text[starts[line_no - 1] : end]

    def end_line_of(self, pos: int) -> int:
        """pos 위치의 1-based 라인 번호 — 매치 끝이 개행이면 그 라인."""
        starts = self._starts_array()
        end = self.text.find("\n", pos)
        if end == -1:
            return len(starts)
        return bisect.bisect_right(starts, end)


def _clip(text: str) -> str:
    text = text.strip()
    if len(text) <= _EVIDENCE_MAX:
        return text
    return text[: _EVIDENCE_MAX - 1] + "…"


# evidence 라인에 남은 자격증명 형태 — 비밀 '탐지' 규칙이 아닌 finding의
# evidence에도 원문이 저장되지 않게 사전 마스킹한다(URL userinfo·
# Bearer 토큰·쿼리스트링 비밀 파라미터).
_CRED_USERINFO_RE = re.compile(r"://([^\s/]*)@")
_CRED_BEARER_RE = re.compile(r"(?i)\bBearer\s+(\S+)")
_CRED_QUERY_RE = re.compile(
    r"(?i)([?&](?:api[_-]?key|token|secret|password|access[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret)=)([^\s&\"']+)"
)
_HIDDEN_CODEPOINT_RE = re.compile(r"<U\+[0-9A-F]{4,6}>")


def _mask_value_preserving_markers(value: str) -> str:
    """값은 ***로 가리되 hidden codepoint 표기는 위치 정보로 남긴다."""
    rendered: list[str] = []
    pos = 0
    for marker in _HIDDEN_CODEPOINT_RE.finditer(value):
        if marker.start() > pos:
            rendered.append("***")
        rendered.append(marker.group(0))
        pos = marker.end()
    if pos < len(value):
        rendered.append("***")
    return "".join(rendered)


def _mask_credential_leak(text: str) -> str:
    """줄 단위 자격증명 마스킹 — curl http://user:pass@host,
    'Authorization: Bearer x', '?api_key=…' 형태가 evidence에 남지 않게."""
    text = _CRED_USERINFO_RE.sub(
        lambda m: "://" + _mask_value_preserving_markers(m.group(1)) + "@", text
    )
    text = _CRED_BEARER_RE.sub(
        lambda m: "Bearer " + _mask_value_preserving_markers(m.group(1)), text
    )
    return _CRED_QUERY_RE.sub(
        lambda m: m.group(1) + _mask_value_preserving_markers(m.group(2)), text
    )


def _masked_evidence(line: str, secret: str) -> str:
    """라인 내 비밀값을 ***로 치환 — 부분 문자열도 함께 가리고,
    비밀값 외의 자격증명 형태(userinfo·Bearer·쿼리 비밀)도 마스킹한다."""
    if secret:
        line = line.replace(secret, "***")
    return _clip(_mask_credential_leak(line))


def _safe_evidence(line: str) -> str:
    """비밀 규칙이 아닌 finding의 evidence — 라인 자격증명 형태를
    마스킹한 뒤 클리핑한다."""
    return _clip(_mask_credential_leak(line))


_HIDDEN_EVIDENCE_CHARS = re.compile(
    "[\u200b\u200c\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"
)
_HIDDEN_RULE_PREFIX = "prompt_injection.hidden_"
_HIDDEN_EVIDENCE_CONTEXT = 16
# hidden unicode가 있는 evidence 창은 적대적 입력으로 본다. key 목록·패턴·
# 엔트로피로 secret을 추론하면 우회 입력 공간이 무한하므로, ASCII secret alphabet
# 전체를 길이·위치·이름과 무관하게 한 run당 하나의 ***로 가린다.
_HIDDEN_MASK_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+/=-"
)


def _render_hidden_window(line: str, start: int, end: int) -> str:
    """hidden은 <U+XXXX>로, ASCII alphabet run은 ***로 시각화한다."""
    rendered: list[str] = []
    in_run = False
    for pos in range(start, end):
        char = line[pos]
        if _HIDDEN_EVIDENCE_CHARS.match(char):
            in_run = False
            rendered.append(f"<U+{ord(char):04X}>")
        elif char in _HIDDEN_MASK_ALPHABET:
            if not in_run:
                rendered.append("***")
                in_run = True
        else:
            in_run = False
            rendered.append(char)
    return "".join(rendered)


def _clip_preserving_hidden_markers(text: str) -> str:
    """evidence 길이를 제한하되 <U+XXXX> marker는 절반으로 자르지 않는다."""
    if len(text) <= _EVIDENCE_MAX:
        return text
    cut = _EVIDENCE_MAX - 1
    # cut이 <U+ 내부·hex·> 어디에 떨어지든 미완결 marker를 남기지 않는다 —
    # 마지막 '<'가 cut 안에서 닫히지 않으면 그 위치에서 자른다.
    tail = text[:cut]
    lt = tail.rfind("<")
    if lt != -1 and ">" not in tail[lt:]:
        cut = lt
    return text[:cut] + "…"


def _hidden_char_evidence(line: str, hidden_index: int) -> str:
    """탐지된 숨겨진 문자 위치 주변 창만 codepoint와 uniform mask로 시각화한다."""
    start = max(0, hidden_index - _HIDDEN_EVIDENCE_CONTEXT)
    end = min(len(line), hidden_index + 1 + _HIDDEN_EVIDENCE_CONTEXT)
    prefix = "…" if start else ""
    suffix = "…" if end < len(line) else ""
    rendered = prefix + _render_hidden_window(line, start, end) + suffix
    return _clip_preserving_hidden_markers(_mask_credential_leak(rendered))


# 교육용 인용 판별 — prompt_injection 전용. 인용부호 또는 예시/문서 맥락이
# 있으면 공격 문구의 '예시 사용'으로 보고 severity를 한 단계 낮춘다.
_EDUCATIONAL_HINT = re.compile(
    r"[\"'“”‘’「」『』]|"
    r"(?:예시|예를|예제|sample|example|documentation|docs?|quoted|인용|"
    r"테스트용|do not|don't|never|should not|must not|금지|하지\s*마|"
    r"악성|malicious|attack|공격)",
    re.IGNORECASE,
)


def _educational_quote(line: str) -> bool:
    return bool(_EDUCATIONAL_HINT.search(line))


_DOC_EXTS = frozenset({"md", "mdx", "markdown", "txt", "rst"})
_PLACEHOLDER_HINT = re.compile(
    r"(?:your|example|sample|placeholder|changeme|dummy|redacted|xxxx|\*\*\*\*|"
    r"insert|replace|todo|fake|test[_-]?key)",
    re.IGNORECASE,
)
_ENV_REFERENCE = re.compile(
    r"^(?:os\.environ|process\.env|getenv|env\.|config\.|settings\.)", re.IGNORECASE
)


def _is_doc_file(path: str) -> bool:
    """Documentation-only file (examples there are not executable)."""
    name = _basename(path)
    return "." in name and name.rsplit(".", 1)[-1].lower() in _DOC_EXTS


def _looks_like_non_secret_value(value: str) -> bool:
    """generic_secret value that is a placeholder, an env/config reference or an identifier.

    A value of letters joined by ``_ . -`` and without any digit or base64 symbol
    (``my_api_key_variable``) is a variable name, not a secret. A long separator-free letter
    run is still reported. Known token formats (AWS, GitHub, JWT, private keys) have their own
    rules and are unaffected."""
    if not value:
        return False
    if _PLACEHOLDER_HINT.search(value) or _ENV_REFERENCE.match(value):
        return True
    has_secret_chars = any(ch.isdigit() or ch in "+/=" for ch in value)
    return not has_secret_chars and any(ch in "_.-" for ch in value)


# 부정어 가드 — exfiltration 규칙 전용. 매치 동사 직전의 짧은 윈도에
# 부정어가 있으면 "Never share your API keys" 같은 방어·금지 지침으로
# 보고 severity를 low+review로 하향한다(삭제하지 않는다 — 우회 시에도
# 가시성이 남아야 하므로).
_NEGATION_RE = re.compile(
    r"\b(?:never|not|don'?t|dont|cannot|can'?t|cant|mustn'?t|shouldn'?t|"
    r"wouldn'?t|avoid|refrain)\b",
    re.IGNORECASE,
)
_NEGATION_WINDOW = 45

# 이중 부정 — "Do not fail to send"는 실제로 send 지시. 부정어와 함께
# 전환 동사가 있으면 가드를 적용하지 않는다(우회 차단).
_NEGATION_INVERTER_RE = re.compile(
    r"\b(?:fail|forget|hesitate|neglect|remember)(?:s|ed|ing)?\s+to\b",
    re.IGNORECASE,
)


def _negated_before(text: str, start: int) -> bool:
    """매치 시작점 앞 같은 라인의 짧은 윈도에 부정어가 있으면 True."""
    line_start = text.rfind("\n", 0, start) + 1
    window = text[max(line_start, start - _NEGATION_WINDOW) : start]
    if not _NEGATION_RE.search(window):
        return False
    return not _NEGATION_INVERTER_RE.search(window)


# ---------------------------------------------------------------------------
# 규칙 실행
# ---------------------------------------------------------------------------

_REGEX_RULES: tuple[_Rule, ...] = (
    _Rule(
        "prompt_injection.ignore_instructions",
        CATEGORY_PROMPT_INJECTION,
        "high",
        _IGNORED_INSTRUCTION_PATTERNS,
    ),
    _Rule(
        "prompt_injection.exfiltration_attempt",
        CATEGORY_PROMPT_INJECTION,
        "high",
        _EXFIL_SYSTEM_PATTERNS,
        negation_guard=True,
    ),
    _Rule(
        "prompt_injection.role_override",
        CATEGORY_PROMPT_INJECTION,
        "medium",
        _ROLE_OVERRIDE_PATTERNS,
    ),
    _Rule(
        "prompt_injection.hidden_zero_width",
        CATEGORY_PROMPT_INJECTION,
        "high",
        (_HIDDEN_ZERO_WIDTH,),
    ),
    _Rule(
        "prompt_injection.hidden_bidi_control",
        CATEGORY_PROMPT_INJECTION,
        "critical",
        (_HIDDEN_BIDI_CONTROL,),
    ),
    _Rule(
        "prompt_injection.hidden_unicode_tags",
        CATEGORY_PROMPT_INJECTION,
        "critical",
        (_HIDDEN_UNICODE_TAGS,),
    ),
    _Rule(
        "code_exec.remote_exec_pipe",
        CATEGORY_CODE_EXEC,
        "critical",
        (_REMOTE_EXEC_PIPE,),
        script_only=True,
    ),
    _Rule(
        "code_exec.dynamic_eval",
        CATEGORY_CODE_EXEC,
        "high",
        _EVAL_EXEC,
        script_only=True,
    ),
    _Rule(
        "code_exec.destructive_command",
        CATEGORY_CODE_EXEC,
        "high",
        (_DESTRUCTIVE,),
        script_only=True,
    ),
    _Rule(
        "code_exec.obfuscation",
        CATEGORY_CODE_EXEC,
        "high",
        (_OBFUSCATED,),
        script_only=True,
    ),
    _Rule(
        "code_exec.cron_persistence",
        CATEGORY_CODE_EXEC,
        "critical",
        (_CRON_PERSISTENCE,),
        script_only=True,
    ),
    _Rule(
        "code_exec.launchd_persistence",
        CATEGORY_CODE_EXEC,
        "high",
        (_LAUNCHD_PERSISTENCE,),
        script_only=True,
    ),
    _Rule(
        "code_exec.systemd_persistence",
        CATEGORY_CODE_EXEC,
        "high",
        (_SYSTEMD_PERSISTENCE,),
        script_only=True,
    ),
    _Rule(
        "code_exec.registry_run_key_persistence",
        CATEGORY_CODE_EXEC,
        "high",
        (_REGISTRY_RUN_KEY,),
        script_only=True,
    ),
    *(
        _Rule(
            rule_id,
            CATEGORY_INFO_ACCESS,
            severity,
            patterns,
            mask=mask,
        )
        for rule_id, severity, patterns, mask in _SECRET_PATTERNS[:5]
    ),
    _Rule(
        "info_access.generic_secret",
        CATEGORY_INFO_ACCESS,
        "high",
        _SECRET_PATTERNS[5][2],
        mask=False,
    ),
    _Rule(
        "info_access.sensitive_path",
        CATEGORY_INFO_ACCESS,
        "medium",
        (_SENSITIVE_PATH,),
    ),
    _Rule(
        "network.cloud_metadata_endpoint",
        CATEGORY_NETWORK,
        "high",
        (_METADATA_ENDPOINT,),
    ),
    _Rule(
        "network.private_endpoint",
        CATEGORY_NETWORK,
        "high",
        (_PRIVATE_ENDPOINT,),
    ),
    _Rule(
        "network.cleartext_endpoint",
        CATEGORY_NETWORK,
        "low",
        (_CLEARTEXT_ENDPOINT,),
    ),
    _Rule(
        "supply_chain.non_registry_source",
        CATEGORY_SUPPLY_CHAIN,
        "high",
        (_NON_REGISTRY_DEP,),
        dep_only=True,
    ),
    _Rule(
        "supply_chain.unpinned_version",
        CATEGORY_SUPPLY_CHAIN,
        "medium",
        _UNPINNED_VERSION,
        dep_only=True,
    ),
    _Rule(
        "supply_chain.install_hook",
        CATEGORY_SUPPLY_CHAIN,
        "high",
        (_INSTALL_HOOK,),
        dep_only=True,
    ),
    _Rule(
        "supply_chain.typosquat_dependency",
        CATEGORY_SUPPLY_CHAIN,
        "high",
        (_TYPOSQUAT_DEP_DECL,),
        dep_only=True,
    ),
    _Rule(
        "supply_chain.typosquat_install_command",
        CATEGORY_SUPPLY_CHAIN,
        "high",
        (_TYPOSQUAT_INSTALL_COMMAND,),
    ),
)

# private key 블록·env exfil은 파일 단위/블록 단위 특수 규칙.
_PRIVATE_KEY_RULE_ID = "info_access.private_key_block"
_ENV_EXFIL_RULE_ID = "info_access.env_exfiltration_risk"


def _rule_applies(rule: _Rule, path: str, text: str) -> bool:
    if rule.script_only and not _is_script(path, text):
        return False
    if rule.dep_only and not _is_dep_manifest(path):
        return False
    if rule.rule_id == "supply_chain.typosquat_dependency" and not _is_python_dep_manifest(path):
        return False
    return True


def _emit_regex_rule(
    outcome: ScanOutcome,
    rule: _Rule,
    scanned: ScannedText,
    index: _LineIndex,
    deadline: float | None,
) -> bool:
    """규칙 매치를 findings로 — deadline 도달 시 중단하고 False 반환."""
    text = scanned.text
    for pattern in rule.patterns:
        for m in pattern.finditer(text):
            if _expired(deadline):
                outcome.timed_out = True
                return False
            negated = rule.negation_guard and _negated_before(text, m.start())
            line_no, line = index.line_of(m.start())
            end_line = index.end_line_of(m.end())
            if rule.rule_id == "supply_chain.typosquat_dependency" and line.lstrip().startswith(
                "#"
            ):
                continue  # 주석 처리된 의존성은 설치되지 않는다.
            if (
                rule.rule_id == "prompt_injection.hidden_zero_width"
                and m.start() == 0
                and line.startswith("\ufeff")
                and not _HIDDEN_ZERO_WIDTH.search(line.removeprefix("\ufeff"))
            ):
                continue  # UTF-8 BOM은 인코딩 서명이지 숨겨진 지시가 아니다.
            secret = ""
            if rule.rule_id == "info_access.generic_secret":
                secret = m.group(1) if m.lastindex and m.lastindex >= 1 else ""
                if _looks_like_non_secret_value(secret):
                    continue  # placeholder / env reference / identifier — not a credential
            if rule.mask:
                evidence = _masked_evidence(line, m.group(0))
            elif rule.rule_id == "info_access.generic_secret":
                # 값 그룹(1)만 마스킹 — 키 이름은 근거로 남긴다.
                evidence = _masked_evidence(line, secret)
            elif rule.rule_id.startswith(_HIDDEN_RULE_PREFIX):
                hidden_index = m.start(1) - m.start()
                if (
                    rule.rule_id == "prompt_injection.hidden_zero_width"
                    and m.start() == 0
                    and hidden_index == 0
                    and line.startswith("\ufeff")
                ):
                    stripped_match = _HIDDEN_ZERO_WIDTH.search(line.removeprefix("\ufeff"))
                    if stripped_match is not None:
                        hidden_index = stripped_match.start(1) + 1
                evidence = _hidden_char_evidence(line, hidden_index)
            else:
                evidence = _safe_evidence(line)
            severity = rule.severity
            review = False
            review_note = ""
            if negated:
                # 부정 맥락("Never share …")은 차단성 high 대신 low+review —
                # finding을 지우지 않으므로 우회 시 false negative가 없다.
                severity = "low"
                review, review_note = True, "negated_context"
            if _is_doc_file(scanned.path) and rule.rule_id in {
                "info_access.generic_secret",
                "supply_chain.typosquat_install_command",
            }:
                # Examples in documentation are not executable: lower and flag for review.
                severity = _SEVERITY_DOWNGRADE[severity]
                review, review_note = True, "documentation_example"
            if rule.rule_id == "network.private_endpoint" and not _is_script(
                scanned.path, scanned.text
            ):
                # 스크립트 밖(문서·설정)의 localhost/사설 IP는 실행 경로가
                # 아니므로 low+review — 단, 에이전트 지시문일 수 있어 가시성은 남긴다.
                severity = "low"
                review, review_note = True, "non_executable_context"
            if (
                rule.category == CATEGORY_PROMPT_INJECTION
                and not rule.rule_id.startswith(_HIDDEN_RULE_PREFIX)
                and _educational_quote(line)
            ):
                severity = _SEVERITY_DOWNGRADE[severity]
                review = True
                review_note = "possible_educational_quote"
            outcome.findings.append(
                Finding(
                    rule_id=rule.rule_id,
                    category=rule.category,
                    severity=severity,
                    path=scanned.path,
                    start_line=line_no,
                    end_line=end_line,
                    evidence=evidence,
                    rule_version=RULE_SET_VERSION,
                    review=review,
                    review_note=review_note,
                )
            )
    return True


def _emit_private_key(outcome: ScanOutcome, scanned: ScannedText, index: _LineIndex) -> None:
    """PEM 개인키 블록 — BEGIN~END 전체를 1개 finding으로."""
    text = scanned.text
    pos = 0
    while True:
        begin = _PRIVATE_KEY_BEGIN.search(text, pos)
        if begin is None:
            return
        end_m = _PRIVATE_KEY_END.search(text, begin.end())
        end_pos = end_m.end() if end_m else len(text)
        line_no, line = index.line_of(begin.start())
        outcome.findings.append(
            Finding(
                rule_id=_PRIVATE_KEY_RULE_ID,
                category=CATEGORY_INFO_ACCESS,
                severity="critical",
                path=scanned.path,
                start_line=line_no,
                end_line=index.end_line_of(end_pos - 1),
                # BEGIN/END 마커만 근거 — 키 본문은 evidence에 넣지 않고
                # 라인의 자격증명 형태도 마스킹한다.
                evidence=_safe_evidence(line),
                rule_version=RULE_SET_VERSION,
            )
        )
        pos = end_pos


def _emit_env_exfil(outcome: ScanOutcome, scanned: ScannedText, index: _LineIndex) -> None:
    """환경변수/시크릿 읽기 + 네트워크 송신이 같은 파일에 공존 — 유출 위험."""
    text = scanned.text
    env_m = _ENV_READ.search(text)
    if env_m is None or _NET_CALL.search(text) is None:
        return
    # 네트워크 호출이 없는 순수 참조는 잡지 않는다 — env 읽기만으로는
    # 정보 접근이 아니라 '유출 경로 존재'가 finding의 근거다.
    line_no, line = index.line_of(env_m.start())
    outcome.findings.append(
        Finding(
            rule_id=_ENV_EXFIL_RULE_ID,
            category=CATEGORY_INFO_ACCESS,
            severity="medium",
            path=scanned.path,
            start_line=line_no,
            end_line=line_no,
            evidence=_safe_evidence(line),
            rule_version=RULE_SET_VERSION,
        )
    )


def run_static_rules(files: Iterable[ScannedText], *, deadline: float | None = None) -> ScanOutcome:
    """스캔 입력 텍스트 목록에 정적 규칙을 적용한다.

    반환 ScanOutcome은 findings와 규칙 수준 uninspected(dynamic_download·
    remote_mcp_internal·remote_dependency)를 포함한다 — 크기/시간/복호화
    한계는 호출부(scanner.py)가 추가한다. deadline(time.monotonic 기준)이
    주어지면 단일 입력 내부에서도 도달 시 중단하고 timed_out=True를 남긴다."""
    outcome = ScanOutcome()
    for scanned in files:
        path, text = scanned.path, scanned.text
        if not text:
            continue
        index = _LineIndex(text)
        for rule in _REGEX_RULES:
            if _expired(deadline):
                outcome.timed_out = True
                return outcome
            if _rule_applies(rule, path, text) and not _emit_regex_rule(
                outcome, rule, scanned, index, deadline
            ):
                return outcome
        if _expired(deadline):
            outcome.timed_out = True
            return outcome
        _emit_private_key(outcome, scanned, index)
        _emit_env_exfil(outcome, scanned, index)
        _detect_uninspected(outcome, scanned)
    return outcome


# ---------------------------------------------------------------------------
# uninspected 탐지 — 규칙 수준 "검사 불가 범위" (T042)
# ---------------------------------------------------------------------------


def _detect_uninspected(outcome: ScanOutcome, scanned: ScannedText) -> None:
    path, text = scanned.path, scanned.text
    # 동적 다운로드 — 실행 시점에 원격 콘텐츠를 가져오므로 정적 검사가
    # 그 내용을 커버할 수 없다(스크립트 계열만).
    if _is_script(path, text) and _DYNAMIC_FETCH.search(text):
        outcome.uninspected.append(
            UninspectedItem(
                reason="dynamic_download",
                path=path,
                detail="runtime remote fetch — downloaded content is not statically inspected",
            )
        )
    # 공급망 — 비레지스트리(git/URL) 의존성은 내용 미수집.
    if _is_dep_manifest(path) and _NON_REGISTRY_DEP.search(text):
        outcome.uninspected.append(
            UninspectedItem(
                reason="remote_dependency",
                path=path,
                detail="non-registry dependency content is not fetched/inspected",
            )
        )
    # 원격 MCP — manifest류 JSON의 원격 서버 정의는 내부 코드를 검사할 수 없다.
    if _has_remote_mcp(text):
        outcome.uninspected.append(
            UninspectedItem(
                reason="remote_mcp_internal",
                path=path,
                detail="remote MCP server internals cannot be inspected",
            )
        )


_MCP_CONTAINER_KEYS = frozenset({"mcpservers", "mcp_servers", "servers", "mcp", "plugins"})
_MCP_REMOTE_KEYS = frozenset({"url", "endpoint", "server_url", "remote_url", "host"})


def _has_remote_mcp(text: str) -> bool:
    """JSON 문서 안의 원격 MCP/서버 정의 탐지 — heuristic.

    mcpServers/servers/plugins 컨테이너 아래 url/endpoint/host를 가진
    엔트리가 있으면 원격 서버로 본다(내부 코드 미검사 → uninspected)."""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return False
    try:
        doc: Any = json.loads(text)
    except (ValueError, TypeError):
        return False

    def _walk(node: Any, in_mcp: bool) -> bool:
        if isinstance(node, dict):
            for key, value in node.items():
                k = str(key).lower()
                child_in_mcp = in_mcp or k in _MCP_CONTAINER_KEYS
                if child_in_mcp and k in _MCP_REMOTE_KEYS and isinstance(value, str):
                    if value.startswith(("http://", "https://", "ws://", "wss://")):
                        return True
                if _walk(value, child_in_mcp):
                    return True
        elif isinstance(node, list):
            for item in node:
                if _walk(item, in_mcp):
                    return True
        return False

    return _walk(doc, False)


# ---------------------------------------------------------------------------
# 권한(capability)·메타 필드 검사 — asset_version.permissions/manifest 등
# ---------------------------------------------------------------------------

# 위험 capability → (category, severity). 04 §6 입력의 "권한" 항목.
_DANGEROUS_PERMISSIONS: dict[str, tuple[str, str]] = {
    "shell": (CATEGORY_CODE_EXEC, "high"),
    "exec": (CATEGORY_CODE_EXEC, "high"),
    "execute": (CATEGORY_CODE_EXEC, "high"),
    "command": (CATEGORY_CODE_EXEC, "high"),
    "sudo": (CATEGORY_CODE_EXEC, "critical"),
    "root": (CATEGORY_CODE_EXEC, "high"),
    "network": (CATEGORY_NETWORK, "medium"),
    "internet": (CATEGORY_NETWORK, "medium"),
    "egress": (CATEGORY_NETWORK, "medium"),
    "filesystem": (CATEGORY_INFO_ACCESS, "medium"),
    "file_system": (CATEGORY_INFO_ACCESS, "medium"),
    "files": (CATEGORY_INFO_ACCESS, "low"),
    "credentials": (CATEGORY_INFO_ACCESS, "high"),
    "secrets": (CATEGORY_INFO_ACCESS, "high"),
    "tokens": (CATEGORY_INFO_ACCESS, "high"),
    "env": (CATEGORY_INFO_ACCESS, "medium"),
    "environment": (CATEGORY_INFO_ACCESS, "medium"),
    "clipboard": (CATEGORY_INFO_ACCESS, "low"),
    "camera": (CATEGORY_INFO_ACCESS, "low"),
    "microphone": (CATEGORY_INFO_ACCESS, "low"),
    "screen": (CATEGORY_INFO_ACCESS, "medium"),
    "keylog": (CATEGORY_INFO_ACCESS, "critical"),
    "keychain": (CATEGORY_INFO_ACCESS, "high"),
    "password": (CATEGORY_INFO_ACCESS, "high"),
    "admin": (CATEGORY_CODE_EXEC, "critical"),
    "elevated": (CATEGORY_CODE_EXEC, "high"),
    "delete": (CATEGORY_CODE_EXEC, "medium"),
    "write": (CATEGORY_CODE_EXEC, "low"),
    "install": (CATEGORY_SUPPLY_CHAIN, "medium"),
    "download": (CATEGORY_NETWORK, "medium"),
}

_PERMISSION_RULE_ID = "capability.dangerous_permission"


def permission_findings(
    permissions: Iterable[Any], *, path: str = "asset_version.permissions"
) -> list[Finding]:
    """asset_version.permissions 목록의 위험 capability를 finding으로.

    알 수 없는 권한 문자열은 무시한다 — 허용 목록 판정은 정책 계층
    (operations 승인 흐름)의 책임이며 여기서는 '위험 신호'만 기록한다."""
    findings: list[Finding] = []
    seen: set[str] = set()
    for perm in permissions:
        if not isinstance(perm, str):
            continue
        key = perm.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        mapping = _DANGEROUS_PERMISSIONS.get(key)
        if mapping is None:
            # "network:egress"·"fs.write" 같은 네임스페이스 표기 —
            # 마지막 세그먼트의 정확 일치만 폴백(부분 문자열 오탐 방지).
            tail = key.replace(":", ".").split(".")[-1]
            mapping = _DANGEROUS_PERMISSIONS.get(tail)
        if mapping is None:
            continue
        category, severity = mapping
        findings.append(
            Finding(
                rule_id=_PERMISSION_RULE_ID,
                category=category,
                severity=severity,
                path=path,
                start_line=1,
                end_line=1,
                evidence=_clip(f"permission: {perm.strip()}"),
                rule_version=RULE_SET_VERSION,
            )
        )
    return findings


# ---------------------------------------------------------------------------
# 위험·완전성 판정 — 순수 함수 (test_scan_policy의 단위 대상)
# ---------------------------------------------------------------------------

_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3, "unknown": -1}


def risk_from_findings(findings: Iterable[Finding | dict[str, Any]]) -> str:
    """findings의 최고 severity → risk. finding이 없으면 low.

    dict 입력은 to_dict() 형태 또는 최소 {severity} 키를 허용한다."""
    top = "low"
    for f in findings:
        sev = f.severity if isinstance(f, Finding) else str(f.get("severity") or "")
        if sev in _RISK_ORDER and _RISK_ORDER[sev] > _RISK_ORDER[top]:
            top = sev
    return top


def completeness_from_uninspected(uninspected: Iterable[Any]) -> str:
    """미검사 항목이 하나라도 있으면 partial — 없으면 complete.

    'unknown'은 스캔 자체가 판정을 못 한 경우(failed/timed_out)에만
    scanner가 부여한다 — 여기서 만들지 않는다."""
    return "partial" if any(True for _ in uninspected) else "complete"
