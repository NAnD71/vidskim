from __future__ import annotations

import io

import pytest

from optogram.intelligence.planner import build_evidence_plan
from optogram.intelligence.videoshot import analyze_videoshot_sprites


def _make_sprite_sheet(patterns: list[str], cols: int = 4, rows: int = 2, tile_w: int = 80, tile_h: int = 45) -> bytes:
    pil_image = pytest.importorskip("PIL.Image")
    pil_draw = pytest.importorskip("PIL.ImageDraw")
    sheet = pil_image.new("RGB", (cols * tile_w, rows * tile_h), color=(0, 0, 0))
    draw = pil_draw.Draw(sheet)
    for idx, pat in enumerate(patterns):
        c = idx % cols
        r = idx // cols
        x0, y0 = c * tile_w, r * tile_h
        if pat == "scene_a":
            # Left bright, right dark
            draw.rectangle([x0, y0, x0 + tile_w // 2, y0 + tile_h], fill=(230, 230, 230))
            draw.rectangle([x0 + tile_w // 2, y0, x0 + tile_w, y0 + tile_h], fill=(25, 25, 25))
        elif pat == "scene_b":
            # Top dark, bottom bright with diagonal stripes
            draw.rectangle([x0, y0, x0 + tile_w, y0 + tile_h // 2], fill=(20, 20, 40))
            draw.rectangle([x0, y0 + tile_h // 2, x0 + tile_w, y0 + tile_h], fill=(240, 220, 60))
            for k in range(0, tile_w, 8):
                draw.line([x0 + k, y0, x0 + k, y0 + tile_h], fill=(10, 120, 240), width=2)
        elif pat == "scene_c":
            # Checkerboard
            for gx in range(0, tile_w, 10):
                for gy in range(0, tile_h, 9):
                    col = (250, 250, 250) if ((gx // 10 + gy // 9) % 2 == 0) else (15, 15, 15)
                    draw.rectangle([x0 + gx, y0 + gy, x0 + gx + 9, y0 + gy + 8], fill=col)
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_videoshot_detects_major_visual_transitions_and_ignores_black_padding():
    # 6 real tiles + 2 black padding tiles (cols=4, rows=2)
    patterns = ["scene_a", "scene_a", "scene_b", "scene_b", "scene_c", "scene_c"]
    sprite = _make_sprite_sheet(patterns, cols=4, rows=2)
    timestamps = [0.0, 25.0, 50.0, 75.0, 100.0, 125.0]
    summary = analyze_videoshot_sprites(
        [sprite],
        timestamps=timestamps,
        img_x_len=4,
        img_y_len=2,
        img_x_size=80,
        img_y_size=45,
        duration=150.0,
    )
    assert summary["status"] == "available"
    assert summary["tiles_analyzed"] == 6
    trans_times = [t["timestamp"] for t in summary["transitions"]]
    assert 50.0 in trans_times
    assert 100.0 in trans_times
    assert summary["bottom_band_activity"] > 0.0


def test_planner_integrates_zero_download_videoshot_transitions_for_nosub_video():
    vs_summary = {
        "status": "available",
        "tiles_analyzed": 12,
        "bottom_band_activity": 0.45,
        "transitions": [
            {"timestamp": 60.0, "start": 57, "end": 72, "change_score": 0.42, "hamming": 27, "score": 3.67},
            {"timestamp": 120.0, "start": 117, "end": 132, "change_score": 0.50, "hamming": 32, "score": 3.95},
        ],
    }
    plan = build_evidence_plan(
        segments=[],
        comments=[],
        title="无字幕软件演示",
        goal="看关键切换步骤",
        duration=180.0,
        videoshot_summary=vs_summary,
    )
    assert plan["overall_visual_need"] == "VERIFY"
    assert plan["videoshot"]["transition_count"] == 2
    assert any(c["source"] == "videoshot_transition" for c in plan["candidates"])
