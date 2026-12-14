"""SPA 정적 서빙 캐시 헤더 — index.html은 no-cache, 해시 assets는 기본 유지."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.store.db import Store

_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"

pytestmark = pytest.mark.skipif(not (_DIST / "index.html").is_file(), reason="web/dist not built")


def test_web_static_html_no_cache(tmp_path):
    store = Store(tmp_path / "web.db")
    try:
        app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "web.db"), store=store)
        with TestClient(app) as c:
            r = c.get("/app/")
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/html")
            assert "no-cache" in r.headers["cache-control"]
            # 304 재검증 응답에도 동일 헤더가 붙어야 한다 (content-type 없음)
            r304 = c.get("/app/", headers={"If-None-Match": r.headers["etag"]})
            assert r304.status_code == 304
            assert "no-cache" in r304.headers["cache-control"]
    finally:
        store.close()


def test_web_static_hashed_asset_is_immutable(tmp_path):
    assets = sorted((_DIST / "assets").glob("index-*.js"))
    if not assets:
        return  # dist 미빌드 환경에서는 스킵
    store = Store(tmp_path / "web.db")
    try:
        app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "web.db"), store=store)
        with TestClient(app) as c:
            r = c.get(f"/app/assets/{assets[0].name}")
            assert r.status_code == 200
            cache = r.headers.get("cache-control", "")
            assert "immutable" in cache and "max-age=31536000" in cache
    finally:
        store.close()


def test_web_static_asset_is_gzip_compressed(tmp_path):
    assets = sorted((_DIST / "assets").glob("index-*.js"))
    if not assets:
        return
    store = Store(tmp_path / "web.db")
    try:
        app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "web.db"), store=store)
        with TestClient(app) as c:
            r = c.get(f"/app/assets/{assets[0].name}", headers={"Accept-Encoding": "gzip"})
            assert r.status_code == 200
            assert r.headers.get("content-encoding") == "gzip"
            assert "Accept-Encoding" in r.headers.get("vary", "")
    finally:
        store.close()


def test_web_static_font_content_type(tmp_path):
    fonts = sorted((_DIST / "assets").glob("*.woff2"))
    if not fonts:
        return
    store = Store(tmp_path / "web.db")
    try:
        app = create_app(settings=Settings(mode="debug", db_path=tmp_path / "web.db"), store=store)
        with TestClient(app) as c:
            r = c.get(f"/app/assets/{fonts[0].name}")
            assert r.status_code == 200
            assert r.headers["content-type"] == "font/woff2"
    finally:
        store.close()
