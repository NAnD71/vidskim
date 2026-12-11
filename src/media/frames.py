"""Perceptual frame deduplication, zero-disk-IO ROI change-gating, and contact sheets.

- 64-bit dHash (Krawetz 2013) + Hamming distance filters near-duplicate consecutive
  frames (and unchanged RGB24 subtitle-ROI frames piped from ffmpeg) before OCR/vision.
- Patch-aligned JPEG contact sheets (2x1, 2x2, 3x2, 3x3; 1260px max edge aligned to
  42px/28px/14px VLM patch grids) amortize image tokens across up to 9 keyframes.
"""

from __future__ import annotations

import hashlib
import math
import time
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageDraw

    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - optional in bare core venv
    PIL_AVAILABLE = False

_ROI_PRESETS: dict[str, tuple[float, float, float, float]] = {
    "top_left": (0.0, 0.0, 0.5, 0.5),
    "top_right": (0.5, 0.0, 0.5, 0.5),
    "bottom_left": (0.0, 0.5, 0.5, 0.5),
    "bottom_right": (0.5, 0.5, 0.5, 0.5),
    "center": (0.25, 0.25, 0.5, 0.5),
    "top": (0.0, 0.0, 1.0, 0.5),
    "bottom": (0.0, 0.5, 1.0, 0.5),
    "left": (0.0, 0.0, 0.5, 1.0),
    "right": (0.5, 0.0, 0.5, 1.0),
}


def parse_roi(roi: str | None) -> tuple[float, float, float, float] | None:
    """Parse normalized ROI ('x,y,w,h' in [0,1]) or named preset into (x, y, w, h)."""
    if roi is None:
        return None
    raw = str(roi).strip().lower()
    if not raw:
        return None
    if raw in _ROI_PRESETS:
        return _ROI_PRESETS[raw]
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(
            "ROI must be 'x,y,w,h' (normalized 0..1) or one of: "
            + ", ".join(sorted(_ROI_PRESETS))
        )
    try:
        x, y, w, h = (float(p) for p in parts)
    except ValueError as error:
        raise ValueError(f"Invalid numeric ROI: {roi}") from error
    if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.05 <= w <= 1.0 and 0.05 <= h <= 1.0):
        raise ValueError("ROI coordinates must satisfy 0<=x,y<1 and 0.05<=w,h<=1")
    if x + w > 1.001 or y + h > 1.001:
        raise ValueError("ROI box exceeds frame bounds (x+w and y+h must be <= 1.0)")
    w = min(w, 1.0 - x)
    h = min(h, 1.0 - y)
    return (round(x, 4), round(y, 4), round(w, 4), round(h, 4))


def _contact_sheet_grid(frame_count: int) -> tuple[int, int]:
    """Choose compact (cols, rows) layout for 2..9 keyframes."""
    if frame_count <= 2:
        return 2, 1
    if frame_count <= 4:
        return 2, 2
    if frame_count <= 6:
        return 3, 2
    return 3, 3


def _align_down(value: int, step: int, minimum: int) -> int:
    aligned = (value // step) * step
    return max(minimum, aligned)


def _dhash(image: Any, hash_size: int = 8) -> int:
    gray = image.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        offset = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | int(pixels[offset + col] > pixels[offset + col + 1])
    return bits


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_contact_sheet(
    frame_paths: list[Path],
    output_path: Path,
    max_edge: int = 1260,
) -> Path | None:
    """Combine 2-9 frames into a patch-aligned JPEG contact sheet (2x1, 2x2, 3x2, or 3x3)."""
    if not PIL_AVAILABLE or len(frame_paths) < 2:
        return None
    selected = frame_paths[:9]
    opened: list[Any] = []
    try:
        for path in selected:
            img = Image.open(path).convert("RGB")
            opened.append(img)
        cols, rows = _contact_sheet_grid(len(opened))
        w_step = 42 // math.gcd(42, cols)
        h_step = 42 // math.gcd(42, rows)
        tile_w = _align_down(max_edge // cols, w_step, minimum=max(84, w_step))
        aspect = opened[0].height / max(opened[0].width, 1)
        raw_h = min(int(tile_w * aspect), max_edge // rows)
        tile_h = _align_down(raw_h, h_step, minimum=max(126, h_step))

        sheet = Image.new("RGB", (tile_w * cols, tile_h * rows), color=(18, 18, 18))
        draw = ImageDraw.Draw(sheet)
        for idx, img in enumerate(opened):
            resized = img.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
            x = (idx % cols) * tile_w
            y = (idx // cols) * tile_h
            sheet.paste(resized, (x, y))
            label = f"#{idx + 1} {selected[idx].stem[-18:]}"
            box_w = min(tile_w - 8, max(72, len(label) * 7 + 12))
            draw.rectangle([x + 4, y + 4, x + 4 + box_w, y + 22], fill=(0, 0, 0))
            draw.text((x + 8, y + 7), label, fill=(255, 255, 255))

        output_path.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(output_path, format="JPEG", quality=82, optimize=True)
        return output_path
    except Exception:
        return None
    finally:
        for img in opened:
            try:
                img.close()
            except Exception:
                pass


def optimize_frames(
    frame_paths: list[str | Path],
    output_dir: Path,
    max_frames: int = 4,
    hamming_threshold: int = 5,
    make_contact_sheet: bool = True,
    max_edge: int = 1260,
) -> dict[str, Any]:
    """Deduplicate near-identical consecutive frames and optionally build a patch-aligned contact sheet (up to 3x3)."""
    existing = [Path(p) for p in frame_paths if Path(p).exists()]
    if not existing:
        return {
            "frames": [],
            "dropped_duplicates": 0,
            "contact_sheet": None,
            "contact_sheet_grid": None,
            "contact_sheet_frames": 0,
            "dedup_method": "dhash" if PIL_AVAILABLE else "sha256",
        }

    kept: list[Path] = []
    dropped = 0

    if PIL_AVAILABLE:
        prev_hash: int | None = None
        for path in existing:
            try:
                with Image.open(path) as img:
                    current_hash = _dhash(img)
            except Exception:
                kept.append(path)
                continue
            if prev_hash is not None and _hamming_distance(prev_hash, current_hash) <= hamming_threshold:
                dropped += 1
                continue
            kept.append(path)
            prev_hash = current_hash
            if len(kept) >= max_frames:
                break
        method = "dhash"
    else:
        seen_hashes: set[str] = set()
        for path in existing:
            digest = _sha256_file(path)
            if digest in seen_hashes:
                dropped += 1
                continue
            seen_hashes.add(digest)
            kept.append(path)
            if len(kept) >= max_frames:
                break
        method = "sha256"

    contact_sheet_path: Path | None = None
    contact_sheet_grid: str | None = None
    contact_sheet_frames = 0
    if make_contact_sheet and len(kept) >= 2:
        sheet_file = output_dir / f"contact-sheet-{int(time.time() * 1000)}.jpg"
        contact_sheet_path = build_contact_sheet(kept, sheet_file, max_edge=max_edge)
        if contact_sheet_path is not None:
            sheet_count = min(len(kept), 9)
            cols, rows = _contact_sheet_grid(sheet_count)
            contact_sheet_grid = f"{cols}x{rows}"
            contact_sheet_frames = sheet_count

    return {
        "frames": [str(path) for path in kept],
        "dropped_duplicates": dropped,
        "contact_sheet": str(contact_sheet_path) if contact_sheet_path else None,
        "contact_sheet_grid": contact_sheet_grid,
        "contact_sheet_frames": contact_sheet_frames,
        "dedup_method": method,
    }


def gate_roi_rgb_stream(
    raw_bytes: bytes,
    *,
    width: int = 640,
    height: int = 160,
    start_seconds: float = 0.0,
    sample_fps: float = 0.5,
    hamming_threshold: int = 4,
    max_gated: int = 60,
) -> dict[str, Any]:
    """Zero-disk-IO change-gate over raw RGB24 ROI frames piped directly from ffmpeg."""
    frame_size = max(1, int(width) * int(height) * 3)
    n_frames = len(raw_bytes) // frame_size
    if n_frames <= 0:
        return {
            "gated": [],
            "sampled_count": 0,
            "changed_count": 0,
            "downsampled": False,
            "covered_until": start_seconds,
            "skipped_unchanged": 0,
            "gate_method": "dhash" if PIL_AVAILABLE else "sha256",
        }

    step = 1.0 / max(sample_fps, 0.05)
    gated: list[dict[str, Any]] = []
    skipped = 0

    if PIL_AVAILABLE:
        prev_hash: int | None = None
        for idx in range(n_frames):
            ts = round(start_seconds + idx * step, 2)
            chunk = raw_bytes[idx * frame_size : (idx + 1) * frame_size]
            try:
                img = Image.frombytes("RGB", (width, height), chunk)
                current_hash = _dhash(img)
            except Exception:
                gated.append({"rgb": chunk, "width": width, "height": height, "timestamp": ts})
                continue
            if prev_hash is not None and _hamming_distance(prev_hash, current_hash) <= hamming_threshold:
                skipped += 1
                continue
            gated.append({"rgb": chunk, "width": width, "height": height, "timestamp": ts})
            prev_hash = current_hash
        method = "dhash"
    else:
        prev_digest: str | None = None
        for idx in range(n_frames):
            ts = round(start_seconds + idx * step, 2)
            chunk = raw_bytes[idx * frame_size : (idx + 1) * frame_size]
            digest = hashlib.sha256(chunk).hexdigest()
            if prev_digest is not None and digest == prev_digest:
                skipped += 1
                continue
            gated.append({"rgb": chunk, "width": width, "height": height, "timestamp": ts})
            prev_digest = digest
        method = "sha256"

    changed_count = len(gated)
    downsampled = False
    if max_gated > 0 and changed_count > max_gated:
        downsampled = True
        if max_gated == 1:
            gated = [gated[0]]
        else:
            indices = [
                round(i * (changed_count - 1) / (max_gated - 1))
                for i in range(max_gated)
            ]
            # Deduplicate while preserving order in case rounding collides.
            seen: set[int] = set()
            selected: list[dict[str, Any]] = []
            for pos in indices:
                if pos not in seen:
                    seen.add(pos)
                    selected.append(gated[pos])
            gated = selected

    covered_until = gated[-1]["timestamp"] if gated else start_seconds
    return {
        "gated": gated,
        "sampled_count": n_frames,
        "changed_count": changed_count,
        "downsampled": downsampled,
        "covered_until": covered_until,
        "skipped_unchanged": skipped,
        "gate_method": method,
    }
