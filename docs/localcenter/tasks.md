# Tasks — TDD 구현 목록

각 task는 독립적으로 리뷰 가능한 최소 단위다. 모든 task는 [test-plan.md](test-plan.md)의 RED→GREEN→REFACTOR→커밋 절차를 따른다. 체크박스는 실행 시 갱신한다.

**공통 검증**: `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test --workspace`.

---

## T1. 워크스페이스·CI 골격

**Files:** `collector-rs/Cargo.toml`, `rust-toolchain.toml`, `.github/workflows/collector.yml`
**Produces:** 빈 `agentcenter-collector` 바이너리, 3 OS CI(포맷·클리피·테스트).

- [ ] 테스트: `tests/smoke.rs` — `Command::new(env!("CARGO_BIN_EXE_agentcenter-collector")).arg("--version")`가 0으로 종료하고 버전 문자열 포함.
- [ ] RED: `cargo test -p agentcenter-collector --test smoke` 실패 확인.
- [ ] GREEN: clap `--version` 구현, CI 매트릭스 추가.
- [ ] PASS: 로컬 3 OS 중 1개 + CI green 확인.
- [ ] 커밋.

## T2. 도메인 타입·이벤트 id 패리티

**Files:** `crates/ac-core/src/{event.rs,error.rs,status.rs}`
**Consumes:** 없음
**Produces:** `EventEnvelope`, `EventPayload`, `RunStatus`, `event_id(prefix, session_key, etype, status, seq, tag) -> String`.

- [ ] 테스트 `event_id_matches_python_golden`: 5개 prefix × 고정 입력 → Python 생성 골든 id.
- [ ] RED 확인(`cargo test -p ac-core`).
- [ ] GREEN: sha1+hex, 32자 절단. status enum serde snake_case, 미지 값 Unknown.
- [ ] PASS + property test(동일 입력 동일 id, tag 변경 시 id 변경).
- [ ] 커밋.

## T3. 설정 병합·검증

**Files:** `crates/ac-config/src/{lib.rs,merge.rs}`
**Produces:** `LocalConfig`, `ServerConfig`, `EffectiveConfig::merge(local, server, cli)`; 범위 클램프, 로컬 우선.

- [ ] 테스트: `local_false_wins_over_server_true`, `clamps_poll_seconds`, `invalid_unknown_fields_ignored`.
- [ ] RED 확인.
- [ ] GREEN: serde defaults + merge.
- [ ] PASS.
- [ ] 커밋.

## T4. 상태 저장(원자적·마이그레이션)

**Files:** `crates/ac-state/src/store.rs`
**Produces:** `StateStore::{load,save,with_lock}`; `SourceState` 스키마 v1.

- [ ] 테스트: `atomic_rename_keeps_previous_on_failure`, `corrupt_file_backs_up`, `future_schema_resets`, `lock_rejects_second_instance`.
- [ ] RED 확인.
- [ ] GREEN: temp+fsync+rename, `.corrupt-<ts>` 백업, `fs2` 락.
- [ ] PASS.
- [ ] 커밋.

## T5. 자격증명 저장(3 OS)

**Files:** `crates/ac-platform/src/credential.rs`
**Produces:** `CredentialStore::{save,load,delete}`; keyring 우선, 파일 폴백(Unix 0600 / Windows DPAPI).

- [ ] 테스트: `roundtrip_file_fallback_permissions`, `keyring_failure_falls_back`, `never_writes_plaintext_on_windows`.
- [ ] RED 확인(권한/암호화 검증).
- [ ] GREEN.
- [ ] PASS.
- [ ] 커밋.

## T6. HTTP 클라이언트·재시도

**Files:** `crates/ac-net/src/{client.rs,retry.rs}`
**Produces:** `ApiClient` 메서드 7종(protocol.md), `RetryPolicy`.

- [ ] wiremock 테스트: `batch_body_matches_golden`, `retries_429_with_backoff`, `does_not_retry_4xx`, `rejects_redirect`, `rejects_oversize_response`.
- [ ] RED 확인.
- [ ] GREEN: reqwest(rustls), no-redirect, timeout, 4MB cap, backoff+jitter(주입 가능한 sleep).
- [ ] PASS.
- [ ] 커밋.

## T7. 데몬 골격·supervisor·종료

**Files:** `crates/ac-daemon/src/{daemon.rs,loops.rs}`
**Produces:** `Daemon::run(cancel)`, `Supervisor::spawn(source)`, 단일 인스턴스 락, SIGTERM/Ctrl-C 우아한 종료.

- [ ] 테스트: `source_panic_is_isolated_and_restarted`(가짜 소스 panic), `graceful_shutdown_flushes_once`.
- [ ] RED 확인.
- [ ] GREEN.
- [ ] PASS.
- [ ] 커밋.

## T8. Claude 소스

**Files:** `crates/ac-sources/src/claude.rs` + 픽스처
**Produces:** `ClaudeSource` implementing `Source`; tail 스캔, tool_use/result, usage, run_step.

- [ ] 골든 테스트: `simple_session_started_and_state`, `tool_result_pair_emits_run_step`, `is_error_sets_failed`, `sidechain_ignored`, `broken_line_skipped`, `tail_window_bounds`.
- [ ] RED 확인.
- [ ] GREEN: 순수 파서 + diff.
- [ ] PASS.
- [ ] 커밋.

## T9. Codex 소스

**Files:** `crates/ac-sources/src/codex.rs` + 픽스처
**Produces:** `CodexSource`; `function_call`/`output`, call_id 매칭, 사용량.

- [ ] 골든 테스트: `call_output_pair`, `failed_output`, `attempt_increments_by_name`, `no_output_skips_step`.
- [ ] RED→GREEN→PASS→커밋.

## T10. Gemini 소스

**Files:** `crates/ac-sources/src/gemini.rs` + SQLite 픽스처
**Produces:** `GeminiSource`; 단계 상태·토큰. DB 접근은 읽기 전용.

- [ ] 테스트: `reads_tool_steps_without_verdict_skips`, `tokens_delta_only`, `db_locked_read_failure_isolated`.
- [ ] RED→GREEN→PASS→커밋.

## T11. Devin 소스

**Files:** `crates/ac-sources/src/devin.rs` + SQLite 픽스처
**Produces:** `DevinSource`; tool_calls/토큰/상태.

- [ ] 테스트: `tool_calls_count_delta`, `status_change_emits_state`, `session_disappear_ends_once`.
- [ ] RED→GREEN→PASS→커밋.

## T12. Local 소스·프로세스 스캔(3 OS)

**Files:** `crates/ac-sources/src/local.rs`, `crates/ac-platform/src/process.rs`
**Produces:** `LocalSource`; `sysinfo` 기반 프로세스/세션 요약, comm-only(원문 args 미수집).

- [ ] 테스트: `comm_only_no_args`, `session_summary_stable_across_os`(주입된 프로세스 목록), `no_process_emits_nothing`.
- [ ] RED→GREEN→PASS→커밋.

## T13. 스킬 인벤토리

**Files:** `crates/ac-skills/src/inventory.rs`
**Produces:** `scan_sources() -> SkillSyncPayload`, SHA-256 해시, `.disabled`, symlink 미추적.

- [ ] 테스트: `scans_skill_md_and_disabled`, `skips_symlink`, `hash_skips_unchanged_sync`, `unreachable_source_reported`.
- [ ] RED→GREEN→PASS→커밋.

## T14. 경로 jail(3 OS)

**Files:** `crates/ac-skills/src/pathjail.rs`
**Produces:** `resolve_skill_path(root, name, rel) -> Result<PathBuf>`.

- [ ] 테스트(unix/windows cfg): `rejects_parent_dir`, `rejects_absolute`, `rejects_drive_relative`, `rejects_unc_and_device_paths`, `rejects_reserved_names`, `rejects_symlink_and_junction`, `allows_nested_inside_root`.
- [ ] RED→GREEN→PASS→커밋.

## T15. 스킬 op 실행

**Files:** `crates/ac-skills/src/ops.rs`
**Produces:** `SkillOps::run(op) -> OpOutcome`; 6개 op, git CLI, 크기/파일 수 제한.

- [ ] 테스트: `install_git_rejects_http`, `install_git_rejects_port_22`, `install_git_rejects_ref_injection`, `upload_limits`, `set_enabled_moves_to_disabled`, `read_file_clips_512k`, `write_file_backs_up`.
- [ ] RED→GREEN→PASS→커밋.

## T16. heartbeat·status·config 루프

**Files:** `crates/ac-daemon/src/loops.rs`
**Produces:** `HeartbeatLoop`, `StatusLoop`, `ConfigLoop`(hot-reload).

- [ ] 테스트: `status_payload_shape`, `config_failure_keeps_last_good`, `source_toggle_stops_task`, `version_change_applies_without_restart`.
- [ ] RED→GREEN→PASS→커밋.

## T17. CLI·진단·서비스 설치(3 OS)

**Files:** `crates/agentcenter-collector/src/{cli.rs,main.rs}`, `crates/ac-platform/src/{service_unix.rs,service_windows.rs}`
**Produces:** `run|enroll|status|doctor|install-service|uninstall-service`; launchd/systemd/schtasks 템플릿.

- [ ] 테스트: `enroll_stores_credential`, `status_prints_sources_without_secrets`, `doctor_reports_git_missing`, `service_template_golden_per_os`.
- [ ] RED→GREEN→PASS→커밋.

## T18. E2E·패키징·전환

**Files:** `collector-rs/tests/e2e.rs`, `scripts/build-collector.sh`, `docs/localcenter/rollout.md`
**Produces:** 가짜 서버로 enroll→batch→sync→op 전체 흐름; 3 OS 릴리스 아티팩트; Python 수집기와 공존/전환 절차.

- [ ] E2E 테스트: `enroll_then_batch_then_status`, `skill_upload_then_uninstall`, `duplicate_events_are_idempotent`.
- [ ] RED→GREEN→PASS.
- [ ] 패키징 스크립트 + 체크섬, CI 아티팩트.
- [ ] 커밋.

## T19. 문서·롤아웃 점검

**Files:** `docs/localcenter/*`
**Produces:** 구현과 문서의 계약 불일치 0, 릴리스 체크리스트.

- [ ] 테스트(문서 검증): 링크 검사, FR↔task 매핑 표 확인.
- [ ] 스테이징에서 E2E 1회.
- [ ] 커밋.
