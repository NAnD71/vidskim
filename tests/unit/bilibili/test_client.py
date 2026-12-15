import zlib

import httpx
import pytest
from fakes import FakeCredentials

from optogram.bilibili import BiliClient, BiliError, CredentialStore, clean_text, extract_bvid
from optogram.paths import Paths


def test_bvid_and_text_helpers():
    assert extract_bvid("https://www.bilibili.com/video/BV1234567890?p=1") == "BV1234567890"
    assert extract_bvid("not a video") is None
    assert clean_text("a\x00b", 10) == "ab"


@pytest.mark.asyncio
async def test_search_videos_parses_lightweight_metadata():
    def handler(request):
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        }
                    },
                },
            )
        assert request.url.params["keyword"] == "AI"
        assert request.url.params["w_rid"]
        assert request.url.params["wts"]
        assert "cookie" not in request.headers
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "result": [
                        {
                            "bvid": "BV1234567890",
                            "aid": 42,
                            "title": "<em>AI</em> workflow",
                            "author": "UP",
                            "mid": 7,
                            "duration": "25:47",
                            "play": 123,
                            "review": 9,
                            "favorites": 8,
                            "pubdate": 100,
                            "description": "desc",
                        }
                    ]
                },
            },
        )

    client = BiliClient(FakeCredentials(), transport=httpx.MockTransport(handler))
    items = await client.search_videos("AI", "session")
    assert items[0]["bvid"] == "BV1234567890"
    assert items[0]["duration_seconds"] == 1547
    assert items[0]["title"] == "AI workflow"
    assert items[0]["play_count"] == 123


@pytest.mark.asyncio
async def test_comments_never_read_personal_credentials():
    credentials = FakeCredentials()

    def handler(request):
        assert "cookie" not in request.headers
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "replies": [
                        {
                            "rpid": 1,
                            "like": 9,
                            "rcount": 2,
                            "content": {"message": "See 12:34"},
                            "member": {"mid": "8"},
                            "replies": [],
                        }
                    ]
                },
            },
        )

    client = BiliClient(credentials, transport=httpx.MockTransport(handler))
    result = await client.comments({"aid": 42, "owner_mid": 7}, "session")
    assert result["status"] == "available"
    assert result["comments"][0]["text"] == "See 12:34"
    assert credentials.calls == []


@pytest.mark.asyncio
async def test_core_subtitle_credential_is_opt_in_and_scoped():
    credentials = FakeCredentials()
    player_calls = 0

    def handler(request):
        nonlocal player_calls
        if request.url.path == "/x/player/v2":
            player_calls += 1
            if "cookie" in request.headers:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {
                                        "lan": "zh-CN",
                                        "subtitle_url": "https://aisubtitle.hdslb.com/subtitle.json",
                                    }
                                ]
                            }
                        },
                    },
                )
            return httpx.Response(
                200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}}
            )
        if request.url.host == "aisubtitle.hdslb.com":
            return httpx.Response(
                200, json={"body": [{"from": 0, "to": 2, "content": "hello"}]}
            )
        raise AssertionError(request.url)

    client = BiliClient(credentials, transport=httpx.MockTransport(handler))
    video = {"bvid": "BV1234567890", "cid": 43}
    public = await client.transcript(video, allow_credential=False, session_id="session")
    assert public["status"] == "no_public_subtitle"
    assert credentials.calls == []

    private = await client.transcript(video, allow_credential=True, session_id="session")
    assert private["status"] == "available"
    assert private["credential_used"] is True
    assert private["segments"][0]["content"] == "hello"
    # Subtitle JSON download tries anonymous first and succeeds without sending Cookie
    assert credentials.calls == ["subtitle"]
    assert player_calls == 3


@pytest.mark.asyncio
async def test_subtitle_cooldown_and_expired_states_are_distinct_and_visible(tmp_path):
    paths = Paths.resolve(tmp_path)
    creds = CredentialStore(paths)
    creds.set_cookie("SESSDATA=test; DedeUserID=1")
    video = {"bvid": "BV1234567890", "cid": 43}

    # 1) -412 triggers cooldown and reports credential_cooldown (never no_subtitle)
    def risk_handler(request):
        if "cookie" in request.headers:
            return httpx.Response(200, json={"code": -412, "message": "risk"})
        return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

    client = BiliClient(creds, transport=httpx.MockTransport(risk_handler))
    res = await client.transcript(video, allow_credential=True, session_id="s1")
    assert res["status"] == "credential_cooldown"
    assert creds.status()["cooldown_active"] is True
    assert creds.status()["expired"] is False

    # Subsequent call during cooldown skips network and still returns credential_cooldown
    res2 = await client.transcript(video, allow_credential=True, session_id="s1")
    assert res2["status"] == "credential_cooldown"

    # 2) Reset cookie clears cooldown; -401 marks credential_expired
    creds.set_cookie("SESSDATA=fresh; DedeUserID=1")
    assert creds.status()["cooldown_active"] is False

    def expired_handler(request):
        if "cookie" in request.headers:
            return httpx.Response(200, json={"code": -401, "message": "not logged in"})
        return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

    client2 = BiliClient(creds, transport=httpx.MockTransport(expired_handler))
    res3 = await client2.transcript(video, allow_credential=True, session_id="s1")
    assert res3["status"] == "credential_expired"
    assert creds.status()["expired"] is True
    assert creds.status()["cooldown_active"] is False

    # 3) -403 (e.g. member-only forbidden) must NOT trigger global risk cooldown
    creds.set_cookie("SESSDATA=fresh2; DedeUserID=1")

    def forbidden_handler(request):
        if "cookie" in request.headers:
            return httpx.Response(200, json={"code": -403, "message": "access denied"})
        return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

    client3 = BiliClient(creds, transport=httpx.MockTransport(forbidden_handler))
    res4 = await client3.transcript(video, allow_credential=True, session_id="s1")
    assert res4["status"] == "no_subtitle"
    assert creds.status()["cooldown_active"] is False


@pytest.mark.asyncio
async def test_bilibili_danmaku_decompresses_raw_deflate_anonymously():
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?><i>'
        '<d p="12.5,1,25,16777215,1700000000,0,abc,1">重点来了</d>'
        '<d p="3.0,1,25,16777215,1700000000,0,def,2">前排</d>'
        "</i>"
    ).encode()
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    compressed = compressor.compress(xml_body) + compressor.flush()

    def handler(request):
        assert "cookie" not in request.headers
        return httpx.Response(200, content=compressed)

    creds = FakeCredentials()
    client = BiliClient(creds, transport=httpx.MockTransport(handler))
    res = await client.danmaku({"cid": 999}, session_id="ses")
    assert res["status"] == "available"
    assert res["count"] == 2
    assert res["items"][0]["time"] == 3.0
    assert res["items"][1]["text"] == "重点来了"
    assert creds.calls == []


@pytest.mark.asyncio
async def test_short_link_resolver_refuses_arbitrary_hosts(tmp_path):
    client = BiliClient(FakeCredentials())
    with pytest.raises(BiliError) as error:
        await client.resolve_bvid("https://example.com/video")
    assert error.value.code == "invalid_source"


@pytest.mark.asyncio
async def test_short_link_redirects_are_validated_hop_by_hop():
    def handler(request):
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"location": "https://www.bilibili.com/video/BV1234567890"})
        return httpx.Response(200, text="ok")

    client = BiliClient(FakeCredentials(), transport=httpx.MockTransport(handler))
    assert await client.resolve_bvid("https://b23.tv/abc") == "BV1234567890"


@pytest.mark.asyncio
async def test_metadata_populates_typename_from_tname():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": "BV1234567890",
                    "aid": 1,
                    "title": "Demo",
                    "desc": "Desc",
                    "duration": 120,
                    "tname": "绘画",
                    "tname_v2": "绘画综合",
                    "copyright": 1,
                    "owner": {"name": "UP", "mid": 7},
                    "stat": {"view": 100, "like": 10, "coin": 5, "favorite": 8, "reply": 2, "share": 1},
                    "pages": [{"cid": 99, "part": "P1", "duration": 120}],
                },
            },
        )

    client = BiliClient(FakeCredentials(), transport=httpx.MockTransport(handler))
    meta = await client.metadata("BV1234567890", 1, allow_credential=False, session_id="ses")
    assert meta["typename"] == "绘画"

    def unsafe(_request):
        return httpx.Response(302, headers={"location": "http://127.0.0.1/private"})

    client = BiliClient(FakeCredentials(), transport=httpx.MockTransport(unsafe))
    with pytest.raises(BiliError) as error:
        await client.resolve_bvid("https://b23.tv/abc")
    assert error.value.code == "unsafe_redirect"


@pytest.mark.asyncio
async def test_search_fallback_and_nav_probe_and_entitlement_boundaries(tmp_path):
    creds = CredentialStore(Paths.resolve(tmp_path))
    creds.set_cookie("SESSDATA=valid_sess; DedeUserID=99")
    creds.set_scopes({"search_fallback": True})

    seen_cookies: list[bool] = []

    def search_handler(request):
        if "/nav" in request.url.path:
            if "cookie" in request.headers:
                return httpx.Response(200, json={"code": 0, "data": {"isLogin": True, "vipStatus": 1}})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        }
                    },
                },
            )
        has_cookie = "cookie" in request.headers
        seen_cookies.append(has_cookie)
        if not has_cookie:
            # Simulate anonymous soft rate limit returning empty pool
            return httpx.Response(200, json={"code": 0, "data": {"result": []}})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "result": [
                        {
                            "bvid": "BV1FALLBACK1",
                            "aid": 101,
                            "title": "Fallback Hit",
                            "author": "UP",
                            "mid": 7,
                            "duration": "05:00",
                            "play": 1000,
                            "review": 10,
                            "favorites": 50,
                        }
                    ]
                },
            },
        )

    client = BiliClient(creds, transport=httpx.MockTransport(search_handler))
    probe = await client.probe_credential("ses")
    assert probe["logged_in"] is True and probe["vip_active"] is True

    items = await client.search_videos("test", "ses", allow_credential_fallback=True)
    assert len(items) == 1 and items[0]["bvid"] == "BV1FALLBACK1"
    # Always tries anonymous first, then falls back once to search_fallback
    assert seen_cookies == [False, True]

    # -403 entitlement denial must NOT mark expired or cooldown
    def denied_handler(_request):
        return httpx.Response(200, json={"code": -403, "message": "charging exclusive"})

    client_denied = BiliClient(creds, transport=httpx.MockTransport(denied_handler))
    with pytest.raises(BiliError) as err:
        await client_denied.metadata("BV1CHARGE123", 1, allow_credential=True, session_id="ses")
    assert err.value.code == "entitlement_required"
    assert creds.status()["expired"] is False
    assert creds.status()["cooldown_active"] is False
