import pytest
from fakes import FakeClient

from optogram.paths import Paths
from optogram.service import OptogramService


@pytest.mark.asyncio
async def test_public_video_cache_reuses_content_across_sessions_while_isolating_notes(
    tmp_path, monkeypatch
):
    service = OptogramService(Paths.resolve(tmp_path))
    metadata_calls = 0

    class CountingClient(FakeClient):
        async def metadata(self, bvid, page, allow_credential, session_id):
            nonlocal metadata_calls
            metadata_calls += 1
            return await super().metadata(bvid, page, allow_credential, session_id)

    monkeypatch.setattr(service, "_client", lambda session_id: CountingClient())

    first = await service.open("BV1234567890", session_id="ses_a")
    assert first["public_cache_hit"] is False
    assert metadata_calls == 1
    service.finish(first["video_id"], "private summary A", session_id="ses_a")

    # Second session reuses public metadata + segments without re-fetching metadata
    second = await service.open("BV1234567890", session_id="ses_b")
    assert second["public_cache_hit"] is True
    assert metadata_calls == 1
    # Session notes remain strictly isolated
    followup_b = service.ask(second["video_id"], "parameter", session_id="ses_b")
    assert followup_b.get("cached_summary") is None
    assert "parameter demo" in followup_b["transcript_matches"]


@pytest.mark.asyncio
async def test_auto_subtitle_uses_credential_only_for_subtitles_not_metadata_or_comments(
    tmp_path, monkeypatch
):
    service = OptogramService(Paths.resolve(tmp_path))
    fake = FakeClient()
    monkeypatch.setattr(service, "_client", lambda session_id: fake)
    monkeypatch.setattr(service.credentials, "auto_subtitle_enabled", lambda: True)

    opened = await service.open("BV1234567890", session_id="ses_auto_sub")
    # metadata remains anonymous (False), transcript gets opt-in subtitle retry (True)
    assert fake.credential_flags == [False, True]
    assert opened["comments"]["credential_escalation_allowed"] is False


@pytest.mark.asyncio
async def test_cooldown_does_not_pollute_public_cache_and_auto_subtitle_is_cached(
    tmp_path, monkeypatch
):
    service = OptogramService(Paths.resolve(tmp_path))
    transcript_calls = 0

    class CooldownThenOkClient(FakeClient):
        async def transcript(self, video, allow_credential, session_id):
            nonlocal transcript_calls
            transcript_calls += 1
            if transcript_calls == 1:
                return {"status": "credential_cooldown", "segments": [], "credential_used": False}
            return {
                "status": "available",
                "segments": [{"from": 0.0, "to": 2.0, "content": "cached public subtitle"}],
                "language": "zh",
                "credential_used": True,
            }

    monkeypatch.setattr(service, "_client", lambda session_id: CooldownThenOkClient())
    monkeypatch.setattr(service.credentials, "auto_subtitle_enabled", lambda: True)

    first = await service.open("BV1234567890", session_id="ses_1")
    assert first["transcript"]["status"] == "credential_cooldown"
    # Transient cooldown must NOT be written into public_videos
    assert service.store.get_public_video("BV1234567890_p1") is None

    # After cooldown lifts, public video subtitle fetched via auto_subtitle IS cached
    second = await service.open("BV1234567890", session_id="ses_2")
    assert second["transcript"]["status"] == "available"
    assert transcript_calls == 2

    # Third session hits public cache directly without calling transcript/cookie again
    third = await service.open("BV1234567890", session_id="ses_3")
    assert third["public_cache_hit"] is True
    assert third["transcript"]["status"] == "available"
    assert transcript_calls == 2


@pytest.mark.asyncio
async def test_multi_page_cooldown_retry_preserves_page_number(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    transcript_calls = 0

    class MultiPageClient(FakeClient):
        async def metadata(self, bvid, page, allow_credential, session_id):
            data = await super().metadata(bvid, page, allow_credential, session_id)
            data["id"] = f"{bvid}_p{page}"
            data["page"] = page
            data["cid"] = 40 + page
            data["url"] = f"https://www.bilibili.com/video/{bvid}?p={page}"
            return data

        async def transcript(self, video, allow_credential, session_id):
            nonlocal transcript_calls
            transcript_calls += 1
            if transcript_calls == 1:
                return {"status": "credential_cooldown", "segments": [], "credential_used": False}
            return {
                "status": "available",
                "segments": [{"from": 0.0, "to": 3.0, "content": f"page {video['page']} subtitle"}],
                "language": "zh",
                "credential_used": True,
            }

    monkeypatch.setattr(service, "_client", lambda session_id: MultiPageClient())
    monkeypatch.setattr(service.credentials, "auto_subtitle_enabled", lambda: True)

    opened = await service.open("BV1234567890", page=2, session_id="ses_p2")
    assert opened["video_id"] == "BV1234567890_p2"
    assert opened["transcript"]["status"] == "credential_cooldown"

    # Once cooldown is no longer active, _resolve_or_open retries P2 (not P1)
    resolved, err = await service._resolve_or_open("ses_p2", "BV1234567890_p2")
    assert err is None
    assert resolved["id"] == "BV1234567890_p2"
    assert resolved["page"] == 2
    assert resolved["transcript_status"] == "available"



@pytest.mark.asyncio
async def test_member_exclusive_video_never_writes_public_cache_and_empty_search_warns(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))

    class PrivateAndEmptyClient(FakeClient):
        async def metadata(self, bvid, page, allow_credential, session_id):
            data = await super().metadata(bvid, page, allow_credential, session_id)
            data["is_member_exclusive"] = True
            return data

        async def search_videos(self, query, session_id, page=1, limit=20, order=None, allow_credential_fallback=False):
            return []

    monkeypatch.setattr(service, "_client", lambda sid: PrivateAndEmptyClient())
    await service.open("BV1234567890", session_id="ses_priv")
    # Member-exclusive video MUST NOT leak into cross-session public_videos
    assert service.store.get_public_video("BV1234567890_p1") is None

    empty_search = await service.search("rate limited query", session_id="ses_priv")
    assert empty_search["status"] == "empty_or_rate_limited"
    assert empty_search["complete"] is False
    assert "warning" in empty_search


@pytest.mark.asyncio
async def test_expired_credential_triggers_qr_relogin_once_and_rearms_after_refresh(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    qr_calls: list[int] = []

    def fake_start_qr(_paths):
        qr_calls.append(1)
        return f"http://127.0.0.1:9999/qr-{len(qr_calls)}"

    monkeypatch.setattr("optogram.bilibili.start_qr_login_background", fake_start_qr)

    # Valid cookie: no QR prompt
    service.credentials.set_cookie("SESSDATA=valid1; DedeUserID=7")
    service.credentials.set_scopes({"media_hd": True})
    assert await service.maybe_qr_login_url() is None

    # Cookie expires mid-session: triggers QR re-login exactly once
    service.credentials.mark_expired()
    assert await service.maybe_qr_login_url() == "http://127.0.0.1:9999/qr-1"
    assert await service.maybe_qr_login_url() is None

    # User re-scans QR (set_cookie preserves scopes & clears expired): re-arms prompt for future expiry
    service.credentials.set_cookie("SESSDATA=valid2; DedeUserID=7")
    assert service.credentials.scope_enabled("media_hd") is True
    assert await service.maybe_qr_login_url() is None

    service.credentials.mark_expired()
    assert await service.maybe_qr_login_url() == "http://127.0.0.1:9999/qr-2"


@pytest.mark.asyncio
async def test_search_probes_stay_strictly_anonymous_even_with_all_scopes_enabled(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    service.credentials.set_cookie("SESSDATA=valid; DedeUserID=7")
    service.credentials.set_scopes(
        {"subtitle": True, "member_media": True, "comments": True, "media_hd": True, "search_fallback": True}
    )

    observed: list[tuple[str, bool]] = []

    class RecordingClient(FakeClient):
        async def search_videos(self, query, session_id, page=1, limit=20, order=None, allow_credential_fallback=False):
            return [
                {
                    "bvid": "BV1234567890",
                    "aid": 1,
                    "title": "Blender normal map baking guide",
                    "author": "UP",
                    "author_mid": 7,
                    "typename": "计算机技术",
                    "duration_seconds": 300,
                    "play_count": 50000,
                    "comment_count": 100,
                    "favorites_count": 2500,
                    "published_at": 1700000000,
                    "description": "normal map guide",
                    "tags": "blender",
                    "url": "https://www.bilibili.com/video/BV1234567890",
                }
            ]

        async def metadata(self, bvid, page, allow_credential, session_id):
            observed.append(("metadata", allow_credential))
            return await super().metadata(bvid, page, allow_credential, session_id)

        async def transcript(self, video, allow_credential, session_id):
            observed.append(("transcript", allow_credential))
            return await super().transcript(video, allow_credential, session_id)

        async def comments(self, video, session_id, limit=60, allow_credential=False):
            observed.append(("comments", allow_credential))
            return await super().comments(video, session_id)

    monkeypatch.setattr(service, "_client", lambda sid: RecordingClient())
    res = await service.search("Blender normal map", session_id="ses_probe_anon", probe=1)
    assert res["status"] == "ok"
    assert observed, "expected search probe to call metadata/transcript/comments"
    assert all(flag is False for _, flag in observed), f"search probe leaked credentials: {observed}"

