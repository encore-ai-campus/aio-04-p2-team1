#Requires -Version 5.1
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$existingConfig = Join-Path $env:LOCALAPPDATA 'AgentCenter\DemoCollector\config.json'
$secretsDir = Join-Path $repo 'data\local-demo\secrets'
$envPath = Join-Path $secretsDir 'windows_codex.env'
if (-not (Test-Path -LiteralPath $python)) { throw 'Project Python environment is missing.' }
New-Item -ItemType Directory -Force -Path $secretsDir | Out-Null
if (-not (Test-Path -LiteralPath $envPath)) {
    if (-not (Test-Path -LiteralPath $existingConfig)) { throw 'Windows demo connector is not installed.' }
    $config = Get-Content -LiteralPath $existingConfig -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $config.base_url -or -not $config.credential) { throw 'Windows demo connector configuration is incomplete.' }
    $content = "AGENTCENTER_BASE_URL=$($config.base_url)`nAGENTCENTER_CONNECTOR_TOKEN=$($config.credential)`n"
    [IO.File]::WriteAllText($envPath, $content, [Text.UTF8Encoding]::new($false))
}
$principal = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $envPath /inheritance:r /grant:r "${principal}:F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict connector credential permissions.' }
$action = New-ScheduledTaskAction -Execute $python -Argument '-m connector.codex_collector' -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principal
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType Interactive -RunLevel Limited
# 노트북이 배터리일 때도 시작하고, 전원을 뽑아도 중지하지 않는다(기본값은 둘 다 막음 — 2026-12-08 실측으로 수집기가 종료됨).
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'AgentCenter Windows Codex' -Action $action -Trigger $trigger `
    -Principal $taskPrincipal -Settings $settings -Description 'AgentCenter Windows Codex CLI and Desktop file collector' -Force | Out-Null
Start-ScheduledTask -TaskName 'AgentCenter Windows Codex'
