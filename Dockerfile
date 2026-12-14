# agentcenter — FastAPI + web(React) 단일 이미지
# Coolify Dockerfile 빌드팩용 (jobMate Dockerfile 패턴 이식).

# ---- Stage 0: web 프론트엔드 빌드 ----
FROM node:22-alpine AS web
WORKDIR /build
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# ---- Stage 1: Python 의존성 ----
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS py
WORKDIR /app
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock ./
# --python 고정: uv 기본값(managed python)으로 venv를 만들면 pyvenv.cfg가
# 이 스테이지 전용 인터프리터 경로를 가리켜 최종 이미지에서 깨진다.
RUN uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python3.12
# 프로젝트는 설치하지 않는다 — src를 PYTHONPATH로 직접 쓴다.

# ---- Stage 2: 런타임 ----
FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=py /opt/venv /opt/venv
COPY src ./src
COPY --from=web /build/dist ./web/dist
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH="/app/src" \
    AGENTCENTER_DB_PATH="/data/agentcenter.db" \
    AGENTCENTER_ARTIFACT_ROOT="/data/artifacts"
# Coolify persistent storage는 보통 /data — SQLite + artifact blob용
RUN mkdir -p /data && useradd -r -u 1000 app && chown -R app:app /data /app
USER app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s \
  CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/v1/health',timeout=4).status==200 else 1)" || exit 1
# --proxy-headers: Coolify(Traefik) 뒤에서는 모든 요청의 client.host가
# 프록시 IP로 찍힌다. forwarded-allow-ips='*'로 XFF를 신뢰해 접근/감사
# 로그와 IP 기반 판정이 실제 클라이언트 IP를 보게 한다.
# 단일 컨테이너 배포(Coolify) — job 디스패처 worker를 같은 컨테이너에서
# 함께 띄운다. deploy/compose.yml의 분리 worker와 동일 역할.
# bash supervisor: 둘 중 하나라도 죽으면 컨테이너를 종료해 Coolify가
# 재기동하게 하고, SIGTERM은 trap으로 두 프로세스 모두에 전달한다.
CMD ["bash", "-c", "python -m agentcenter.workers.daemon & WPID=$!; uvicorn agentcenter.api.app:app --host 0.0.0.0 --port 8080 --proxy-headers --forwarded-allow-ips '*' & UPID=$!; trap 'kill $WPID $UPID 2>/dev/null' TERM INT; wait -n $WPID $UPID; kill $WPID $UPID 2>/dev/null; wait"]
