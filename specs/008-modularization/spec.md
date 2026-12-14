# Feature Specification: 모듈화 리팩터링 (TDD)

**Feature Branch**: `008-modularization` | **Date**: 2026-12-04

**Input**: 모든 코드를 기능별·모듈별로 리팩터링 — 모듈 간 독립성 극대화, 간결화, 기능 완전 유지, 공통 코드는 모듈로, 좋은 디자인 패턴 활용, TDD 원칙.

## User Scenarios

- 유지보수자가 대형 파일(services/operations.py 1261, store/catalog_domain.py 1198, api/routers/observability.py 1090 등) 없이 책임 단위로 코드를 탐색·수정할 수 있다.
- 횡단 관심사(페이지네이션·멱등·에러·권한)가 단일 모듈에서 제공되어 라우터마다 복제되지 않는다.
- 프론트엔드 페이지가 presentational 컴포넌트와 도메인 로직(model/api)으로 분리되어 로직 단위 테스트가 가능하다.
- 기존 684개 테스트와 API 계약(OpenAPI)이 변경 없이 유지된다.

## Requirements

- FR-001: 기능·API·UI 동작 완전 유지 (refactor only, no behavior change).
- FR-002: 라우터는 HTTP 어댑터만 — 검증/권한/멱등/응답 직렬화 외 도메인 로직 금지.
- FR-003: 횡단 관심사는 `api/crosscutting/`(또는 동등 모듈) 단일 구현.
- FR-004: 프론트엔드 `features/<name>/{Page,api,model}` 구조 — 페이지는 렌더 조합만.
- FR-005: 분할 시 기존 테스트 유지 + 순수 로직 이동분은 단위 테스트 추가 (TDD: 이동 전 테스트 작성/확인).
- FR-006: 단계별 독립 커밋 — 각 단계에서 pytest/tsc/build 그린.

## Success Criteria

- 최대 파일 크기 유의미 감소, 모듈 책임이 1:1로 명확, 순환 의존 없음, 전체 테스트 통과.
