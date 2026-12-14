#Requires -Version 5.1
# Windows 로그온 시 WSL(Ubuntu)을 계속 켜 두는 예약 작업 등록.
# 배경(2026-12-08 실측): WSL은 열린 세션이 없으면 약 20초 뒤 꺼지고, 그 안의 수집기
# 서비스(agentcenter-demo-collector·agentcenter-demo-codex)도 함께 멈춘다. 서비스는
# enabled지만 WSL을 자동으로 띄우는 장치가 없었다. 세션 하나(`sleep infinity`)가 열려
# 있는 동안 사용자 서비스 관리자가 올라와 두 서비스가 active가 된다(실측).
# 이 작업은 로그온 때 그 세션을 숨김 창으로 하나 열어 둔다. 자격증명은 다루지 않는다.
# 제거: Unregister-ScheduledTask -TaskName 'AgentCenter WSL Keepalive' -Confirm:$false
param(
    [string]$Distro = 'Ubuntu',
    [string]$LinuxUser = 'playdata'
)
$ErrorActionPreference = 'Stop'
$taskName = 'AgentCenter WSL Keepalive'
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl)) { throw 'wsl.exe is missing.' }
$principal = [Security.Principal.WindowsIdentity]::GetCurrent().Name
# wsl.exe를 직접 실행한다. conhost --headless로 감싸면 작업을 중지할 때 conhost만 끝나고
# wsl.exe가 고아로 남는다(2026-12-08 실측). 직접 실행하면 창이 뜨지 않고 중지 시 둘 다 종료된다.
$action = New-ScheduledTaskAction -Execute $wsl -Argument "-d $Distro -u $LinuxUser -- sleep infinity"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $principal
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $principal -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $taskPrincipal -Settings $settings `
    -Description 'Keeps WSL running so AgentCenter WSL collector services stay up' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
