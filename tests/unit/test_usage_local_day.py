"""사용량 일별 경계 — UTC 저장 시각을 서버 현지 날짜로 나눈다."""

from datetime import UTC, datetime, timedelta, timezone

from agentcenter.api.routers.observability.usage import _server_local_day

KST = timezone(timedelta(hours=9))


def test_day_boundary_follows_server_timezone_not_utc():
    # 한국시간 12/8 08:59(=UTC 12/7 23:59)와 09:00(=UTC 12/8 00:00)
    assert _server_local_day("2026-12-07T23:59:59+00:00", KST) == "2026-12-08"
    assert _server_local_day("2026-12-08T00:00:00+00:00", KST) == "2026-12-08"
    # 한국시간 12/8 23:59(=UTC 12/8 14:59)는 같은 날, 자정이 지나면 다음 날
    assert _server_local_day("2026-12-08T14:59:59+00:00", KST) == "2026-12-08"
    assert _server_local_day("2026-12-08T15:00:00+00:00", KST) == "2026-12-09"


def test_utc_server_keeps_utc_date():
    assert _server_local_day("2026-12-07T23:59:59+00:00", UTC) == "2026-12-07"


def test_naive_and_z_suffix_are_treated_as_utc():
    assert _server_local_day("2026-12-07T20:00:00", KST) == "2026-12-08"
    assert _server_local_day("2026-12-07T20:00:00Z", KST) == "2026-12-08"
    assert _server_local_day("2026-12-07T20:00:00.123456+00:00", KST) == "2026-12-08"


def test_unparseable_or_empty_falls_back_without_error():
    assert _server_local_day("", KST) == ""
    assert _server_local_day(None, KST) == ""
    assert _server_local_day("2026-12-07garbage", KST) == "2026-12-07"


def test_default_uses_system_timezone():
    now = datetime.now(UTC)
    assert _server_local_day(now.isoformat()) == now.astimezone().strftime("%Y-%m-%d")
