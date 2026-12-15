import pytest
from fakes import FakeClient

from optogram.paths import Paths
from optogram.service import OptogramService, parse_time


@pytest.mark.asyncio
async def test_open_defaults_to_anonymous_and_supports_cached_followup(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    fake = FakeClient()
    monkeypatch.setattr(service, "_client", lambda session_id: fake)
    opened = await service.open("BV1234567890", session_id="session")
    assert fake.credential_flags == [False, False]
    assert opened["comments"]["credential_escalation_allowed"] is False
    assert opened["comment_planning_preview"]["candidate_timestamps"] == ["00:10"]

    video_id = opened["video_id"]
    assert opened["title"] == "Lecture"
    targeted = await service.read(video_id, "session", kind="transcript", start="00:06", end="00:20")
    assert "parameter demo" in targeted["text"]
    assert "items" not in targeted
    assert targeted["coverage"]["duration_seconds"] > 0

    detailed_targeted = await service.read(
        video_id, "session", kind="transcript", start="00:06", end="00:20", detail=True
    )
    assert detailed_targeted["items"][0]["text"] == "parameter demo"

    missing_window = await service.read(video_id, "session", kind="visual")
    assert missing_window["error"] == "targeted_window_required"

    assessment = service.assess(
        video_id,
        {"sufficient": True, "gaps": ["chapter 2"], "next_cheapest_action": "transcript"},
        "session",
    )
    assert assessment["assessment"]["sufficient"] is False
    service.finish(video_id, "video facts", "session", comment_review="comment correction")
    followup = service.ask(video_id, "parameter", "session")
    assert followup["cached_summary"]["summary"] == "video facts"
    assert "parameter demo" in followup["transcript_matches"]

    # Natural-language Chinese question should match via CJK bigrams with neighbor context
    service.store.replace_segments(
        "session",
        video_id,
        [
            {"from": 10.0, "to": 15.0, "content": "点击选择重叠，切到面模式检查UV重叠区域"},
            {"from": 20.0, "to": 25.0, "content": "最后保存工程文件"},
        ],
    )
    zh_followup = service.ask(video_id, "UV重叠怎么排查和解决", "session")
    assert "UV重叠" in zh_followup["transcript_matches"]
    # Neighbor segment included so cross-sentence arguments are not cut in half
    assert "保存工程文件" in zh_followup["transcript_matches"]


def test_time_parser():
    assert parse_time("01:02") == 62
    assert parse_time("01:02:03") == 3723
    assert parse_time(None) is None



@pytest.mark.asyncio
async def test_service_plan_falls_back_to_danmaku_and_chapters_without_subtitles(
    tmp_path, monkeypatch
):
    service = OptogramService(Paths.resolve(tmp_path))
    session_id = "ses_plan"
    service.store.touch_session(session_id)
    service.store.save_video(
        session_id,
        {
            "id": "BV1234567890_p1",
            "bvid": "BV1234567890",
            "aid": 1,
            "cid": 2,
            "page": 1,
            "title": "Test Long Video",
            "description": "01:30 环境安装与报错排查\n05:00 总结",
            "duration": 600,
            "url": "https://www.bilibili.com/video/BV1234567890?p=1",
        },
        transcript_status="no_public_subtitle",
    )

    class DmClient(FakeClient):
        async def danmaku(self, video, sid):
            return {
                "status": "available",
                "count": 6,
                "items": [
                    {"time": 241.0, "text": "高能重点记笔记"},
                    {"time": 243.0, "text": "暂停截图看报错"},
                    {"time": 245.0, "text": "这里核心原理"},
                    {"time": 248.0, "text": "干货"},
                    {"time": 250.0, "text": "太强了"},
                    {"time": 10.0, "text": "打卡"},
                ],
            }

    monkeypatch.setattr(service, "_client", lambda sid: DmClient())
    result = await service.plan("BV1234567890_p1", goal="看报错排查和核心原理", session_id=session_id)
    assert result["has_subtitles"] is False
    assert result["danmaku"]["status"] == "available"
    assert result["danmaku_spike_count"] >= 1
    assert any(c["source"] == "danmaku_spike" for c in result["candidates"])
    assert any(c["source"] == "chapter_or_comment" for c in result["candidates"])
    assert "token_usage" not in result
    assert result["evidence_tokens_est"] > 0

    detailed_plan = await service.plan(
        "BV1234567890_p1", goal="看报错排查和核心原理", session_id=session_id, detail=True
    )
    assert detailed_plan["token_usage"]["engine_model"]["status"] == "not_called"


@pytest.mark.asyncio
async def test_plan_and_read_auto_open_bare_bvid(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))

    class AutoOpenClient(FakeClient):
        async def transcript(self, video, allow_credential, session_id):
            return {
                "status": "available",
                "language": "zh-CN",
                "segments": [{"from": 60.0, "to": 66.0, "content": "点击按钮这里报错了"}],
                "credential_used": False,
                "credential_may_help": False,
            }

        async def comments(self, video, session_id):
            return {
                "status": "available",
                "comments": [
                    {
                        "id": "c1",
                        "parent_id": None,
                        "like_count": 50,
                        "is_pinned": True,
                        "is_up": True,
                        "created_at": 1,
                        "text": "省流：01:00 看报错",
                        "reply_count": 0,
                    }
                ],
                "message": "",
            }

    monkeypatch.setattr(service, "_client", lambda sid: AutoOpenClient())
    plan = await service.plan("BV1234567890", goal="看报错", session_id="ses_auto")
    assert plan["video_id"] == "BV1234567890_p1"
    assert plan["overall_visual_need"] == "REQUIRED"

    comments = await service.read("BV1234567890", kind="comments", session_id="ses_auto")
    assert "省流：01:00 看报错" in comments["text"]
    assert "items" not in comments

    detailed_comments = await service.read("BV1234567890", kind="comments", session_id="ses_auto", detail=True)
    assert detailed_comments["items"][0]["text"] == "省流：01:00 看报错"


@pytest.mark.asyncio
async def test_long_video_chunk_catalog_evidence_store_comment_gap_and_no_refetch(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    comment_fetches = 0

    class LongVideoClient(FakeClient):
        async def metadata(self, bvid, page, allow_credential, session_id):
            data = await super().metadata(bvid, page, allow_credential, session_id)
            data["duration"] = 700
            data["stat"] = {"view": 50000, "like": 2000, "coin": 800, "favorite": 1500, "reply": 840}
            return data

        async def transcript(self, video, allow_credential, session_id):
            segs = [
                {"from": float(i * 10), "to": float(i * 10 + 9), "content": f"第{i}段讲解内容，核心观点在{i * 10}秒"}
                for i in range(70)
            ]
            segs[-1]["content"] = "片尾最终结论：永远不要只看前三分钟就概括全文"
            return {
                "status": "available",
                "language": "zh-CN",
                "segments": segs,
                "credential_used": False,
                "credential_may_help": False,
            }

        async def comments(self, video, session_id):
            nonlocal comment_fetches
            comment_fetches += 1
            return await super().comments(video, session_id)

    monkeypatch.setattr(service, "_client", lambda sid: LongVideoClient())

    opened1 = await service.open("BV1234567890", session_id="ses_long")
    assert comment_fetches == 1
    assert opened1["comments"]["total_comments"] == 840

    # Re-opening in the same session reuses cached comments without hitting the comment API again
    await service.open("BV1234567890", session_id="ses_long")
    assert comment_fetches == 1

    # Comment read discloses sample gap honestly (1 indexed vs 840 total)
    comm = await service.read("BV1234567890", kind="comments", session_id="ses_long")
    assert comm["total_comments"] == 840
    assert "sample_warning" in comm

    # Transcript read exposes TextTiling semantic chapters & allows reading the last chapter directly
    tr_chunk0 = await service.read("BV1234567890", kind="transcript", chunk=0, session_id="ses_long")
    assert len(tr_chunk0["chunks"]) >= 2
    assert tr_chunk0["chunks"][0]["boundary_source"] == "texttiling"
    assert tr_chunk0["chunks"][1]["start"] < tr_chunk0["chunks"][0]["end"]  # 15s boundary overlap
    last_idx = tr_chunk0["chunks"][-1]["chunk"]
    tr_last = await service.read("BV1234567890", kind="transcript", chunk=last_idx, session_id="ses_long")
    assert "片尾最终结论" in tr_last["text"]

    # Unified evidence store: persisted visual OCR / windowed ASR retrieved by optogram_ask with evidence_id
    ev_id = service.store.add_evidence(
        "ses_long",
        opened1["video_id"],
        "visual_ocr",
        "Blender Bake Ray Distance = 0.05m",
        start_seconds=120.0,
        end_seconds=140.0,
    )
    assert ev_id == "ev_ocr_1"
    ask_ocr = service.ask("BV1234567890", "Ray Distance 参数是多少", session_id="ses_long")
    assert any(ev["evidence_id"] == "ev_ocr_1" for ev in ask_ocr["evidence_matches"])

    # Time-word routing ("片尾") retrieves ending conclusion even when transcript doesn't contain "片尾"
    ask_end = service.ask("BV1234567890", "片尾结论是什么", session_id="ses_long")
    assert "片尾最终结论" in ask_end["transcript_matches"]

    # Pure time-word query whose literal words never appear in the ending transcript still returns the ending
    service.store.replace_segments(
        "ses_long",
        opened1["video_id"],
        [
            {"from": float(i * 10), "to": float(i * 10 + 9), "content": f"普通内容第{i}句"}
            for i in range(69)
        ]
        + [{"from": 690.0, "to": 699.0, "content": "拜拜大家下次见"}],
    )
    ask_end_pure = service.ask("BV1234567890", "片尾说了啥", session_id="ses_long")
    assert "拜拜大家下次见" in ask_end_pure["transcript_matches"]

    # Query-mode transcript read must not inflate coverage_pct to ~95% from two scattered hits
    service.store.replace_segments(
        "ses_long",
        opened1["video_id"],
        [
            {"from": 10.0, "to": 15.0, "content": "特殊锚点A"},
            *[
                {"from": float(20 + i * 10), "to": float(29 + i * 10), "content": f"中间无关段落{i}"}
                for i in range(65)
            ],
            {"from": 680.0, "to": 690.0, "content": "特殊锚点A"},
        ],
    )
    q_read = await service.read("BV1234567890", kind="transcript", query="特殊锚点A", session_id="ses_long")
    assert q_read["coverage"]["mode"] == "query"
    assert q_read["coverage"]["coverage_pct"] < 30.0

    # Multi-video evidences in the same session must not overwrite each other's ev_ocr_1, and fork_session must copy them
    ev_other = service.store.add_evidence(
        "ses_long",
        "BV1OTHER9999_p1",
        "visual_ocr",
        "Second video OCR text",
        start_seconds=5.0,
        end_seconds=15.0,
    )
    assert ev_other == "ev_ocr_1"
    ev_first_again = service.store.search_evidences("ses_long", opened1["video_id"], query="Ray Distance")
    assert any("Ray Distance" in ev["text"] for ev in ev_first_again)

    service.store.fork_session("ses_long", "ses_long_fork")
    forked_evs = service.store.search_evidences("ses_long_fork", opened1["video_id"], query="Ray Distance")
    assert any(ev["evidence_id"] == "ev_ocr_1" and "Ray Distance" in ev["text"] for ev in forked_evs)

    # format_compact_transcript must handle raw Whisper from/content dicts (used when persisting asr_window/asr_full)
    from optogram.service.formatting import format_compact_transcript

    asr_compact = format_compact_transcript(
        [{"from": 120.0, "to": 125.0, "content": "局部转写验证文本"}]
    )
    assert "[02:00]" in asr_compact and "局部转写验证文本" in asr_compact

    # Unified timeline Video IR slice aligns speech + persisted evidences + comment anchors
    tl = await service.read("BV1234567890", kind="timeline", start=110, end=150, session_id="ses_long")
    assert tl["kind"] == "timeline"
    assert any(ev["evidence_id"] == "ev_ocr_1" for ev in tl["evidences"])
    assert tl["window"] == [110.0, 150.0]



@pytest.mark.asyncio
async def test_service_subtitle_ocr_persists_evidence_and_is_searchable(tmp_path, monkeypatch):
    service = OptogramService(Paths.resolve(tmp_path))
    monkeypatch.setattr(service, "_client", lambda sid: FakeClient())
    opened = await service.open("BV1234567890", session_id="ses_subocr")

    async def fake_scan(self, url, start, end, *, video_duration=0.0, sample_fps=0.5, roi_bottom_ratio=0.25):
        return {
            "ok": True,
            "error": None,
            "kind": "subtitle_ocr",
            "window": [start, end],
            "section_download": True,
            "frames_sampled": 10,
            "frames_ocr_executed": 3,
            "frames_skipped_unchanged": 7,
            "gate_method": "dhash",
            "segments": [
                {"from": 12.0, "to": 16.0, "content": "点击导出按钮保存最终渲染结果"},
            ],
            "segments_found": 1,
            "elapsed_seconds": 0.4,
            "credential_used": False,
        }

    monkeypatch.setattr("optogram.service.WatchRunner.scan_hard_subtitles", fake_scan)
    res = await service.read(opened["video_id"], "ses_subocr", kind="subtitle_ocr", start="00:10", end="00:30")
    assert res["ok"] is True
    assert res["evidence_id"].startswith("ev_")
    assert "导出按钮" in res["text"]
    assert "items" not in res

    ask_res = service.ask(opened["video_id"], "导出按钮", session_id="ses_subocr")
    assert any(ev["evidence_id"] == res["evidence_id"] for ev in ask_res["evidence_matches"])







