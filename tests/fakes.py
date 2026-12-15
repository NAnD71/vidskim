"""Shared test doubles and seed helpers for unit and integration tests."""

from __future__ import annotations

import asyncio
from typing import Any

from optogram.store import Store


class FakeCredentials:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def cookie_header(self, purpose: str) -> str:
        self.calls.append(purpose)
        return "SESSDATA=secret; DedeUserID=7"


class FakeClient:
    def __init__(self) -> None:
        self.credential_flags: list[bool] = []

    async def resolve_bvid(self, source: str) -> str:
        return "BV1234567890"

    async def metadata(
        self, bvid: str, page: int, allow_credential: bool, session_id: str
    ) -> dict[str, Any]:
        self.credential_flags.append(allow_credential)
        return {
            "id": f"{bvid}_p{page}",
            "bvid": bvid,
            "aid": 42,
            "cid": 43,
            "page": page,
            "page_count": 1,
            "title": "Lecture",
            "part_title": "Part 1",
            "description": "Description",
            "duration": 30,
            "owner": "UP",
            "owner_mid": 7,
            "url": f"https://www.bilibili.com/video/{bvid}?p={page}",
            "metadata_credential_used": False,
        }

    async def transcript(
        self, video: dict[str, Any], allow_credential: bool, session_id: str
    ) -> dict[str, Any]:
        self.credential_flags.append(allow_credential)
        return {
            "status": "available",
            "language": "zh",
            "segments": [
                {"from": 0, "to": 5, "content": "introduction"},
                {"from": 10, "to": 15, "content": "parameter demo"},
            ],
            "credential_used": False,
            "credential_may_help": False,
        }

    async def comments(self, video: dict[str, Any], session_id: str) -> dict[str, Any]:
        return {
            "status": "available",
            "comments": [
                {
                    "id": "1",
                    "parent_id": None,
                    "like_count": 3,
                    "is_pinned": True,
                    "is_up": False,
                    "created_at": 1,
                    "text": "Important at 00:10",
                    "reply_count": 1,
                }
            ],
            "message": "",
        }

    async def danmaku(self, video: dict[str, Any], session_id: str) -> dict[str, Any]:
        return {"status": "available", "items": [], "count": 0, "message": ""}


class FakeService:
    def __init__(self, store: Store | None = None) -> None:
        self.store = store
        self.kinds: list[str | None] = []
        self.active = 0
        self.max_active = 0

    async def read(self, video_id: str, **kwargs: Any) -> dict[str, Any]:
        self.kinds.append(kwargs.get("kind"))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        if video_id == "timeout":
            raise TimeoutError("slow")
        if video_id == "failure":
            return {"error": "failed_video", "frames": []}
        return {"ok": True, "report": "evidence", "frames": []}

    async def open(self, source: str, session_id: str) -> dict[str, Any]:
        video = {
            "id": source,
            "bvid": source,
            "aid": 42,
            "cid": 43,
            "page": 1,
            "title": source,
            "url": f"https://www.bilibili.com/video/{source}",
        }
        assert self.store is not None
        self.store.save_video(session_id, video, "available")
        return {"video_id": source}


def populate_video(store: Store, session_id: str) -> str:
    store.touch_session(session_id)
    video = {
        "id": "BV1234567890_p1",
        "bvid": "BV1234567890",
        "aid": 42,
        "cid": 43,
        "page": 1,
        "title": "Test",
        "url": "https://www.bilibili.com/video/BV1234567890?p=1",
    }
    store.save_video(session_id, video, "available")
    store.replace_segments(
        session_id,
        video["id"],
        [
            {"from": 0, "to": 2, "content": "introduction"},
            {"from": 10, "to": 12, "content": "important parameter"},
        ],
    )
    store.replace_comments(
        session_id,
        video["id"],
        [
            {
                "id": "1",
                "parent_id": None,
                "like_count": 5,
                "is_pinned": True,
                "is_up": True,
                "created_at": 1,
                "text": "Correction at 00:10",
                "reply_count": 2,
            }
        ],
    )
    store.finish(session_id, video["id"], "summary", "video facts", "comment corrections")
    return video["id"]
