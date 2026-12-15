from optogram.intelligence.planner import build_evidence_plan
from optogram.intelligence.signals import classify_window_text, detect_danmaku_spikes


def test_visual_necessity_classification_cases():
    assert classify_window_text("点击 Generate 按钮，等它变绿了")["visual_need"] == "REQUIRED"
    assert classify_window_text("看到没，这里画面全乱了")["visual_need"] == "REQUIRED"
    assert classify_window_text("看这里屏幕上左边这个变化")["visual_need"] == "REQUIRED"
    assert classify_window_text("如图所示，左边这个变化")["visual_need"] == "VERIFY"
    assert classify_window_text("我们来看一下什么是黎曼猜想")["visual_need"] == "TEXT_ONLY"
    assert classify_window_text("这里不需要看界面，直接听我说就行")["visual_need"] == "TEXT_ONLY"
    assert classify_window_text("这个 API 免费吗，记得关注我一键三连")["visual_need"] == "TEXT_ONLY"
    assert (
        classify_window_text("看这里屏幕上变绿了", goal="听他的语气是不是犹豫了")["visual_need"]
        == "TEXT_ONLY"
    )


def test_broad_issue_nouns_do_not_false_positive_without_visual_cues():
    # Pure conceptual narration mentioning "错误" or "异常" must stay TEXT_ONLY
    assert classify_window_text("新手写代码最容易犯三个常见错误")["visual_need"] == "TEXT_ONLY"
    assert classify_window_text("Python 的异常处理机制底层基于栈展开")["visual_need"] == "TEXT_ONLY"
    # Anchored to an explicit deictic/UI cue, it escalates to VERIFY
    assert (
        classify_window_text("看这里终端输出的错误提示信息")["visual_need"]
        in {"VERIFY", "REQUIRED"}
    )


def test_bilingual_english_and_mixed_windows():
    assert (
        classify_window_text("Look here on the right, as shown on screen")["visual_need"]
        == "REQUIRED"
    )
    assert (
        classify_window_text("No need to watch the screen, just listen to the explanation")[
            "visual_need"
        ]
        == "TEXT_ONLY"
    )
    assert classify_window_text("As shown in the top right corner")["visual_need"] == "VERIFY"


def test_cross_sentence_window_and_merge():
    segments = [
        {"start_seconds": 10.0, "end_seconds": 15.0, "text": "今天我们来聊一下工作流背景。"},
        {"start_seconds": 60.0, "end_seconds": 64.0, "text": "先点一下这个按钮。"},
        {"start_seconds": 65.0, "end_seconds": 70.0, "text": "看到没，这里变绿了，说明成功。"},
        {"start_seconds": 72.0, "end_seconds": 78.0, "text": "如果这里报错黑屏就重启。"},
    ]
    plan = build_evidence_plan(segments=segments, comments=[], goal="照着做一遍工作流", duration=300)
    assert plan["overall_visual_need"] == "REQUIRED"
    assert len(plan["candidates"]) == 1
    cand = plan["candidates"][0]
    assert cand["visual_need"] == "REQUIRED"
    assert cand["start"] <= 60
    assert cand["end"] >= 78


def test_danmaku_spike_detection_and_signal_scoring():
    items = [
        {"time": 12.0, "text": "来了"},
        {"time": 45.0, "text": "前排"},
        {"time": 121.0, "text": "重点来了记笔记"},
        {"time": 123.0, "text": "暂停截图看公式"},
        {"time": 125.0, "text": "高能预警"},
        {"time": 128.0, "text": "这里报错了哈哈哈"},
        {"time": 131.0, "text": "干货太强了"},
        {"time": 134.0, "text": "核心源码在这里"},
        {"time": 210.0, "text": "不错"},
    ]
    spikes = detect_danmaku_spikes(items, duration=300, bucket_seconds=30, max_peaks=3)
    assert spikes
    assert spikes[0]["start"] == 120
    assert spikes[0]["signal_hits"] >= 4

    # Short video (<180s): opening bucket with genuine spike is preserved
    short_items = [
        {"time": 8.0, "text": "重点来了"},
        {"time": 10.0, "text": "暂停截图"},
        {"time": 12.0, "text": "这里超关键"},
        {"time": 14.0, "text": "太牛了"},
        {"time": 65.0, "text": "不错"},
    ]
    short_spikes = detect_danmaku_spikes(short_items, duration=90, bucket_seconds=30, max_peaks=2)
    assert short_spikes and short_spikes[0]["start"] == 0

    # English danmaku signals and spam filtering
    en_items = [
        {"time": 61.0, "text": "key point take notes"},
        {"time": 62.0, "text": "pause screenshot this formula"},
        {"time": 63.0, "text": "tldr summary here"},
        {"time": 64.0, "text": "dm me on whatsapp for free followers"},
    ]
    en_spikes = detect_danmaku_spikes(en_items, duration=240, bucket_seconds=30, max_peaks=2)
    assert en_spikes and en_spikes[0]["danmaku_count"] == 3 and en_spikes[0]["signal_hits"] >= 3


def test_danmaku_spam_filter_does_not_drop_math_or_code_comments():
    items = [
        {"time": 61.0, "text": "重点 vx = v0 + at 公式"},
        {"time": 62.0, "text": "记笔记 dev: 环境配置"},
        {"time": 63.0, "text": "暂停截图 vx 方向速度"},
        {"time": 64.0, "text": "加v 免费代装软件"},  # spam: must be filtered
    ]
    spikes = detect_danmaku_spikes(items, duration=180, bucket_seconds=30, max_peaks=2)
    assert spikes
    assert spikes[0]["danmaku_count"] == 3
    assert all("加v" not in sample for sample in spikes[0]["sample_danmaku"])


def test_visual_density_hint_uses_structural_and_videoshot_signals():
    # Official visual-first Bilibili channel
    art_plan = build_evidence_plan(
        segments=[{"start_seconds": 0.0, "end_seconds": 10.0, "text": "大家好，今天画一张水彩插画。"}],
        comments=[],
        title="水彩插画全过程",
        typename="绘画",
        goal="总结内容",
        duration=300,
    )
    assert art_plan["overall_visual_need"] == "VERIFY"
    assert art_plan["visual_density_hint"]["category"] == "visual_channel"

    # No soft subtitles -> suggest subtitle_ocr
    nosub_plan = build_evidence_plan(
        segments=[],
        comments=[],
        title="Python 自动化配置教程",
        goal="总结步骤",
        duration=180,
    )
    assert nosub_plan["overall_visual_need"] == "VERIFY"
    assert nosub_plan["visual_density_hint"]["category"] == "no_subtitles"
    assert "subtitle_ocr" in nosub_plan["visual_density_hint"]["recommended_action"]

    # High videoshot transition rate flags visual-heavy videos in ANY domain without topic lexicons
    vs_plan = build_evidence_plan(
        segments=[{"start_seconds": 0.0, "end_seconds": 120.0, "text": "这里我们演示完整的电路焊接与示波器波形测试。" * 6}],
        comments=[],
        title="手工电路焊接实操",
        typename="科技",
        goal="总结步骤",
        duration=120,
        videoshot_summary={
            "status": "available",
            "tiles_analyzed": 12,
            "bottom_band_activity": 0.05,
            "transitions": [
                {"start": 10, "end": 20, "timestamp": 15, "change_score": 0.4, "score": 3.0},
                {"start": 35, "end": 45, "timestamp": 40, "change_score": 0.45, "score": 3.1},
                {"start": 65, "end": 75, "timestamp": 70, "change_score": 0.42, "score": 3.0},
                {"start": 95, "end": 105, "timestamp": 100, "change_score": 0.5, "score": 3.2},
            ],
        },
    )
    assert vs_plan["visual_density_hint"]["category"] == "high_visual_activity"

    # Normal dense-narration knowledge video should NOT emit visual_density_hint
    talk_plan = build_evidence_plan(
        segments=[
            {
                "start_seconds": 0.0,
                "end_seconds": 120.0,
                "text": "今天我们系统分析现代编译器前端词法分析与语法树构建原理。" * 8,
            }
        ],
        comments=[],
        title="编译原理核心概念精讲",
        goal="总结观点",
        duration=120,
    )
    assert talk_plan["overall_visual_need"] == "TEXT_ONLY"
    assert "visual_density_hint" not in talk_plan
