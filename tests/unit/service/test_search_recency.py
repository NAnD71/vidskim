from __future__ import annotations

import time
from pathlib import Path

import pytest
from fakes import FakeClient

from optogram.paths import Paths
from optogram.service import OptogramService
from optogram.service.formatting import format_published_date


class RecencyFakeClient(FakeClient):
    def __init__(self, now: float):
        super().__init__()
        self.now = now
        self.orders_seen: list[str | None] = []

    async def search_videos(self, query, session_id, page=1, limit=20, order=None):
        self.orders_seen.append(order)
        return [
            {
                "bvid": "BV1FRESH1111",
                "aid": 1,
                "title": f"{query} 2026 深度实测",
                "author": "新鲜UP",
                "author_mid": "10",
                "typename": "科技",
                "duration_seconds": 600,
                "play_count": 50000,
                "comment_count": 200,
                "favorites_count": 4000,
                "published_at": int(self.now - 3 * 86400),
                "description": "完整评测",
                "tags": "",
                "url": "https://www.bilibili.com/video/BV1FRESH1111",
            },
            {
                "bvid": "BV1OLD222222",
                "aid": 2,
                "title": f"{query} 经典教程",
                "author": "经典UP",
                "author_mid": "20",
                "typename": "科技",
                "duration_seconds": 900,
                "play_count": 500000,
                "comment_count": 2000,
                "favorites_count": 60000,
                "published_at": int(self.now - 400 * 86400),
                "description": "经典内容",
                "tags": "",
                "url": "https://www.bilibili.com/video/BV1OLD222222",
            },
        ]


def test_format_published_date():
    assert format_published_date(1773576000) == "2026-03-15"
    assert format_published_date(None) is None
    assert format_published_date(0) is None
    assert format_published_date("invalid") is None


@pytest.mark.asyncio
async def test_rrf_counts_each_video_once_per_retrieval_list(service, monkeypatch):
    class Duplicates(RecencyFakeClient):
        async def search_videos(self, query, session_id, page=1, limit=20, order=None):
            a, b = await super().search_videos(query, session_id, page, limit, order)
            return [a, a, b] if order is None else [b, a]

    monkeypatch.setattr(service, "_client", lambda _: Duplicates(time.time()))
    pool, errors = await service._recall_search_pool("s", "q", page=1, related_queries=None, min_duration=None, max_duration=None)
    assert not errors and len(pool) == 2
    assert [x["_rrf"] for x in pool] == pytest.approx([1 / 61 + 1 / 62] * 2)


@pytest.mark.asyncio
async def test_explicit_recency_adds_pubdate_channel_and_filters_stale_videos(tmp_path: Path):
    now = time.time()
    svc = OptogramService(Paths.resolve(tmp_path))
    client = RecencyFakeClient(now)
    svc._client = lambda _sid: client  # type: ignore[method-assign]

    # Default recency="any": keeps both videos, exposes published date, does NOT invoke pubdate channel
    any_res = await svc.search("Claude Code 教程", probe=0)
    assert "pubdate" not in client.orders_seen
    assert "recency" not in any_res
    assert {r["bvid"] for r in any_res["results"]} == {"BV1FRESH1111", "BV1OLD222222"}
    assert all("published" in r and len(r["published"]) == 10 for r in any_res["results"])

    # Explicit recency="month": adds pubdate channel and filters out 400-day-old video
    client.orders_seen.clear()
    fresh_res = await svc.search("Claude Code 教程", probe=0, recency="month")
    assert "pubdate" in client.orders_seen
    assert fresh_res["recency"] == "month"
    assert [r["bvid"] for r in fresh_res["results"]] == ["BV1FRESH1111"]
