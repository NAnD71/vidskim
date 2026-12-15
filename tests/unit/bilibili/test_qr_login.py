import pytest

from optogram.bilibili.qr_login import _create_qr_session, _make_qr_svg, _render_qr_page
from optogram.paths import Paths
from optogram.service import OptogramService


def test_qr_svg_has_viewbox_and_minimal_page_controls():
    svg = _make_qr_svg("https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1")
    assert "viewBox=" in svg
    html = _render_qr_page(svg, "tok").decode("utf-8")
    assert "optogram 扫码授权" in html
    assert "下次再说" in html
    assert "不再提醒" in html
    assert "<svg" in html


@pytest.mark.asyncio
async def test_qr_prompt_triggers_at_most_once_per_process_and_respects_dismissal(
    tmp_path, monkeypatch
):
    service = OptogramService(Paths.resolve(tmp_path))
    calls = 0

    def fake_start(_paths):
        nonlocal calls
        calls += 1
        return "http://127.0.0.1:43210/?t=tok"

    monkeypatch.setattr("optogram.bilibili.start_qr_login_background", fake_start)
    monkeypatch.setattr(service.credentials, "has_cookie", lambda: False)

    assert await service.maybe_qr_login_url() == "http://127.0.0.1:43210/?t=tok"
    assert await service.maybe_qr_login_url() is None
    assert calls == 1

    # Already configured -> never triggers
    service2 = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service2.credentials, "has_cookie", lambda: True)
    assert await service2.maybe_qr_login_url() is None
    assert calls == 1

    # "不再提醒" persisted -> never triggers on a fresh MCP process
    service3 = OptogramService(Paths.resolve(tmp_path))
    service3.credentials.set_qr_prompt_disabled(True)
    assert await service3.maybe_qr_login_url() is None
    assert calls == 1


def test_background_qr_stops_without_polling_when_page_is_never_opened(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "optogram.bilibili.qr_login._generate_qr",
        lambda _client, _headers: ("https://passport.bilibili.com/h5-app/passport/login/scan?k=1", "key1"),
    )
    poll_calls = 0

    def fail_if_polled(*args, **kwargs):
        nonlocal poll_calls
        poll_calls += 1
        raise AssertionError("Should not poll Bilibili before page is opened")

    monkeypatch.setattr("optogram.bilibili.qr_login.httpx.Client.get", fail_if_polled)

    _url, poller, outcome = _create_qr_session(
        Paths.resolve(tmp_path),
        timeout_seconds=None,
        require_heartbeat=True,
        open_grace_seconds=0.25,
        idle_shutdown_seconds=0.25,
    )
    poller.join(timeout=5)
    assert not poller.is_alive()
    assert outcome["reason"] == "unopened"
    assert outcome["qr_burned"] is True
    assert poll_calls == 0
