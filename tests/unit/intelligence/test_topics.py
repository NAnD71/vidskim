from __future__ import annotations

from optogram.intelligence.topics import (
    build_fts_match_query,
    build_topic_chapters,
    fts_tokenize,
    parse_time_query,
)


def test_structured_time_query_parser():
    # Explicit MM:SS
    assert parse_time_query("12:30 那个按钮是什么", 1200) == (705.0, 825.0)
    # Relative minute spans
    assert parse_time_query("最后3分钟说了什么", 600) == (420.0, 600.0)
    assert parse_time_query("first 2 minutes intro", 600) == (0.0, 120.0)
    # Chinese & English minute mentions
    assert parse_time_query("第5分钟的公式", 600) == (255.0, 375.0)
    assert parse_time_query("what happened at 5 minutes", 600) == (255.0, 375.0)
    assert parse_time_query("around minute 8", 600) == (435.0, 555.0)
    # Positional fallback
    assert parse_time_query("片尾结论", 600) == (390.0, 600.0)
    assert parse_time_query("开头怎么引入的", 600) == (0.0, 210.0)


def test_description_chapters_take_priority_over_texttiling():
    desc = "00:00 简介与背景\n02:30 模型架构\n06:00 实验对比与总结"
    segs = [
        {"from": float(i * 15), "to": float(i * 15 + 14), "content": f"第{i}段讲解内容"}
        for i in range(32)
    ]
    chapters = build_topic_chapters(segs, description=desc, duration=480.0)
    assert len(chapters) == 3
    assert all(ch["boundary_source"] == "description" for ch in chapters)
    assert chapters[0]["title"] == "简介与背景"
    assert chapters[1]["title"] == "模型架构"
    assert chapters[1]["start"] == 135  # 150s - 15s overlap
    assert chapters[2]["title"] == "实验对比与总结"


def test_texttiling_splits_at_topic_shift_and_extracts_keywords():
    segs = []
    # Topic 1: 0s..210s Blender normal baking
    for i in range(21):
        segs.append(
            {
                "from": float(i * 10),
                "to": float(i * 10 + 9),
                "content": "Blender 法线贴图烘焙 射线距离 笼体 穿模 黑边 解决技巧",
            }
        )
    # Topic 2: 210s..450s CUDA faster-whisper quantization
    for i in range(21, 45):
        segs.append(
            {
                "from": float(i * 10),
                "to": float(i * 10 + 9),
                "content": "PyTorch CUDA 显卡量化 faster-whisper 语音识别 显存优化 吞吐量",
            }
        )
    chapters = build_topic_chapters(segs, duration=450.0)
    assert len(chapters) >= 2
    assert all(ch["boundary_source"] == "texttiling" for ch in chapters)
    # Boundary should land right around the 210s topic shift (within 30s)
    assert 180 <= chapters[0]["end"] <= 240
    assert any("blender" in k or "法线" in k or "烘焙" in k for k in chapters[0]["keywords"])
    assert any(
        any(tok in k for tok in ("pytorch", "whisper", "cuda", "量化", "语音"))
        for k in chapters[-1]["keywords"]
    )


def test_fts_tokenize_handles_cjk_bigrams_and_ascii():
    toks = fts_tokenize("Blender 法线贴图 4.2")
    assert "blender" in toks
    assert "法线" in toks and "线贴" in toks and "贴图" in toks
    match_q = build_fts_match_query('Ray Distance "法线"!')
    assert '"ray"' in match_q and '"distance"' in match_q and '"法线"' in match_q
    # Stop words are filtered when content words exist, avoiding noisy OR matches
    filtered_q = build_fts_match_query("What is the core focus of the video?")
    assert '"core"' in filtered_q and '"focus"' in filtered_q
    assert '"the"' not in filtered_q and '"what"' not in filtered_q and '"video"' not in filtered_q
    # English opening intents route to the opening span
    assert parse_time_query("What happens at the beginning of the game?", 600) == (0.0, 210.0)
    assert parse_time_query("Which statement about the first clip is wrong?", 600) == (0.0, 210.0)


def test_texttiling_uses_pause_and_finer_human_chapter_span():
    # Uniform vocabulary across 420s with a >=3s speech pause at 180s
    segs = []
    for i in range(42):
        start = float(i * 10)
        end = start + (5.0 if i == 17 else 9.0)
        segs.append({"from": start, "to": end, "content": "general background commentary on the topic"})
    chapters = build_topic_chapters(segs, duration=420.0)
    assert len(chapters) >= 2
    assert 150 <= chapters[0]["end"] <= 210

