import pytest

from optogram.media.frames import PIL_AVAILABLE, gate_roi_rgb_stream, optimize_frames, parse_roi


def test_optimize_frames_deduplicates_identical_files(tmp_path):
    f1 = tmp_path / "frame_001.jpg"
    f2 = tmp_path / "frame_002.jpg"
    f3 = tmp_path / "frame_003.jpg"
    if PIL_AVAILABLE:
        from PIL import Image

        img_a = Image.new("RGB", (320, 180), color=(20, 40, 200))
        img_b = Image.new("RGB", (320, 180), color=(220, 40, 20))
        for x in range(160):
            for y in range(180):
                img_b.putpixel((x, y), (20, 220, 40))
        img_a.save(f1)
        img_a.save(f2)
        img_b.save(f3)
    else:
        f1.write_bytes(b"same-frame-bytes")
        f2.write_bytes(b"same-frame-bytes")
        f3.write_bytes(b"different-frame-bytes")

    res = optimize_frames([f1, f2, f3], output_dir=tmp_path / "out", max_frames=4)
    assert len(res["frames"]) == 2
    assert res["dropped_duplicates"] == 1
    if PIL_AVAILABLE:
        assert res["dedup_method"] == "dhash"
        assert res["contact_sheet"] is not None
    else:
        assert res["dedup_method"] == "sha256"


def test_gate_roi_rgb_stream_skips_unchanged_subtitle_strips():
    w, h = 16, 8
    frame_size = w * h * 3
    frame_a = bytes([10, 10, 10]) * (w * h)
    # Distinct bright bar in the middle
    buf_b = bytearray([10, 10, 10] * (w * h))
    for y in range(2, 6):
        for x in range(2, 14):
            off = (y * w + x) * 3
            buf_b[off : off + 3] = bytes([245, 245, 245])
    frame_b = bytes(buf_b)
    assert len(frame_a) == frame_size and len(frame_b) == frame_size

    gated = gate_roi_rgb_stream(
        frame_a + frame_a + frame_b,
        width=w,
        height=h,
        start_seconds=20.0,
        sample_fps=0.5,
    )
    assert gated["sampled_count"] == 3
    assert gated["skipped_unchanged"] == 1
    assert gated["downsampled"] is False
    assert [item["timestamp"] for item in gated["gated"]] == [20.0, 24.0]


def test_gate_roi_rgb_stream_uniformly_downsamples_across_full_window():
    w, h = 16, 8
    # Build 12 distinct frames so every frame passes the change gate
    frames = []
    for idx in range(12):
        buf = bytearray([idx * 10 % 255, (idx * 37) % 255, (idx * 73) % 255] * (w * h))
        for y in range(h):
            for x in range(w):
                if (x + y + idx) % 3 == 0:
                    off = (y * w + x) * 3
                    buf[off : off + 3] = bytes([(x * 19 + idx * 41) % 255, (y * 31) % 255, 250])
        frames.append(bytes(buf))

    gated = gate_roi_rgb_stream(
        b"".join(frames),
        width=w,
        height=h,
        start_seconds=0.0,
        sample_fps=0.5,
        hamming_threshold=0,
        max_gated=4,
    )
    assert gated["sampled_count"] == 12
    assert gated["changed_count"] == 12
    assert gated["downsampled"] is True
    assert len(gated["gated"]) == 4
    timestamps = [item["timestamp"] for item in gated["gated"]]
    # Must span from the very first frame (0.0s) to the last frame (22.0s) instead of truncating early
    assert timestamps[0] == 0.0
    assert timestamps[-1] == 22.0
    assert gated["covered_until"] == 22.0


@pytest.mark.skipif(not PIL_AVAILABLE, reason="Pillow required for contact sheet tests")
def test_optimize_frames_builds_patch_aligned_3x3_contact_sheet(tmp_path):
    from PIL import Image, ImageDraw

    files = []
    for idx in range(9):
        img = Image.new("RGB", (320, 180), color=(20, 20, 20))
        draw = ImageDraw.Draw(img)
        bx = (idx % 3) * 100 + 10
        by = (idx // 3) * 55 + 10
        draw.rectangle([bx, by, bx + 90, by + 45], fill=(240, 240, 240))
        p = tmp_path / f"scene_{idx + 1:02d}_{idx * 10}s.jpg"
        img.save(p)
        files.append(p)

    res = optimize_frames(files, output_dir=tmp_path / "out", max_frames=9, hamming_threshold=0)
    assert len(res["frames"]) == 9
    assert res["contact_sheet_grid"] == "3x3"
    assert res["contact_sheet_frames"] == 9
    assert res["contact_sheet"] is not None
    with Image.open(res["contact_sheet"]) as sheet:
        w, h = sheet.size
    assert w == 1260
    assert w % 42 == 0 and h % 42 == 0


def test_parse_roi_presets_coordinates_and_validation():
    assert parse_roi(None) is None
    assert parse_roi("") is None
    assert parse_roi("bottom_right") == (0.5, 0.5, 0.5, 0.5)
    assert parse_roi("0.1, 0.2, 0.5, 0.4") == (0.1, 0.2, 0.5, 0.4)
    for bad in ("0.9,0,0.5,0.5", "0,0,0.01,0.5", "bad", "0,0,1", "0,0,1,1;rm -rf"):
        with pytest.raises(ValueError):
            parse_roi(bad)
