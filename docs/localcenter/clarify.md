# Clarifications & Decisions

`spec.md` 작성 과정에서 확정한 결정과 가정. 구현 전에 이 문서가 바뀌면 spec/plan/tasks도 함께 갱신한다.

## 결정

### D1. 배포 형태: 단일 바이너리
- **결정**: `agentcenter-collector` 하나의 실행 파일. 서브커맨드로 enroll/run/status/doctor/service를 제공한다.
- **대안**: 데몬+CLI 2개, 또는 Python과 동일한 스크립트.
- **근거**: 사용자 요구(“rust로 독립실행파일”), 설치 단순화, 의존성 제거.
- **트레이드오프**: 바이너리 크기 증가(약 8~15MB). 정적 링크(musl)로 배포.

### D2. 이벤트 id·타입은 Python 구현과 100% 동일
- **결정**: `id = prefix + sha1(f"{session_key}|{etype}|{status}|{seq}|{tag}")[:32]`.
- **근거**: 서버는 `(connector_id, event_id)`로 멱등 처리한다. Python 수집기와 동시 실행/마이그레이션 중 중복이 생기지 않아야 한다.
- **테스트**: 고정 입력 → 고정 id 골든 테스트(계약 테스트).

### D3. 설정 우선순위: 로컬 bootstrap > 서버 config
- **결정**: `base_url`, credential, state dir, 소스 경로 override, 로그 레벨은 로컬 파일/CLI/env가 최종. 서버 config는 poll/heartbeat 주기, 소스 on/off, 스킬 op on/off, 최소 버전만 제어.
- **근거**: 기존 009 spec의 “서버 config는 힌트, 로컬 정책 우선”.

### D4. 자격증명 저장
- **결정**: 가능하면 OS 키체인(keyring). 실패 시 `~/.agentcenter/collector/credential` 파일 `0600` + 디렉터리 `0700`.
- **근거**: 평문 env 파일은 유출 위험. 서비스 환경변수에도 시크릿을 넣지 않는다.
- **테스트**: 파일 권한 검증, 로그 마스킹.

### D5. 상태 파일
- **결정**: 소스별 `<state_dir>/<source>.json` (Python과 동일 분리). 스키마 버전 포함, 원자적 쓰기.
- **근거**: 소스별 재시작·비활성화가 다른 소스에 영향을 주지 않는다.
- **마이그레이션**: 스키마 버전 불일치 시 백업 후 초기화(이벤트 재전송은 서버 dedupe가 흡수).

### D6. 이벤트 전송 단위
- **결정**: 소스별 배치, 최대 200개 또는 1MB. 성공 시에만 상태의 seq 기준선을 커밋.
- **근거**: 부분 실패 시 중복 전송이 안전(멱등), 유실 방지.
- **백오프**: 429/5xx → 1s, 2s, 4s(±20% jitter), 최대 3회. 4xx는 즉시 실패.

### D7. 스킬 op 실행
- **결정**: 지원 op는 `install_git`, `upload`, `uninstall`, `set_enabled`, `read_file`, `write_file`. `install_git`은 https+443+allowlist 호스트만.
- **근거**: 기존 서버 validator(`services/local_skills.py`)와 동일 계약. 셸을 쓰지 않고 `git2`/`git` CLI 중 하나를 선택해야 한다.
- **선택**: `git` CLI를 `Command::new("git")`로 실행(인자 배열, 셸 없음). `git2`(libgit2)은 빌드 복잡도가 커서 제외.
- **한계**: git 바이너리 미설치 시 `install_git`만 실패로 보고(다른 op는 정상).

### D8. 세션 소스 범위
- **결정(1차)**: claude-code(JSONL), codex(rollout JSONL), gemini(SQLite/로그), devin(SQLite), local(프로세스 스캔).
- **후속**: opencode/goose/crush 등 `local_session_sources.py` 소스. 1차에서는 구조만 확장 가능하게 둔다.
- **근거**: 사용자 PC에서 실제 사용 중인 소스 우선.

### D9. 동시성 모델
- **결정**: Tokio 멀티스레드 런타임. 소스별 독립 task + supervisor, 스킬 루프/상태/하트비트 task 분리.
- **근거**: 한 소스의 느린 IO/파싱이 다른 소스를 막지 않아야 한다(FR-015).

### D10. 3개 OS 동시 지원 (macOS·Windows·Linux)
- **결정**: 1차부터 3개 OS 바이너리를 제공한다. 플랫폼 계층은 `#[cfg(windows)]`/`#[cfg(unix)]`로 분리한다.
  - macOS: arm64 + x86_64(universal2 권장), launchd LaunchAgent.
  - Linux: x86_64 + aarch64, musl 정적 바이너리, systemd user(기본)/system.
  - Windows: x86_64(arm64 후속), **작업 스케줄러 로그온 트리거 기본**(관리자 권한 불필요), Windows Service는 선택 옵션.
- **근거**: 사용자 요구. 사용자 세션에서 도는 수집기는 관리자 권한 없는 작업 스케줄러가 배포·업데이트에 유리하다.
- **트레이드오프**: 서비스 계층·경로 처리·프로세스 스캔이 OS별로 갈라져 테스트 매트릭스가 늘어난다(CI 3 OS).

### D11. Python 수집기와의 관계
- **결정**: 한동안 공존 허용. Rust가 안정화되면 Python 수집기 서비스(LaunchAgent)를 비활성화하고 Rust로 전환한다.
- **근거**: 이벤트 id가 같아 중복 실행이 안전. 상태 파일은 공유하지 않아 서로 간섭 없음.

### D12. 로그
- **결정**: `tracing` + JSON 라인 옵션, 파일 로테이션(일 1회, 7일 보관). 기본 레벨 info, `--verbose`에서 debug.
- **근거**: 운영 진단 + 시크릿 마스킹.

## 가정

- 서버 API는 현행 계약을 그대로 사용하며 변경하지 않는다.
- 수집기 실행 계정은 해당 PC의 로그인 사용자다(시스템 전역 아님).
- 대상 PC: macOS 13+, Windows 10/11(x64), Ubuntu 22.04+(glibc 2.31+) 또는 musl 정적 바이너리 실행 가능 환경.
- 서버는 HTTPS이며 사설 CA는 `--ca-file`로 지정할 수 있다.
- 조직/머신/credential 모델은 서버 기존 구조를 재사용한다.

### D13. Windows 경로·ACL 규칙
- **결정**: 스킬 경로는 정규화 후 소스 루트 prefix 검사(대소문자 무시), 예약 이름·드라이브 상대경로·정션/심볼릭 링크 거부, 최종 경로에 `canonicalize` 후 재검사.
- **근거**: Windows는 POSIX `..` 검사만으로 탈출이 가능하다. ACL 상속이 깨진 디렉터리는 쓰기 전에 오류로 보고한다.

### D14. 프로세스/세션 소스 추상화
- **결정**: 프로세스 열거는 `sysinfo` 크레이트, 파일 시스템은 `std::fs`/`tokio::fs`로 OS 공통. 소스별 파서는 순수 함수로 분리해 OS와 무관하게 테스트한다.
- **근거**: `/proc` 의존을 없애고 Windows에서도 local 소스가 동작해야 한다.

### D15. 빌드·배포 매트릭스
- **결정**: GitHub Actions(또는 로컬 스크립트)에서 OS별 네이티브 빌드. Linux만 musl 정적, macOS는 universal2, Windows는 MSVC x64.
- **근거**: 크로스 컴파일보다 네이티브 빌드가 디버깅·서명에 유리하다. 코드 서명은 후속.

## 미해결(구현 전 확정 필요)

| ID | 질문 | 기본안 |
|---|---|---|
| Q1 | git CLI 미설치 환경을 1차 지원 범위에 포함? | 미포함, `install_git`만 실패 보고 |
| Q2 | 상태 파일에 dedupe 집합을 얼마나 보관? | 소스별 최근 2,000개(event id) 링버퍼 |
| Q3 | 이벤트 배치 최대 크기/개수 | 200개 또는 1MB 중 먼저 도달 |
| Q4 | 서버 config의 `min_agent_version` 미달 시 동작 | 수집은 계속, status에 경고 표시 |
| Q5 | 스킬 인벤토리 sync 주기 | 300초 또는 변경 감지 시 |
