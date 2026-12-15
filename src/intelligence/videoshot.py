"""Zero-download SlowFast visual overview over Bilibili videoshot sprite sheets.

Slices Bilibili's progress-bar sprite JPEGs (`x/player/videoshot`) and detects major
visual transitions in milliseconds without downloading video streams:
- 64-bit Perceptual Difference Hash (dHash, Krawetz 2013) + Hamming distance between
  adjacent tiles to quantify scene/slide/UI changes.
- Adaptive median-prominence thresholding max(tau_floor, 1.45 * median(delta)) paired
  with 1D Non-Maximum Suppression (20s refractory window) to isolate distinct cuts.
- Bottom-band (28% strip) hash activity as a zero-download proxy for burned-in subtitles.
"""

from __future__ import annotations

import io
from typing import Any

try:
    from PIL import Image

    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - optional in bare core venv
    PIL_AVAILABLE = False


def _dhash_tile(image: Any, hash_size: int = 8) -> int:
    gray = image.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        offset = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | int(pixels[offset + col] > pixels[offset + col + 1])
    return bits


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def analyze_videoshot_sprites(
    sprites: list[bytes],
    *,
    timestamps: list[float] | None = None,
    img_x_len: int = 10,
    img_y_len: int = 10,
    img_x_size: int = 160,
    img_y_size: int = 90,
    duration: float = 0.0,
    max_transitions: int = 6,
    change_threshold: int = 14,
) -> dict[str, Any]:
    """Analyze sprite sheets into visual transition peaks and bottom-band activity.

    Returns a compact summary suitable for zero-download planning (`optogram_plan`)
    and topic-boundary fusion.
    """
    if not PIL_AVAILABLE or not sprites:
        return {
            "status": "unavailable" if sprites else "empty",
            "tiles_analyzed": 0,
            "transitions": [],
            "bottom_band_activity": 0.0,
        }

    cols = max(1, int(img_x_len or 10))
    rows = max(1, int(img_y_len or 10))
    tile_w = max(16, int(img_x_size or 160))
    tile_h = max(16, int(img_y_size or 90))

    full_hashes: list[int] = []
    bottom_hashes: list[int] = []

    for raw in sprites:
        if not raw:
            continue
        try:
            with Image.open(io.BytesIO(raw)) as sheet:
                rgb = sheet.convert("RGB")
                sw, sh = rgb.size
                eff_w = min(tile_w, max(16, sw // cols)) if sw >= cols * 16 else tile_w
                eff_h = min(tile_h, max(16, sh // rows)) if sh >= rows * 16 else tile_h
                for r in range(rows):
                    y0 = r * eff_h
                    y1 = y0 + eff_h
                    if y1 > sh:
                        break
                    for c in range(cols):
                        x0 = c * eff_w
                        x1 = x0 + eff_w
                        if x1 > sw:
                            break
                        tile = rgb.crop((x0, y0, x1, y1))
                        gray_probe = tile.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
                        luma = list(gray_probe.getdata())
                        if (sum(luma) / len(luma)) < 4.0 and max(luma) < 32:
                            continue
                        full_hashes.append(_dhash_tile(tile))
                        bot_y0 = int(eff_h * 0.72)
                        bottom_strip = tile.crop((0, bot_y0, eff_w, eff_h))
                        bottom_hashes.append(_dhash_tile(bottom_strip))
        except Exception:
            continue

    n_tiles = len(full_hashes)
    if n_tiles < 2:
        return {
            "status": "insufficient_tiles",
            "tiles_analyzed": n_tiles,
            "transitions": [],
            "bottom_band_activity": 0.0,
        }

    valid_ts = [float(t) for t in (timestamps or []) if isinstance(t, (int, float)) and t >= 0]
    if len(valid_ts) >= n_tiles:
        tile_times = valid_ts[:n_tiles]
    elif duration > 0:
        step = duration / max(n_tiles, 1)
        tile_times = [round(idx * step, 2) for idx in range(n_tiles)]
    else:
        tile_times = [float(idx * 5) for idx in range(n_tiles)]

    diffs: list[tuple[int, float, int]] = []
    bottom_changes = 0
    for idx in range(1, n_tiles):
        dist = _hamming(full_hashes[idx - 1], full_hashes[idx])
        diffs.append((idx, tile_times[idx], dist))
        if _hamming(bottom_hashes[idx - 1], bottom_hashes[idx]) >= 6:
            bottom_changes += 1

    bottom_band_activity = round(bottom_changes / max(1, n_tiles - 1), 3)

    sorted_dists = sorted(d for _, _, d in diffs)
    median_dist = sorted_dists[len(sorted_dists) // 2]
    eff_threshold = max(change_threshold, int(median_dist * 1.45))

    raw_peaks: list[dict[str, Any]] = []
    for idx, ts, dist in diffs:
        if dist < eff_threshold:
            continue
        prev_ts = tile_times[idx - 1]
        win_start = max(0, int(min(prev_ts, ts)) - 3)
        win_end = int(ts) + 12
        if duration > 0:
            win_end = min(int(duration), win_end)
        score = round(min(5.0, 2.2 + (dist / 64.0) * 3.5), 2)
        raw_peaks.append(
            {
                "timestamp": round(ts, 1),
                "start": win_start,
                "end": max(win_start + 8, win_end),
                "change_score": round(dist / 64.0, 3),
                "hamming": dist,
                "score": score,
            }
        )

    raw_peaks.sort(key=lambda item: item["hamming"], reverse=True)
    selected: list[dict[str, Any]] = []
    for peak in raw_peaks:
        if any(abs(peak["timestamp"] - existing["timestamp"]) < 20.0 for existing in selected):
            continue
        selected.append(peak)
        if len(selected) >= max_transitions:
            break
    selected.sort(key=lambda item: item["timestamp"])

    return {
        "status": "available",
        "tiles_analyzed": n_tiles,
        "transitions": selected,
        "bottom_band_activity": bottom_band_activity,
    }
