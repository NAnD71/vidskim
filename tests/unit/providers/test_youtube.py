"""Unit & service tests for YouTube provider, subtitle parsers, heatmap spikes, and cross-platform search."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from optogram.intelligence import ranking
from optogram.paths import Paths
from optogram.providers import detect_platform, extract_youtube_id
from optogram.providers.youtube import (
    YouTubeClient,
    YouTubeError,
    _candidate_subtitle_tracks,
    _capture_ytdlp,
    extract_heatmap_spikes,
    parse_json3_subtitles,
    parse_vtt_subtitles,
)
from optogram.service import OptogramService


@pytest.mark.asyncio
async def test_metadata_capture_timeout_with_child_inheriting_output(tmp_path):
    started = tmp_path / "child-started"
    launcher = (
        "import subprocess, sys, time; from pathlib import Path; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)']); "
        "Path(sys.argv[1]).touch(); time.sleep(12)"
    )
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        await _capture_ytdlp(
            [sys.executable, "-c", launcher, str(started)],
            env=dict(os.environ), temp_dir=tmp_path, timeout=2,
        )
    assert started.exists()
    assert time.monotonic() - start < 8


@pytest.mark.asyncio
async def test_metadata_capture_reads_utf8_stdout_and_stderr(tmp_path):
    status, stdout, stderr = await _capture_ytdlp(
        [sys.executable, "-c", "import sys; print('字幕'); print('notice', file=sys.stderr)"],
        env={**os.environ, "PYTHONUTF8": "1"}, temp_dir=tmp_path, timeout=5,
    )
    assert status == 0
    assert stdout.decode("utf-8").strip() == "字幕"
    assert stderr.decode("utf-8").strip() == "notice"


@pytest.mark.asyncio
async def test_youtube_timeout_is_reported_as_structured_error(tmp_path, monkeypatch):
    async def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr("optogram.providers.youtube._capture_ytdlp", timeout)
    monkeypatch.setattr(YouTubeClient, "ytdlp_path", property(lambda self: Path(sys.executable)))
    with pytest.raises(YouTubeError) as exc:
        await YouTubeClient(Paths.resolve(tmp_path))._run_ytdlp_json([])
    assert exc.value.code == "youtube_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_comments", [False, True])
async def test_metadata_skips_stream_manifests_but_keeps_evidence(tmp_path, monkeypatch, include_comments):
    async def capture(cmd, *, env, temp_dir, timeout):
        assert cmd[cmd.index("--socket-timeout") + 1] == "6"
        assert cmd[cmd.index("--extractor-retries") + 1] == "0"
        assert "--proxy" not in cmd
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
        assert "--skip-download" in cmd and "--ignore-no-formats-error" in cmd
        extractor_args = cmd[cmd.index("--extractor-args") + 1]
        expected = "youtube:skip=hls,dash" + (";max_comments=20,20,0,0" if include_comments else "")
        assert extractor_args == expected
        assert ("--write-comments" in cmd) == include_comments
        return 0, (
            b'{"title":"Test","subtitles":{"en":[]},"chapters":[{"start_time":0,"title":"Intro"}],'
            b'"heatmap":[{"start_time":0,"end_time":10,"value":1}],"comments":[{"text":"Test comment"}]}'
        ), b""

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setattr("optogram.providers.youtube._capture_ytdlp", capture)
    monkeypatch.setattr(YouTubeClient, "ytdlp_path", property(lambda self: Path(sys.executable)))
    video = await YouTubeClient(Paths.resolve(tmp_path)).metadata("PjNtczZzSBk", "test", include_comments=include_comments)
    assert video["_yt_subtitles"] == {"en": []}
    assert video["chapters"][0]["title"] == "Intro"
    assert video["heatmap"][0]["value"] == 1
    assert bool(video["_yt_comments"]) == include_comments


@pytest.mark.asyncio
async def test_subtitle_fallback_has_shared_deadline(tmp_path, monkeypatch):
    class SlowClient:
        def __init__(self, *, timeout, follow_redirects):
            assert timeout == 6.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, *args, **kwargs):
            await asyncio.Event().wait()

    monkeypatch.setattr("optogram.providers.youtube.httpx.AsyncClient", SlowClient)
    monkeypatch.setattr("optogram.providers.youtube._SUBTITLE_TOTAL_TIMEOUT", 0.05)
    result = await asyncio.wait_for(YouTubeClient(Paths.resolve(tmp_path)).transcript(
        {"_yt_subtitles": {"en": [{"ext": "vtt", "url": "https://www.youtube.com/api/timedtext"}]}}, "test",
    ), timeout=2)
    assert result["status"] == "subtitle_fetch_failed"
    assert result["language"] == "en"
    assert "exceeded" in result["error"]


def test_detect_platform_and_extract_youtube_id():
    assert extract_youtube_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s") == "dQw4w9WgXcQ"
    assert extract_youtube_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_id("https://www.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_id("yt:dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_id("yt_dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert extract_youtube_id("BV1Ry1HzDEKM") is None

    assert detect_platform("https://youtu.be/dQw4w9WgXcQ") == "youtube"
    assert detect_platform("yt_dQw4w9WgXcQ") == "youtube"
    assert detect_platform("BV1Ry1HzDEKM") == "bilibili"
    assert detect_platform("https://b23.tv/0MHjURg") == "bilibili"
    assert detect_platform("random text") is None


def test_parse_vtt_and_json3_subtitles():
    vtt = """WEBVTT

00:00:01.000 --> 00:00:03.500
Hello <c>world</c> &amp; shaders

00:00:03.500 --> 00:00:05.000
Hello world &amp; shaders

00:00:05.000 --> 00:00:08.200
Look at the wireframe diagram
"""
    segs = parse_vtt_subtitles(vtt)
    assert len(segs) == 2
    assert segs[0] == {"from": 1.0, "to": 5.0, "content": "Hello world & shaders"}
    assert segs[1]["content"] == "Look at the wireframe diagram"

    json3 = {
        "events": [
            {"tStartMs": 1000, "dDurationMs": 2000, "segs": [{"utf8": "Chunk "}, {"utf8": "meshing"}]},
            {"tStartMs": 3000, "dDurationMs": 2500, "segs": [{"utf8": "Chunk meshing"}]},
            {"tStartMs": 6000, "dDurationMs": 2000, "segs": [{"utf8": "Binary greedy"}]},
        ]
    }
    jsegs = parse_json3_subtitles(json3)
    assert len(jsegs) == 2
    assert jsegs[0] == {"from": 1.0, "to": 5.5, "content": "Chunk meshing"}
    assert jsegs[1]["content"] == "Binary greedy"


def test_repeated_caption_does_not_fill_a_gap_in_either_format():
    vtt = "WEBVTT\n\n00:01.001 --> 00:01.100\nready\n\n00:01.099 --> 00:01.250\nready\n\n00:01.251 --> 00:01.375\nready\n\n02:00.000 --> 02:01.000\nready\n"
    json3 = {"events": [
        {"tStartMs": start, "dDurationMs": duration, "segs": [{"utf8": "ready"}]}
        for start, duration in [(1001, 99), (1099, 151), (1251, 124), (120000, 1000)]
    ]}
    expected = [(1.001, 1.250), (1.251, 1.375), (120.0, 121.0)]
    for rows in (parse_vtt_subtitles(vtt), parse_json3_subtitles(json3)):
        assert [(r["from"], r["to"]) for r in rows] == expected


def test_extract_heatmap_spikes_merges_and_ranks():
    heatmap = [
        {"start_time": 10.0, "end_time": 20.0, "value": 0.3},
        {"start_time": 100.0, "end_time": 110.0, "value": 0.85},
        {"start_time": 110.0, "end_time": 120.0, "value": 0.95},
        {"start_time": 250.0, "end_time": 260.0, "value": 0.78},
    ]
    spikes = extract_heatmap_spikes(heatmap, duration=300.0)
    assert len(spikes) == 2
    assert spikes[0]["start"] == 95
    assert spikes[0]["end"] == 128
    assert spikes[0]["intensity"] == 0.95
    assert spikes[1]["start"] == 245


def test_cross_platform_ranking_does_not_penalize_youtube_without_favorites():
    pool = [
        {
            "platform": "bilibili",
            "bvid": "BV1111111111",
            "title": "Voxel Greedy Meshing Tutorial",
            "description": "github.com/example/voxel",
            "duration_seconds": 600,
            "play_count": 50000,
            "favorites_count": 2000,
            "comment_count": 100,
            "_rrf": 0.03,
            "matched_queries": ["Voxel Greedy Meshing"],
        },
        {
            "platform": "youtube",
            "video_id": "yt_abc12345678",
            "bvid": "yt_abc12345678",
            "title": "Voxel Greedy Meshing Tutorial",
            "description": "github.com/example/voxel",
            "duration_seconds": 600,
            "play_count": 50000,
            "favorites_count": 0,
            "like_count": 0,
            "comment_count": 0,
            "_rrf": 0.015,
            "matched_queries": ["Voxel Greedy Meshing"],
        },
    ]
    stats = ranking.platform_pool_stats(pool)
    b_rrf, b_prior, b_play = stats["bilibili"]
    y_rrf, y_prior, y_play = stats["youtube"]
    bili_m = ranking.score_candidate(
        pool[0], "Voxel Greedy Meshing", "learn", "howto", b_rrf, prior_save_rate=b_prior, max_log_play=b_play
    )
    yt_m = ranking.score_candidate(
        pool[1], "Voxel Greedy Meshing", "learn", "howto", y_rrf, prior_save_rate=y_prior, max_log_play=y_play
    )
    # Both should normalize to comparable scores (~3.5-4.0) instead of YouTube dropping by -0.5 for missing favorites
    assert abs(bili_m["score"] - yt_m["score"]) < 0.05


def test_service_youtube_open_plan_and_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = Paths.resolve(tmp_path / "portable")
    svc = OptogramService(paths)

    class FakeYTClient(YouTubeClient):
        async def search_videos(self, query: str, session_id: str, *, page: int = 1, limit: int = 20, order: str | None = None):
            return [
                {
                    "platform": "youtube",
                    "video_id": "yt_dQw4w9WgXcQ",
                    "bvid": "yt_dQw4w9WgXcQ",
                    "external_id": "dQw4w9WgXcQ",
                    "title": f"{query} Deep Dive",
                    "author": "GraphicsDev",
                    "typename": "Education",
                    "duration_seconds": 620,
                    "play_count": 80000,
                    "favorites_count": 0,
                    "like_count": 0,
                    "comment_count": 0,
                    "published_at": 1750000000.0,
                    "description": "Full code on https://github.com/example/voxel",
                    "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                }
            ]

        async def metadata(self, yt_id: str, session_id: str, *, include_comments: bool = False) -> dict[str, Any]:
            return {
                "id": f"yt_{yt_id}",
                "platform": "youtube",
                "bvid": f"yt_{yt_id}",
                "external_id": yt_id,
                "aid": None,
                "cid": None,
                "page": 1,
                "page_count": 1,
                "pages_summary": [],
                "title": "Voxel Engine Deep Dive",
                "part_title": "",
                "description": "00:00 Intro\n02:00 Binary Greedy Meshing",
                "duration": 620,
                "owner": "GraphicsDev",
                "typename": "Education",
                "published_at": 1750000000.0,
                "url": f"https://www.youtube.com/watch?v={yt_id}",
                "copyright": 1,
                "stat": {"view": 80000, "like": 4200, "coin": 0, "favorite": 0, "reply": 180},
                "chapters": [{"start_time": 0, "title": "Intro"}, {"start_time": 120, "title": "Binary Greedy Meshing"}],
                "heatmap": [{"start_time": 300.0, "end_time": 320.0, "value": 0.92}],
                "_yt_subtitles": {},
                "_yt_auto_captions": {},
                "_yt_comments": [],
            }

        async def transcript(self, video: dict[str, Any], session_id: str) -> dict[str, Any]:
            return {
                "status": "public_subtitle",
                "segments": [
                    {"from": 10.0, "to": 16.0, "content": "Welcome to voxel engine architecture."},
                    {"from": 122.0, "to": 130.0, "content": "As shown on the screen here, click this checkbox and look at the benchmark chart."},
                ],
                "language": "en",
                "credential_used": False,
                "credential_may_help": False,
            }

    monkeypatch.setattr(svc, "_youtube_client", lambda sid: FakeYTClient(paths))

    search_res = asyncio.run(svc.search("Voxel Engine", session_id="ses_yt", platform="youtube", probe=1))
    assert search_res["status"] == "ok"
    assert search_res["platform"] == "youtube"
    assert search_res["results"][0]["video_id"] == "yt_dQw4w9WgXcQ"
    assert search_res["results"][0]["probe"]["transcript_status"] == "public_subtitle"

    plan_res = asyncio.run(svc.plan("https://youtu.be/dQw4w9WgXcQ", goal="check meshing diagram", session_id="ses_yt"))
    assert plan_res["video_id"] == "yt_dQw4w9WgXcQ"
    sources = {c["source"] for c in plan_res["candidates"]}
    assert "transcript" in sources
    assert "heatmap_spike" in sources


def test_youtube_subtitle_candidates_prefer_original_non_translated_tracks():
    auto_captions = {
        "zh-Hans": [
            {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?v=abc&lang=en&tlang=zh-Hans&fmt=json3"},
        ],
        "en": [
            {"ext": "json3", "url": "https://www.youtube.com/api/timedtext?v=abc&lang=en&fmt=json3"},
            {"ext": "vtt", "url": "https://www.youtube.com/api/timedtext?v=abc&lang=en&fmt=vtt"},
        ],
    }
    candidates = _candidate_subtitle_tracks({}, auto_captions, video_language="en")
    assert candidates[0][0] == "en"
    assert "tlang=" not in candidates[0][2]
    assert candidates[-1][0] == "zh-Hans"
    assert "tlang=zh-Hans" in candidates[-1][2]


def test_youtube_recency_uses_sp_filter_and_keeps_verified_items_without_timestamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = Paths.resolve(tmp_path / "portable")
    svc = OptogramService(paths)
    seen_args: list[list[str]] = []

    class CaptureYTClient(YouTubeClient):
        async def _run_ytdlp_json(self, args: list[str], *, timeout: float = 25.0) -> dict[str, Any]:
            seen_args.append(args)
            return {
                "entries": [
                    {
                        "id": "IkKm7elB3k4",
                        "title": "Voxel Greedy Meshing 2026",
                        "channel": "Dev",
                        "duration": 600,
                        "view_count": 10000,
                        "timestamp": None,
                        "upload_date": None,
                    }
                ]
            }

    monkeypatch.setattr(svc, "_youtube_client", lambda sid: CaptureYTClient(paths))
    res = asyncio.run(svc.search("voxel greedy meshing", session_id="ses_rec", platform="youtube", recency="year", probe=0))
    assert res["status"] == "ok"
    assert res["result_count"] == 1
    assert res["results"][0]["video_id"] == "yt_IkKm7elB3k4"
    assert any("sp=EgQIBRAB" in " ".join(a) for a in seen_args)
    assert not any("ytsearchdate" in " ".join(a) for a in seen_args)


def test_read_empty_transcript_includes_status_and_next_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = Paths.resolve(tmp_path / "portable")
    svc = OptogramService(paths)

    class EmptySubYTClient(YouTubeClient):
        async def metadata(self, yt_id: str, session_id: str, *, include_comments: bool = False) -> dict[str, Any]:
            return {
                "id": f"yt_{yt_id}",
                "platform": "youtube",
                "bvid": f"yt_{yt_id}",
                "external_id": yt_id,
                "aid": None,
                "cid": None,
                "page": 1,
                "page_count": 1,
                "pages_summary": [],
                "title": "No Subtitles Video",
                "part_title": "",
                "description": "",
                "duration": 180,
                "owner": "Creator",
                "typename": "Education",
                "published_at": 1750000000.0,
                "url": f"https://www.youtube.com/watch?v={yt_id}",
                "copyright": 1,
                "stat": {"view": 1000, "like": 10, "coin": 0, "favorite": 0, "reply": 0},
                "chapters": [],
                "heatmap": [],
                "_yt_subtitles": {},
                "_yt_auto_captions": {},
                "_yt_comments": [],
            }

    monkeypatch.setattr(svc, "_youtube_client", lambda sid: EmptySubYTClient(paths))
    res = asyncio.run(svc.read("yt:dQw4w9WgXcQ", kind="transcript", session_id="ses_empty"))
    assert res["returned_segments"] == 0
    assert res["transcript_status"] == "no_public_subtitle"
    assert "transcribe" in res["next_step"]
