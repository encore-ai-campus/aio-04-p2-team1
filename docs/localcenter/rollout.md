# Rollout — 설치·전환·롤백

## 1. 사전 준비

- 관제센터에서 **enrollment token** 발급(1회용, 짧은 만료).
- 서버 URL 확인(HTTPS, 사내 CA면 PEM 준비).
- (선택) git 설치 — `install_git` 스킬 op에만 필요.

## 2. 설치

### macOS

```bash
curl -fsSL https://<server>/downloads/agentcenter-collector-macos-universal.tar.gz | tar xz
sudo install agentcenter-collector /usr/local/bin/   # 또는 ~/.local/bin
agentcenter-collector enroll --url https://<server> --token <token>
agentcenter-collector doctor
agentcenter-collector install-service            # LaunchAgent
launchctl list | grep agentcenter                  # 확인
```

### Linux

```bash
curl -fsSL https://<server>/downloads/agentcenter-collector-linux-x86_64.tar.gz | tar xz
install -m 0755 agentcenter-collector ~/.local/bin/
agentcenter-collector enroll --url https://<server> --token <token>
agentcenter-collector install-service --user      # systemd --user
systemctl --user status agentcenter-collector
```

### Windows (PowerShell)

```powershell
Expand-Archive agentcenter-collector-windows-x64.zip -DestinationPath $env:LOCALAPPDATA\agentcenter\bin
& "$env:LOCALAPPDATA\agentcenter\bin\agentcenter-collector.exe" enroll --url https://<server> --token <token>
& "$env:LOCALAPPDATA\agentcenter\bin\agentcenter-collector.exe" doctor
& "$env:LOCALAPPDATA\agentcenter\bin\agentcenter-collector.exe" install-service
schtasks /Query /TN "AgentCenter Collector"
```

- 기본은 **로그온 작업 스케줄러**(관리자 권한 불필요, 사용자 세션에서 실행).
- 시스템 서비스가 필요한 경우 `install-service --windows-service`(관리자).

## 3. 확인

```bash
agentcenter-collector status     # credential, config version, 소스 상태, 최근 오류
agentcenter-collector doctor     # 경로/권한/TLS/git/서비스 상태
```

관제센터:
- 머신 목록에 PC 표시, `last_heartbeat` 갱신.
- 실행 내역/에이전트 상태에 세션 표시(소스에 활동이 있어야 함).
- 스킬 매니저에 로컬 스킬 인벤토리 표시.

## 4. Python 수집기와 공존

이벤트 id가 동일하므로 동시 실행해도 서버에서 중복이 흡수된다.

| 항목 | Python | Rust | 공존 |
|---|---|---|---|
| credential | 동일 connector | 동일 connector | 그대로 사용 |
| event id | `prefix+sha1(...)` | 동일 | 서버 dedupe |
| state | `<state_dir>/<tool>.json` | 동일 경로 사용 가능 | **동시 쓰기 금지** — 한쪽만 활성 |
| skill ops | pending claim CAS | 동일 | claim이 중복 실행 차단 |

권장 전환 순서:

1. Rust를 **수집만** 실행(스킬 op 비활성: `[skills] enabled=false`)으로 1~2일 관측.
2. 서버 데이터가 Python과 동일한지 확인(세션 수·모델·토큰).
3. Python 서비스 중지(LaunchAgent/systemd) → Rust 스킬 op 활성.
4. 상태 파일은 Python 것을 재사용하지 말고 Rust가 새 epoch로 시작(중복은 dedupe).

## 5. 롤백

1. Rust 서비스 중지(`uninstall-service` 또는 `systemctl --user stop`).
2. Python 수집기 서비스 재활성화.
3. Rust state/config는 보존(재전환 시 재사용 가능). credential은 그대로.

롤백 트리거: 24시간 내 이벤트 누락/중복 발견, 401/403 반복, CPU/메모리 이상, 스킬 op 오작동.

## 6. 운영 모니터링

- 로컬: `~/.agentcenter/collector/collector.log`(JSON), `status`, `doctor`.
- 서버: 머신 상세의 collector status/version/last heartbeat, 스킬 큐 깊이.
- 권장 알림: heartbeat 5분 이상 끊김, 상태 `error` 5분 지속, sync 실패 반복.

## 7. 장애 대응

| 증상 | 확인 | 조치 |
|---|---|---|
| 401/403 반복 | credential 만료/철회 | 재enroll(새 토큰) 또는 관리자 확인 |
| 429 | ingest 레이트리밋 | 주기 상향, 배치 크기 축소 |
| 5xx 지속 | 서버 상태 | 자동 백오프 대기, 서버 점검 |
| 상태 파일 손상 | `.corrupt-*` 존재 | 자동 백업 확인, 필요 시 삭제 후 재시작 |
| `install_git` 실패 | `doctor`의 git 확인 | git 설치 또는 해당 op 실패로 수용 |
| Windows 경로 오류 | 예약 이름/정션 경고 | 스킬 이름/경로 수정 |
| 디스크 가득 | 로그/상태 쓰기 오류 | 로그 로테이션, 공간 확보 |

## 8. 릴리스 체크리스트

- [ ] 3 OS CI green(포맷/클리피/테스트/빌드)
- [ ] 이벤트 id 골든 패리티 테스트 통과
- [ ] 경로 jail OS별 테스트 통과
- [ ] E2E(enroll→batch→sync→install/uninstall) 통과
- [ ] 아티팩트 SHA-256 체크섬 게시
- [ ] `doctor`/`status`가 시크릿을 출력하지 않음
- [ ] 롤백 절차 리허설
- [ ] 관제센터 머신 상세에서 신규 수집기 상태 확인
