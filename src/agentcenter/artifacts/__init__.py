"""agentcenter artifact 저장소 — blob 본문 저장소 추상화.

artifact_refs(DB)는 소유권·sha256·보존 메타데이터만 들고, 실제 파일 본문은
ArtifactStore 구현체(로컬 FS 등)가 보관한다. 공개 직접 URL은 존재하지
않으며 모든 읽기는 조직 scope 검증을 거친 API 경로를 통해 이뤄진다
(07_DB_설계서 §4, 17_운영_보안_가이드 §6).
"""
