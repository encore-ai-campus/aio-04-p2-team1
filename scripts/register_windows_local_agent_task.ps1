#Requires -Version 5.1
# Windows 로그온 시 시작하는 통합 로컬 수집기(local_agent_collector) 예약 작업 등록.
# 현재 구성: Claude만 수집하고 Claude 토큰(usage)을 계량한다. Codex는 별도 작업
# ('AgentCenter Windows Codex')이 계량하므로 SOURCES에 넣지 않는다(이중 집계 방지).
# 자격증명·소스·상태 경로는 data\local-demo\secrets\windows_claude_lac.env 에 있고,
# 이 스크립트는 값을 출력하지 않는다. 기준선(resid_*)을 먼저 상태 파일에 이식해야 한다.
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$envPath = Join-Path $repo 'data\local-demo\secrets\windows_claude_lac.env'
$logDir = Join-Path $repo 'logs\local-demo'
$taskName = 'AgentCenter Windows Local Agent'
if (-not (Test-Path -LiteralPath $python)) { throw 'Project Python environment is missing.' }
if (-not (Test-Path -LiteralPath $envPath)) { throw 'Local agent env file is missing.' }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$principal = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $envPath /inheritance:r /grant:r "${principal}:F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict connector credential permissions.' }
$log = Join-Path $logDir 'windows_local_agent.log'
# 고정 로그 파일: 5MiB마다 회전하고 .1~.3 백업을 유지한다.
# 작업 스케줄러는 환경변수를 줄 수 없다. cmd로 감싸면 작업을 중지할 때 cmd만 종료되고
# 파이썬 수집기가 고아로 남으므로(2026-12-08 실측), 파이썬을 직접 실행하고 env 파일 경로·
# 로그 파일 설정은 -c 안에서 한다. venv 런처가 자식 파이썬을 함께 종료한다.
$envFwd = $envPath.Replace('\', '/')
$logFwd = $log.Replace('\', '/')
$code = "import os,logging,runpy; from connector.source_registry import rotating_log_handler; " +
    "os.environ.setdefault('AGENTCENTER_LOCAL_AGENT_ENV','$envFwd'); " +
    "logging.basicConfig(handlers=[rotating_log_handler('$logFwd')],level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s'); " +
    "runpy.run_module('connector.local_agent_collector',run_name='__main__')"
$action = New-ScheduledTaskAction -Execute $python -Argument "-c `"$code`"" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principal
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType Interactive -RunLevel Limited
# 노트북이 배터리일 때도 시작하고, 전원을 뽑아도 중지하지 않는다(기본값은 둘 다 막음 — 2026-12-08 실측으로 수집기가 종료됨).
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $taskPrincipal -Settings $settings -Description 'AgentCenter Windows local agent collector (Claude sessions + usage)' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
