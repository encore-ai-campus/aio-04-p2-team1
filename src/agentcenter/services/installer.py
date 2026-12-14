"""수집기 원클릭 설치 스크립트 생성.

브라우저에서 내려받은 파일을 더블클릭(또는 실행)하면 수집기 바이너리를
GitHub Releases에서 받아 device-code enrollment를 시작하고 로그인 서비스로
등록한다. 스크립트에는 조직 install key를 넣지 않는다 — 수집기가 화면에
승인 URL과 user code를 출력하고 운영자 승인 후 등록이 완료된다.

URL은 셸/배치 메타문자를 포함하지 않는 형식만 허용해 주입을 막고,
허용 후에도 각 언어의 인용 규칙으로 한 번 더 감싼다.
"""

from __future__ import annotations

import ipaddress
import os
import re
from urllib.parse import urlsplit

# 릴리스 태그/에셋은 한 곳에서 관리 — 새 릴리스 시 env로 덮어쓸 수 있다.
_PINNED_RELEASE = "collector-v0.3.0"
_RELEASE = os.environ.get("AGENTCENTER_COLLECTOR_RELEASE", _PINNED_RELEASE)
_ASSET_BASE = (
    f"https://github.com/dokaeby/agentcenter/releases/download/{_RELEASE}"
)
_ASSETS = {
    ("macos", ""): f"{_ASSET_BASE}/agentcenter-collector-macos-universal",
    ("windows", ""): f"{_ASSET_BASE}/agentcenter-collector-windows-x86_64.exe",
    ("linux", "x64"): f"{_ASSET_BASE}/agentcenter-collector-linux-x86_64",
    ("linux", "arm"): f"{_ASSET_BASE}/agentcenter-collector-linux-aarch64",
}
# 릴리스 에셋의 SHA-256을 서버 코드에 고정한다 — GitHub 에셋이 교체되어도
# 설치 스크립트가 실행하지 않는다(sha256은 릴리스 API digest와 대조해 기록).
# shortcut: 새 릴리스마다 이 맵을 갱신해야 한다; 미등록 에셋은 설치를 거부한다.
_ASSET_SHA256 = {
    "agentcenter-collector-macos-universal":
        "2b91cd5eec2aa70ea1a4f759daab40b7a57eb3d89a8a28f3f730a0994dd95d7b",
    "agentcenter-collector-windows-x86_64.exe":
        "3fcae158e54e156df261321236edab30c38e2115c6c143463feb24c978904415",
    "agentcenter-collector-linux-x86_64":
        "e1a866780847d304ccd18282b98edde07a5058138cc2545fc70ee86eba5717a3",
    "agentcenter-collector-linux-aarch64":
        "5a0c347e6a15bc10d90298319882aaa0b8592c17ac80f7776bb0a22f729d67e7",
}

_OSES = {"macos", "windows", "linux"}
_ARCHES = {"x64", "arm"}
# Windows .cmd는 %·&·()·! 등을 파싱 시점에 확장하므로 두 셸 모두에서 안전한
# 문자만 허용한다. base URL에는 쿼리·프래그먼트가 필요 없다.
_URL_RE = re.compile(r"https?://[A-Za-z0-9._:/-]+")
_RELEASE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _is_loopback_host(host: str) -> bool:
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def validate_base_url(base_url: str) -> str:
    """설치 스크립트에 안전하게 넣을 수 있는 서버 URL만 허용.

    수집기 credential이 평문으로 흐르지 않도록 loopback 외에는 HTTPS만
    허용한다(http는 로컬 개발용)."""
    base = (base_url or "").rstrip("/")
    if not _URL_RE.fullmatch(base):
        raise ValueError("base_url is not an allowed http(s) URL")
    parsed = urlsplit(base)
    if parsed.scheme != "https" and not _is_loopback_host(parsed.hostname or ""):
        raise ValueError("base_url must use https (http is allowed only for loopback)")
    return base


def asset_url(os_name: str, arch: str = "") -> str | None:
    """플랫폼별 수집기 에셋 URL — 지원하지 않으면 None."""
    if not _RELEASE_RE.fullmatch(_RELEASE):
        return None
    if os_name == "linux":
        arch = arch if arch in _ARCHES else "x64"
    else:
        arch = ""
    return _ASSETS.get((os_name, arch))


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _posix_script(base: str, asset: str, sha256: str) -> str:
    return f"""#!/bin/sh
# AgentCenter 수집기 — 더블클릭하면 서버 등록과 로그인 서비스 등록까지 끝난다.
set -eu
BASE={_sh_quote(base)}
EXPECTED_SHA256={_sh_quote(sha256)}
BIN_DIR="$HOME/.agentcenter/bin"
BIN="$BIN_DIR/agentcenter-collector"
NEWBIN="$BIN.new"
mkdir -p "$BIN_DIR"
echo "==> 수집기 다운로드 ($(uname -s) $(uname -m))"
curl -fsSL --retry 3 -o "$NEWBIN.part" {_sh_quote(asset)}
if command -v sha256sum >/dev/null 2>&1; then
  HASH=$(sha256sum "$NEWBIN.part" | awk '{{print $1}}')
else
  HASH=$(shasum -a 256 "$NEWBIN.part" | awk '{{print $1}}')
fi
if [ "$HASH" != "$EXPECTED_SHA256" ]; then
  echo "수집기 체크섬이 일치하지 않습니다 — 설치를 중단합니다." >&2
  rm -f "$NEWBIN.part"
  exit 1
fi
mv "$NEWBIN.part" "$NEWBIN"
chmod +x "$NEWBIN"
xattr -d com.apple.quarantine "$NEWBIN" 2>/dev/null || true

set_config_paths() {{
  if [ "$(uname -s)" = "Darwin" ]; then
    CONFIG_DIR="$HOME/Library/Application Support/agentcenter"
  else
    CONFIG_DIR="${{XDG_CONFIG_HOME:-$HOME/.config}}/agentcenter"
  fi
  CONFIG_FILE="$CONFIG_DIR/collector.toml"
  CONFIG_TMP="$CONFIG_FILE.tmp"
  CONFIG_BACKUP="$CONFIG_FILE.installer-backup"
  CREDENTIAL_FILE="$CONFIG_DIR/credential.json"
  CREDENTIAL_BACKUP="$CREDENTIAL_FILE.installer-backup"
  HAD_CONFIG_FILE="$CONFIG_DIR/.installer-had-config"
  HAD_CREDENTIAL_FILE="$CONFIG_DIR/.installer-had-credential"
  CONFIG_RESTORED_FILE="$CONFIG_DIR/.installer-config-restored"
  CREDENTIAL_RESTORED_FILE="$CONFIG_DIR/.installer-credential-restored"
  INSTALL_STATE_FILE="$CONFIG_DIR/.installer-in-progress"
}}

write_base_url_config() {{
  set_config_paths
  mkdir -p "$CONFIG_DIR"
  if [ -f "$CONFIG_FILE" ]; then
    awk -v base="$BASE" -v q="'" -v dq='"' '
      BEGIN {{
        print "base_url = " q base q
        in_table=0
        keyre = "^[[:space:]]*(base_url|" dq "base_url" dq "|" q "base_url" q ")[[:space:]]*="
      }}
      /^[[:space:]]*\\[/ {{ in_table=1 }}
      !in_table && $0 ~ keyre {{ next }}
      {{ print }}
    ' "$CONFIG_FILE" > "$CONFIG_TMP"
  else
    printf "base_url = '%s'\\n" "$BASE" > "$CONFIG_TMP"
  fi
  mv "$CONFIG_TMP" "$CONFIG_FILE"
  chmod 600 "$CONFIG_FILE" 2>/dev/null || true
}}

backup_enrollment_state() {{
  set_config_paths
  mkdir -p "$CONFIG_DIR"
  rm -f "$CONFIG_BACKUP" "$CREDENTIAL_BACKUP" \
    "$HAD_CONFIG_FILE" "$HAD_CREDENTIAL_FILE" \
    "$CONFIG_RESTORED_FILE" "$CREDENTIAL_RESTORED_FILE" \
    "$INSTALL_STATE_FILE"
  if [ -f "$CONFIG_FILE" ]; then
    cp "$CONFIG_FILE" "$CONFIG_BACKUP"
    : >"$HAD_CONFIG_FILE"
  fi
  if [ -f "$CREDENTIAL_FILE" ]; then
    cp "$CREDENTIAL_FILE" "$CREDENTIAL_BACKUP"
    chmod 600 "$CREDENTIAL_BACKUP"
    : >"$HAD_CREDENTIAL_FILE"
  fi
  : >"$INSTALL_STATE_FILE"
}}

restore_enrollment_state() {{
  if [ -f "$CONFIG_BACKUP" ]; then
    cp "$CONFIG_BACKUP" "$CONFIG_FILE" || return 1
    : >"$CONFIG_RESTORED_FILE" || return 1
    rm -f "$CONFIG_BACKUP" || return 1
  elif [ ! -f "$CONFIG_RESTORED_FILE" ]; then
    if [ -f "$HAD_CONFIG_FILE" ]; then
      return 1
    fi
    rm -f "$CONFIG_FILE" || return 1
    : >"$CONFIG_RESTORED_FILE" || return 1
  fi
  if [ -f "$CREDENTIAL_BACKUP" ]; then
    cp "$CREDENTIAL_BACKUP" "$CREDENTIAL_FILE" || return 1
    : >"$CREDENTIAL_RESTORED_FILE" || return 1
    rm -f "$CREDENTIAL_BACKUP" || return 1
  elif [ ! -f "$CREDENTIAL_RESTORED_FILE" ]; then
    if [ -f "$HAD_CREDENTIAL_FILE" ]; then
      return 1
    fi
    rm -f "$CREDENTIAL_FILE" || return 1
    : >"$CREDENTIAL_RESTORED_FILE" || return 1
  fi
  rm -f "$INSTALL_STATE_FILE" || return 1
  rm -f "$HAD_CONFIG_FILE" "$HAD_CREDENTIAL_FILE" \
    "$CONFIG_RESTORED_FILE" "$CREDENTIAL_RESTORED_FILE"
}}

recover_interrupted_install() {{
  set_config_paths
  if [ -f "$INSTALL_STATE_FILE" ]; then
    echo "==> 중단된 설치의 수집기 설정 복원"
    if ! restore_enrollment_state; then
      echo "중단된 설치를 복원하지 못했습니다. 수집기를 종료하고 다시 실행하세요." >&2
      exit 1
    fi
  fi
}}

ENROLL_SUCCEEDED=0
ENROLL_STATE_COMMITTED=0
rollback_incomplete_enrollment() {{
  if [ "$ENROLL_SUCCEEDED" = 1 ] && [ "$ENROLL_STATE_COMMITTED" != 1 ]; then
    restore_enrollment_state || true
  fi
}}
trap rollback_incomplete_enrollment EXIT

recover_interrupted_install
backup_enrollment_state
echo "==> 관제센터 기기 코드 등록"
echo "아래에 표시되는 user code를 관제센터 기기 승인 화면에서 승인하세요."
if ! "$NEWBIN" enroll --url "$BASE" --device; then
  echo "기기 등록에 실패해 기존 수집기 설정을 복원합니다." >&2
  if ! restore_enrollment_state; then
    echo "기존 수집기 설정 복원에 실패했습니다. 수집기를 종료하고 다시 실행하세요." >&2
  fi
  rm -f "$NEWBIN"
  exit 1
fi
ENROLL_SUCCEEDED=1
echo "==> 수집기 서버 주소 기록"
write_base_url_config
mv "$NEWBIN" "$BIN"
echo "==> 로그인 서비스 등록"
"$BIN" install-service
rm -f "$INSTALL_STATE_FILE"
ENROLL_STATE_COMMITTED=1
if [ -f "$CREDENTIAL_BACKUP" ]; then
  : >"$CREDENTIAL_BACKUP" 2>/dev/null || true
fi
if ! rm -f "$CONFIG_BACKUP" "$CREDENTIAL_BACKUP" \
  "$HAD_CONFIG_FILE" "$HAD_CREDENTIAL_FILE" \
  "$CONFIG_RESTORED_FILE" "$CREDENTIAL_RESTORED_FILE" 2>/dev/null; then
  echo "설치는 완료됐지만 installer 백업 파일을 삭제하지 못했습니다." >&2
fi
echo "==> 설치 완료. 관제센터 인프라 화면에서 새 머신을 확인하세요."
"""


def _windows_script(base: str, asset: str, sha256: str) -> str:
    fallback = (
        'if errorlevel 1 "%SYS%\\WindowsPowerShell\\v1.0\\powershell.exe" '
        '-NoProfile -ExecutionPolicy Bypass -Command "'
        "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; "
        f"Invoke-WebRequest -UseBasicParsing -Uri '{asset}' -OutFile '%PART%'\"\n"
    )
    hash_line = (
        '"%SYS%\\certutil.exe" -hashfile "%PART%" SHA256 > "%TEMP%\\agentcenter-hash.txt"\n'
        "if errorlevel 1 goto fail\n"
        'set "HASH="\n'
        'for /f "skip=1 delims=" %%H in (\'type "%TEMP%\\agentcenter-hash.txt"\') do '
        'if not defined HASH set "HASH=%%H"\n'
        'if defined HASH set "HASH=%HASH: =%"\n'
    )
    config_ps = (
        "$p=$env:CFG_PS; $b=$env:BASE_PS; "
        "$lines=New-Object System.Collections.Generic.List[string]; "
        "$inTable=$false; "
        "if (Test-Path -LiteralPath $p) { "
        "foreach ($line in [IO.File]::ReadAllLines($p)) { "
        "if ($line -match '^\\s*\\[') { $inTable=$true }; "
        "if (-not $inTable -and $line -match '^\\s*(base_url|\\x22base_url\\x22|"
        "''base_url'')\\s*=') { continue }; "
        "[void]$lines.Add($line) "
        "} "
        "}; "
        "$lines.Insert(0,'base_url = '+[char]39+$b+[char]39); "
        "$tmp=$p+'.tmp'; [IO.File]::WriteAllLines("
        "$tmp,$lines,[System.Text.UTF8Encoding]::new($false)); "
        "if (Test-Path -LiteralPath $p) { "
        "[IO.File]::Replace($tmp,$p,[NullString]::Value) "
        "} else { [IO.File]::Move($tmp,$p) }"
    )
    config_line = (
        '"%SYS%\\WindowsPowerShell\\v1.0\\powershell.exe" '
        '-NoProfile -ExecutionPolicy Bypass -Command "' + config_ps + '"'
    )
    body = f"""@echo off
chcp 65001 >nul
setlocal
rem AgentCenter collector - double-click to enroll and register startup.
set "BASE={base}"
set "SYS=%SystemRoot%\\System32"
set "DIR=%LOCALAPPDATA%\\agentcenter\\bin"
set "EXE=%DIR%\\agentcenter-collector.exe"
set "PART=%EXE%.new.exe"
if not exist "%DIR%" mkdir "%DIR%"
echo ==^> Downloading collector
"%SYS%\\curl.exe" -fsSL --retry 3 -o "%PART%" "{asset}"
{fallback}if errorlevel 1 goto fail
{hash_line}if /I not "%HASH%"=="{sha256}" goto fail
echo ==^> Preparing enrollment backup
set "CFGDIR=%APPDATA%\\agentcenter"
set "CFG=%CFGDIR%\\collector.toml"
set "CRED=%CFGDIR%\\credential.json"
set "CFGBAK=%CFG%.installer-backup"
set "CREDBAK=%CRED%.installer-backup"
set "HADCFG=%CFGDIR%\\.installer-had-config"
set "HADCRED=%CFGDIR%\\.installer-had-credential"
set "CFGDONE=%CFGDIR%\\.installer-config-restored"
set "CREDDONE=%CFGDIR%\\.installer-credential-restored"
set "STATE=%CFGDIR%\\.installer-in-progress"
set "STATECOMMIT=%CFGDIR%\\.installer-committed"
if not exist "%CFGDIR%" mkdir "%CFGDIR%"
if not exist "%STATE%" goto recovery_done
echo ==^> Recovering interrupted install
call :restore_enrollment_state
if errorlevel 1 goto fail
:recovery_done
if exist "%STATECOMMIT%" del /f /q "%STATECOMMIT%" >nul 2>&1
if exist "%CFGBAK%" del /f /q "%CFGBAK%" >nul 2>&1
if exist "%CREDBAK%" del /f /q "%CREDBAK%" >nul 2>&1
if exist "%HADCFG%" del /f /q "%HADCFG%" >nul 2>&1
if exist "%HADCRED%" del /f /q "%HADCRED%" >nul 2>&1
if exist "%CFGDONE%" del /f /q "%CFGDONE%" >nul 2>&1
if exist "%CREDDONE%" del /f /q "%CREDDONE%" >nul 2>&1
if not exist "%CFG%" goto config_backup_done
copy /Y "%CFG%" "%CFGBAK%" >nul
if errorlevel 1 goto fail
echo 1>"%HADCFG%"
if not exist "%HADCFG%" goto fail
:config_backup_done
if not exist "%CRED%" goto credential_backup_done
copy /Y "%CRED%" "%CREDBAK%" >nul
if errorlevel 1 goto fail
echo 1>"%HADCRED%"
if not exist "%HADCRED%" goto fail
:credential_backup_done
echo in-progress>"%STATE%"
if not exist "%STATE%" goto fail

echo ==^> Approve this device in AgentCenter using the user code below
"%PART%" enroll --url "%BASE%" --device
if errorlevel 1 goto restore_enrollment

echo ==^> Writing collector config
set "CFG_PS=%CFG%"
set "BASE_PS=%BASE%"
{config_line}
if errorlevel 1 goto restore_enrollment
"%SYS%\\taskkill.exe" /F /IM agentcenter-collector.exe >nul 2>&1
if not errorlevel 1 set "KILLED=1"
move /Y "%PART%" "%EXE%" >nul
if errorlevel 1 goto restore_enrollment
move /Y "%STATE%" "%STATECOMMIT%" >nul 2>&1
if errorlevel 1 del /f /q "%STATE%" >nul 2>&1
if exist "%STATE%" goto restore_enrollment
if exist "%STATECOMMIT%" del /f /q "%STATECOMMIT%" >nul 2>&1
if exist "%CFGBAK%" del /f /q "%CFGBAK%" >nul 2>&1
if exist "%CREDBAK%" type nul>"%CREDBAK%" 2>nul
if exist "%CREDBAK%" del /f /q "%CREDBAK%" >nul 2>&1
if exist "%CREDBAK%" echo Sensitive installer credential backup could not be removed.>&2
if exist "%HADCFG%" del /f /q "%HADCFG%" >nul 2>&1
if exist "%HADCRED%" del /f /q "%HADCRED%" >nul 2>&1
if exist "%CFGDONE%" del /f /q "%CFGDONE%" >nul 2>&1
if exist "%CREDDONE%" del /f /q "%CREDDONE%" >nul 2>&1

echo ==^> Registering startup entry
"%EXE%" install-service
if errorlevel 1 goto fail
echo ==^> Install complete. Check the dashboard for this machine.
pause
exit /b 0
:restore_enrollment
call :restore_enrollment_state
if errorlevel 1 echo Rollback failed - close the collector and run this installer again.>&2
goto fail

:restore_enrollment_state
set "RESTORE_FAILED="
if exist "%CFGBAK%" goto restore_config_backup
if exist "%CFGDONE%" goto restore_credential_state
if exist "%HADCFG%" goto missing_config_backup
if exist "%CFG%" del /f /q "%CFG%" >nul 2>&1
if exist "%CFG%" set "RESTORE_FAILED=1"
if not exist "%CFG%" echo 1>"%CFGDONE%"
if not exist "%CFGDONE%" set "RESTORE_FAILED=1"
goto restore_credential_state
:restore_config_backup
copy /Y "%CFGBAK%" "%CFG%" >nul
if errorlevel 1 set "RESTORE_FAILED=1"
if not defined RESTORE_FAILED echo 1>"%CFGDONE%"
if not exist "%CFGDONE%" set "RESTORE_FAILED=1"
if not defined RESTORE_FAILED del /f /q "%CFGBAK%" >nul 2>&1
if exist "%CFGBAK%" set "RESTORE_FAILED=1"
goto restore_credential_state
:missing_config_backup
set "RESTORE_FAILED=1"
:restore_credential_state
if exist "%CREDBAK%" goto restore_credential_backup
if exist "%CREDDONE%" goto restore_state_cleanup
if exist "%HADCRED%" goto missing_credential_backup
if exist "%CRED%" del /f /q "%CRED%" >nul 2>&1
if exist "%CRED%" set "RESTORE_FAILED=1"
if not exist "%CRED%" echo 1>"%CREDDONE%"
if not exist "%CREDDONE%" set "RESTORE_FAILED=1"
goto restore_state_cleanup
:restore_credential_backup
copy /Y "%CREDBAK%" "%CRED%" >nul
if errorlevel 1 set "RESTORE_FAILED=1"
if not defined RESTORE_FAILED echo 1>"%CREDDONE%"
if not exist "%CREDDONE%" set "RESTORE_FAILED=1"
if not defined RESTORE_FAILED del /f /q "%CREDBAK%" >nul 2>&1
if exist "%CREDBAK%" set "RESTORE_FAILED=1"
goto restore_state_cleanup
:missing_credential_backup
set "RESTORE_FAILED=1"
:restore_state_cleanup
if defined RESTORE_FAILED exit /b 1
if exist "%STATE%" move /Y "%STATE%" "%STATE%.recovered" >nul 2>&1
if exist "%STATE%" exit /b 1
if exist "%STATE%.recovered" del /f /q "%STATE%.recovered" >nul 2>&1
if exist "%HADCFG%" del /f /q "%HADCFG%" >nul 2>&1
if exist "%HADCRED%" del /f /q "%HADCRED%" >nul 2>&1
if exist "%CFGDONE%" del /f /q "%CFGDONE%" >nul 2>&1
if exist "%CREDDONE%" del /f /q "%CREDDONE%" >nul 2>&1
exit /b 0

:fail
if exist "%PART%" del /f /q "%PART%" >nul 2>&1
if defined KILLED if exist "%EXE%" start "" "%EXE%" run
echo Install failed - send the error above to your administrator.
pause
exit /b 1
"""
    return body.replace("\n", "\r\n")


def build_installer(
    os_name: str,
    base_url: str,
    arch: str = "",
) -> tuple[str, str, str]:
    """(파일명, MIME, 스크립트 본문) — 지원하지 않는 플랫폼은 ValueError."""
    if os_name not in _OSES:
        raise ValueError("unsupported os")
    asset = asset_url(os_name, arch)
    if asset is None:
        raise ValueError("unsupported platform")
    # 해시는 핀 고정한 릴리스에만 유효하다 — 태그를 바꾸면 새 에셋의 해시가
    # 없으므로 발급을 거부한다(이전 해시로 잘못 검증하지 않는다).
    sha256 = (
        _ASSET_SHA256.get(asset.rsplit("/", 1)[-1])
        if _RELEASE == _PINNED_RELEASE
        else None
    )
    if sha256 is None:
        raise ValueError("collector asset checksum is not pinned")
    base = validate_base_url(base_url)
    if os_name == "windows":
        return (
            "install-agentcenter-collector.cmd",
            "text/plain; charset=utf-8",
            _windows_script(base, asset, sha256),
        )
    suffix = "command" if os_name == "macos" else "sh"
    return (
        f"install-agentcenter-collector.{suffix}",
        "text/x-shellscript; charset=utf-8",
        _posix_script(base, asset, sha256),
    )
