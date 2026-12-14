$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
    -Argument '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "C:\TeamProject_2\agentcenter\scripts\start_agentcenter_demo_api.ps1"'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
# 노트북이 배터리일 때도 시작하고, 전원을 뽑아도 중지하지 않는다(기본값은 둘 다 막음).
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'AgentCenter Demo API' -Action $action -Trigger $trigger `
    -Settings $settings -Description 'AgentCenter demo API auto-start: 127.0.0.1:8000 + WSL 172.21.32.1:8001' -Force | Out-Null
Get-ScheduledTask -TaskName 'AgentCenter Demo API' | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName 'AgentCenter Demo API' | Select-Object LastRunTime, LastTaskResult, NextRunTime
