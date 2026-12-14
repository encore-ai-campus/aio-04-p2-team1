# 운영 인계 패키지 (T049)

**작성일**: 2026-12-02 | **상태**: 패키지 목록 확정 — 담당자 확인 대기
**근거**: 03 §4 "운영자에게 실행 가능한 설치·복구 절차와 대응 책임이 인계"

## 인계 목록

| 산출물 | 경로 | 담당 역할 | 확인 |
|---|---|---|---|
| 배포 Runbook | docs/ops/runbook-deploy.md | 릴리스 매니저 | ☐ |
| 백업·복원 Runbook | docs/ops/runbook-backup-restore.md | 운영 책임 | ☐ |
| 복원 리허설 실측 | docs/ops/restore-rehearsal.md | 운영 책임 | ☐ |
| 배포 검증 기록 | docs/ops/deploy-verification.md | QA 책임 | ☐ |
| 지원표 | docs/ops/support-matrix.md | 제품 책임 | ☐ |
| 지원 문의 절차 | docs/ops/support-procedure.md | 지원 책임 | ☐ |
| 파일럿 온보딩 | docs/ops/pilot-onboarding.md | 파일럿 책임자 | ☐ |
| 당번·에스컬레이션 | docs/ops/oncall-roster.md | 운영 조직 | ☐ |
| 보존·삭제 정책 | docs/ops/retention-policy.md | 법무+보안 | ☐ |
| 약관 초안 | docs/ops/terms-draft.md | 법무 | ☐ |
| 요금·한도 | docs/ops/pricing-limits.md | 사업 | ☐ |
| 미정 항목 표 | docs/ops/pending-decisions.md | 각 책임 역할 | ☐ |
| 검수 판정표 | docs/ops/test-results.md | QA 책임 | ☐ |
| TLS 선택지 | docs/ops/tls-proxy-options.md | 인프라 | ☐ |
| jobMate 이식 분석 | docs/ops/jobmate-reference.md | 개발 | ☐ |
| M1~M5 상태 | docs/ops/m1-m5-status.md | 개발 | ☐ |

## 인계 시 확인 사항

- [ ] 각 문서의 책임 역할·결정 시각·근거 섹션 존재
- [ ] 미실행·blocked 항목의 재개 조건이 명시됨
- [ ] 비밀값·개인정보가 문서에 없음
- [ ] 운영자가 runbook만으로 배포·백업·복원 절차를 수행 가능
- [ ] 미지원 표기(support-matrix)가 사용자에게 공개 가능한 수준

## 미해결 인계 조건

- oncall-roster 인명·연락처 미지정 — 운영 조직 확정 필요
- terms/pricing/retention 법무 검토 미완 — 확정 전 임의 사용 금지
- IT-023 전용 환경·UI 검수·파일럿 미실행 — G6 판정 보류 사유
