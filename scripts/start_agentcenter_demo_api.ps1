#Requires -Version 5.1
<#
.SYNOPSIS
  AgentCenter 데모 API 서버 2개 + 한정 워커 기동 — 로그인 자동 시작용.
.DESCRIPTION
  - 127.0.0.1:8000   Windows 로컬 UI/API
  - 172.21.32.1:8001 WSL 게이트웨이 주소 (WSL 수집기용)
  - scripts/run_demo_worker.py  대화 임베딩·만료 대화 정리·챗봇 실행 처리
    (스킬레이더는 다루지 않는다, 1211-OP01)
  DB: 기본은 .env의 AGENTCENTER_DATABASE_URL(Supabase)이다. 2026-12-10 23:04
  사용자 지시로 데모 운영을 Supabase로 옮겼다. -Sqlite를 주면 data/local-demo의
  데모 SQLite로 되돌리며, 이때 워커는 띄우지 않는다(임베딩이 PostgreSQL 전용).
  예전처럼 AGENTCENTER_DB_PATH만 지정하면 .env의 DATABASE_URL이 우선해
  SQLite로 바뀌지 않는다 — 그래서 같은 이름의 AGENTCENTER_DATABASE_URL을 쓴다.
  이미 health가 200인 서버, 이미 실행 중인 워커는 건너뛴다(멱등). WSL 게이트웨이
  주소가 없으면 최대 60초 기다린 뒤 그래도 없으면 8001만 건너뛴다.
  로그는 프로젝트 logs/local-demo/agentcenter_api_*.log, demo_worker_*.log.
#>
param([switch]$Sqlite)
$ErrorActionPreference = 'Continue'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
$logDir = Join-Path $repo 'logs\local-demo'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$dataDir = Join-Path $repo 'data\local-demo'
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
if ($Sqlite) {
    # 프로세스 환경변수가 .env보다 우선한다 — 이 실행에서만 SQLite를 쓴다.
    $env:AGENTCENTER_DATABASE_URL = Join-Path $dataDir 'agentcenter_demo.db'
}
$env:AGENTCENTER_MODE = 'debug'

# 대화 검색 설정은 항상 .env 값을 쓴다 — 터미널에 남은 같은 이름의 변수가 .env보다
# 우선해 바꾼 값이 무시된 적이 있다(12-13: 검색 상한 4.0 대신 2.0 적용, 1213-LG28).
Get-ChildItem Env: | Where-Object { $_.Name -like 'AGENTCENTER_CONVERSATION_*' } |
    ForEach-Object { Remove-Item "Env:$($_.Name)" -ErrorAction SilentlyContinue }

function Test-Api([string]$url) {
    try {
        return (Invoke-WebRequest -Uri "$url/api/v1/health" -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200
    } catch { return $false }
}

function Start-Api([string]$bindHost, [int]$port, [string]$tag) {
    $stamp = (Get-Date).ToString('yyyyMMddTHHmmssfff')
    $out = Join-Path $logDir "agentcenter_api_${tag}_${stamp}.out.log"
    $err = Join-Path $logDir "agentcenter_api_${tag}_${stamp}.err.log"
    Start-Process -FilePath $python `
        -ArgumentList '-m', 'uvicorn', 'agentcenter.api.app:app',
            '--host', $bindHost, '--port', "$port" `
        -WorkingDirectory $repo -WindowStyle Hidden `
        -RedirectStandardOutput $out -RedirectStandardError $err
}

if (-not (Test-Api 'http://127.0.0.1:8000')) {
    Start-Api '127.0.0.1' 8000 'local'
}

# 한정 워커 — WSL 대기(최대 60초)보다 먼저 띄운다. 워커 자체도 잠금 파일로
# 중복 기동을 막지만, 이미 떠 있으면 프로세스를 새로 만들지 않는다.
function Test-DemoWorker {
    return [bool](Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like '*run_demo_worker.py*' })
}
if (-not $Sqlite -and -not (Test-DemoWorker)) {
    $stamp = (Get-Date).ToString('yyyyMMddTHHmmssfff')
    Start-Process -FilePath $python `
        -ArgumentList (Join-Path $repo 'scripts\run_demo_worker.py') `
        -WorkingDirectory $repo -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logDir "demo_worker_${stamp}.out.log") `
        -RedirectStandardError (Join-Path $logDir "demo_worker_${stamp}.err.log")
}

# WSL 게이트웨이 주소 대기 — 로그인 직후 WSL 어댑터가 아직 없을 수 있다.
$wslHost = '172.21.32.1'
function Test-WslHost {
    if (Get-NetIPAddress -IPAddress $wslHost -ErrorAction SilentlyContinue) { return $true }
    # 제한된 실행 계정에서는 Get-NetIPAddress가 어댑터를 숨길 수 있다.
    return [bool](ipconfig | Select-String -SimpleMatch $wslHost -Quiet)
}
$deadline = (Get-Date).AddSeconds(60)
while (-not (Test-WslHost) `
        -and (Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 5
}
if ((Test-WslHost) `
        -and -not (Test-Api "http://${wslHost}:8001")) {
    Start-Api $wslHost 8001 'wsl'
}
