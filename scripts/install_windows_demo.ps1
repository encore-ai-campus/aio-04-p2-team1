param(
    [string]$BaseUrl = 'http://127.0.0.1:8000',
    [string]$Model = 'gpt-6.2-sol',
    [int]$IntervalMinutes = 1440,
    [string]$EnrollmentTokenFile = '',
    [switch]$AcceptLocalRead,
    [switch]$AcceptModelProbe
)

$ErrorActionPreference = 'Stop'
if ($IntervalMinutes -lt 5) { throw 'IntervalMinutes must be at least 5.' }
if ($BaseUrl -notmatch '^https://|^http://(127\.0\.0\.1|localhost)(:\d+)?$') {
    throw 'Use HTTPS or a local loopback HTTP address.'
}

$node = (Get-Command node -ErrorAction Stop).Source
$codex = (Get-Command codex -ErrorAction SilentlyContinue)
$codexScript = Join-Path $env:APPDATA 'npm\node_modules\@openai\codex\bin\codex.js'
$source = Split-Path -Parent $MyInvocation.MyCommand.Path
$install = Join-Path $env:LOCALAPPDATA 'AgentCenter\DemoCollector'
$data = Join-Path $install 'data'
New-Item -ItemType Directory -Force -Path $data | Out-Null

$readConsent = $AcceptLocalRead -or
    ((Read-Host 'Allow reading local Codex turn metadata (model and usage)? [y/N]') -eq 'y')
$probeConsent = $readConsent -and ($AcceptModelProbe -or
    ((Read-Host 'Allow periodic Codex model requests that consume tokens? [y/N]') -eq 'y'))
if ($probeConsent -and -not (Test-Path -LiteralPath $codexScript)) {
    Write-Host 'The Codex App Server executable was not found. Use the dashboard manual model form.'
    $probeConsent = $false
}
$enrollment = if ($EnrollmentTokenFile) {
    (Get-Content -LiteralPath $EnrollmentTokenFile -Raw).Trim()
} else {
    Read-Host 'Enter the one-time connector enrollment token'
}
if ([string]::IsNullOrWhiteSpace($enrollment)) { throw 'Enrollment token is required.' }
$response = Invoke-RestMethod -Method Post -Uri "$($BaseUrl.TrimEnd('/'))/api/v1/connectors/enroll" `
    -ContentType 'application/json' -Body (@{ token = $enrollment } | ConvertTo-Json)
if (-not $response.credential) { throw 'Server did not return a connector credential.' }

Copy-Item -LiteralPath (Join-Path $source 'windows_demo_collector.mjs') -Destination $install -Force
Copy-Item -LiteralPath (Join-Path $source 'verify_codex_appserver.mjs') -Destination $install -Force
$configPath = Join-Path $install 'config.json'
@{
    base_url = $BaseUrl.TrimEnd('/')
    credential = $response.credential
    data_dir = $data
    model = $Model
    interval_minutes = $IntervalMinutes
    model_probe_consent = $probeConsent
} | ConvertTo-Json | Set-Content -LiteralPath $configPath -Encoding UTF8

$principal = [Security.Principal.WindowsIdentity]::GetCurrent().Name
& icacls.exe $install /inheritance:r /grant:r "${principal}:(OI)(CI)F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict collector configuration permissions.' }
& icacls.exe $configPath /inheritance:r /grant:r "${principal}:F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict connector credential permissions.' }
$taskName = 'AgentCenter Demo Collector'
$script = Join-Path $install 'windows_demo_collector.mjs'
$action = New-ScheduledTaskAction -Execute $node -Argument "`"$script`" `"$configPath`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principal
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType Interactive -RunLevel Limited
# 노트북이 배터리일 때도 시작하고, 전원을 뽑아도 중지하지 않는다(기본값은 둘 다 막음).
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $taskPrincipal -Settings $settings -Description 'Agent Center Windows demo collector' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName

Write-Host "Installed: $install"
Write-Host "Task: $taskName"
Write-Host "Codex CLI: $($codex.Source)"
if (-not $probeConsent) {
    Write-Host 'Model probing is disabled. Add the model through the dashboard manual agent form.'
}
