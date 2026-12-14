#Requires -Version 5.1
# Windows 로그온 시 시작하는 pc_collector(단일 수집기) 예약 작업 등록 — B07 Windows 전환용 (초안, 2026-12-09).
#
# 이 스크립트는 작업을 "등록만" 한다. 시작하지 않고, 기존 작업('AgentCenter Windows Codex',
# 'AgentCenter Windows Local Agent')도 건드리지 않는다. 전환 순서(기존 작업 중지 → 상태 이식 →
# 새 작업 시작 → 기존 작업 비활성)는 docs/v1.0.4/20번 "Windows 전환 절차"를 따른다.
#
# 자격증명은 기존 windows_codex.env 의 AGENTCENTER_BASE_URL / AGENTCENTER_CONNECTOR_TOKEN 줄만
# 새 env 파일로 복사한다(값은 출력하지 않는다). 서버에 저장된 수집기 설정이 없으면 서버 기본값이
# devin·skill_actions·usage_hud 를 모두 켜므로, 서버 조회를 끄고(AGENTCENTER_CONFIG_DISABLED=1)
# 상태 폴더의 pc-config.json(안전값)을 쓴다. pc-config.json 은 이 스크립트가 없을 때만 만든다.
param([switch]$Force)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$srcEnv = Join-Path $repo 'data\local-demo\secrets\windows_codex.env'
$envPath = Join-Path $repo 'data\local-demo\secrets\windows_pc.env'
$stateDir = Join-Path $repo 'data\local-demo\pc-collector\state'
$logDir = Join-Path $repo 'logs\local-demo'
$log = Join-Path $logDir 'windows_pc_collector.log'
$taskName = 'AgentCenter Windows PC Collector'
if (-not (Test-Path -LiteralPath $python)) { throw 'Project Python environment is missing.' }
if (-not (Test-Path -LiteralPath $srcEnv)) { throw 'Source env file (windows_codex.env) is missing.' }
if ((Test-Path -LiteralPath $envPath) -and -not $Force) { throw "Env file exists: use -Force to rewrite ($envPath)." }
if ((Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) -and -not $Force) { throw "Task exists: use -Force to replace ($taskName)." }
New-Item -ItemType Directory -Force -Path $logDir, $stateDir | Out-Null

# env 파일: 접속 정보 2줄 + 안전 설정. 값은 화면에 출력하지 않는다.
$keep = Get-Content -LiteralPath $srcEnv | Where-Object { $_ -match '^(AGENTCENTER_BASE_URL|AGENTCENTER_CONNECTOR_TOKEN)=' }
if (($keep | Measure-Object).Count -ne 2) { throw 'Source env must contain AGENTCENTER_BASE_URL and AGENTCENTER_CONNECTOR_TOKEN.' }
$stateFwd = $stateDir.Replace('\', '/')
$lines = @($keep) + @(
    'AGENTCENTER_LOCAL_NOTIFY=off',
    'AGENTCENTER_LOCAL_ACTIVITY=off',
    "AGENTCENTER_PC_STATE_DIR=$stateFwd",
    'AGENTCENTER_CONFIG_DISABLED=1',
    'AGENTCENTER_PC_SKILL_ACTION_SECONDS=0'
)
Set-Content -LiteralPath $envPath -Value $lines -Encoding ascii
$principal = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $envPath /inheritance:r /grant:r "${principal}:F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict connector credential permissions.' }

# 안전 설정(없을 때만): devin 끔, skill_actions 끔, usage_hud 끔.
$cfg = Join-Path $stateDir 'pc-config.json'
if (-not (Test-Path -LiteralPath $cfg)) {
    $json = '{"version": 1, "config": {"sources": {"claude": true, "codex": true, "gemini": true, "devin": false, "local_agent": true}, "poll_seconds": 30, "heartbeat_seconds": 60, "skill_actions": {"enabled": false}, "usage_hud": {"enabled": false}, "min_agent_version": "0.1.0"}, "updated_at": "2026-12-09T00:00:00+00:00"}'
    Set-Content -LiteralPath $cfg -Value $json -Encoding ascii
}

# 기존 작업과 같은 방식: 파이썬을 직접 실행한다.
# (pc_collector.main 은 logging.basicConfig 만 호출하므로 먼저 파일 핸들러를 달아 둔다.)
# 경로는 -c 소스에 넣지 않는다 — 작은따옴표가 든 경로(O'Brien 등)가 Python 구문을 깨고
# 코드 주입 통로가 되기 때문이다. User 범위 env로 넘겨야 AtLogOn 작업이 로그온 시점에
# 값을 상속한다(등록 셸의 $env:는 예약 작업 프로세스로 전달되지 않는다).
[Environment]::SetEnvironmentVariable('AGENTCENTER_PC_COLLECTOR_ENV', $envPath.Replace('\', '/'), 'User')
[Environment]::SetEnvironmentVariable('AGENTCENTER_PC_COLLECTOR_LOG', $log.Replace('\', '/'), 'User')
$code = "import os,sys,logging; from connector.source_registry import rotating_log_handler; " +
    "logging.basicConfig(handlers=[rotating_log_handler(os.environ['AGENTCENTER_PC_COLLECTOR_LOG'])],level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s'); " +
    "from connector.pc_collector import main; sys.exit(main())"
# 창이 뜨지 않게 conhost --headless로 감싼다(보이는 터미널 창을 닫으면 수집기가 종료되기 때문).
$conhost = Join-Path $env:WINDIR 'System32\conhost.exe'
$action = New-ScheduledTaskAction -Execute $conhost -Argument "--headless `"$python`" -c `"$code`"" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principal
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType Interactive -RunLevel Limited
# 기존 작업은 기본 72시간 실행 제한이 걸려 있다. 상주 수집기이므로 제한 없음(0)으로 둔다.
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -Hidden
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $taskPrincipal -Settings $settings -Description 'AgentCenter Windows pc_collector (single collector)' -Force | Out-Null
Write-Output "Registered '$taskName' (not started). State dir: $stateDir"
