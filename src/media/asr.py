from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODELS: dict[str, tuple[Any, str]] = {}

_RAPIDOCR_LOCK = threading.Lock()
_RAPIDOCR_ENGINE: Any = None


def preload_ocr() -> None:
    """Import RapidOCR/OpenCV/NumPy on the main thread before stdio worker threads start."""
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception:
        pass


def preload_whisper() -> None:
    """Import faster-whisper/ctranslate2 on the main thread before stdio worker threads start."""
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        pass


def _is_cuda_runtime_error(error: Exception) -> bool:
    msg = str(error).lower()
    markers = (
        "cublas",
        "cudnn",
        "cuda",
        "cudart",
        "nvrtc",
        "ctranslate2",
        "dll",
        "libcublas",
        "libcudnn",
        "gpu",
    )
    return any(marker in msg for marker in markers)


def _evict_whisper_model(source: str) -> None:
    with _WHISPER_LOCK:
        _WHISPER_MODELS.pop(source, None)


def _get_whisper_model(source: str, local_only: bool, *, force_cpu: bool = False) -> tuple[Any, str]:
    with _WHISPER_LOCK:
        cached = _WHISPER_MODELS.get(source)
        if cached is not None and (not force_cpu or cached[1] == "cpu"):
            return cached
        from faster_whisper import WhisperModel

        candidates = (("cpu", "int8"),) if force_cpu else (("cuda", "float16"), ("cpu", "int8"))
        for device, compute_type in candidates:
            try:
                model = WhisperModel(
                    source,
                    device=device,
                    compute_type=compute_type,
                    local_files_only=local_only,
                )
                _WHISPER_MODELS[source] = (model, device)
                return model, device
            except Exception:
                if device == "cpu":
                    raise
        raise RuntimeError(f"Failed to load Whisper model: {source}")


def _run_whisper_pass(
    model: Any,
    wav_path: Path,
    offset_seconds: float,
    initial_prompt: str | None,
    cancel_event: threading.Event | None,
) -> tuple[list[dict[str, Any]], Any]:
    raw_segments, info = model.transcribe(
        str(wav_path),
        beam_size=1,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
        condition_on_previous_text=False,
        no_speech_threshold=0.6,
        initial_prompt=(initial_prompt or "")[:200] or None,
    )
    segments: list[dict[str, Any]] = []
    for seg in raw_segments:
        if cancel_event is not None and cancel_event.is_set():
            break
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append(
            {
                "from": round(float(seg.start) + offset_seconds, 2),
                "to": round(float(seg.end) + offset_seconds, 2),
                "content": text,
            }
        )
    return segments, info


def transcribe_wav_local(
    wav_path: Path,
    model_spec: tuple[str, Path | None],
    offset_seconds: float = 0.0,
    initial_prompt: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run local faster-whisper transcription with cooperative cancellation and CUDA runtime CPU fallback."""
    model_name, local_dir = model_spec
    source = str(local_dir) if local_dir else model_name
    local_only = local_dir is not None
    model, used_device = _get_whisper_model(source, local_only=local_only)

    try:
        segments, info = _run_whisper_pass(model, wav_path, offset_seconds, initial_prompt, cancel_event)
    except Exception as error:
        if used_device != "cuda" or not _is_cuda_runtime_error(error):
            raise
        # Drivers present without cuBLAS/cuDNN DLLs can load WhisperModel on CUDA and fail only at transcribe().
        _evict_whisper_model(source)
        model, used_device = _get_whisper_model(source, local_only=local_only, force_cpu=True)
        segments, info = _run_whisper_pass(model, wav_path, offset_seconds, initial_prompt, cancel_event)

    return {
        "segments": segments,
        "language": getattr(info, "language", None),
        "device": used_device,
        "model": model_name,
    }


def _get_ocr_engine() -> Any:
    global _RAPIDOCR_ENGINE
    with _RAPIDOCR_LOCK:
        if _RAPIDOCR_ENGINE is None:
            try:
                from rapidocr_onnxruntime import RapidOCR

                _RAPIDOCR_ENGINE = RapidOCR()
            except Exception:
                return None
        return _RAPIDOCR_ENGINE


def try_local_ocr(frame_paths: list[str]) -> list[str]:
    """Run resident RapidOCR on up to 4 deduplicated frames."""
    if not frame_paths:
        return []
    engine = _get_ocr_engine()
    if engine is None:
        return []
    outputs: list[str] = []
    for path in frame_paths[:4]:
        try:
            result, _ = engine(path)
            if not result:
                continue
            texts = [str(row[1]).strip() for row in result if len(row) >= 2 and str(row[1]).strip()]
            if texts:
                outputs.append(f"[{Path(path).stem}] " + " | ".join(texts[:20]))
        except Exception:
            continue
    return outputs


def _normalize_ocr_line(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def ocr_roi_strips(
    gated_frames: list[dict[str, Any]],
    *,
    step_seconds: float = 2.0,
) -> list[dict[str, Any]]:
    """Run RapidOCR in-memory on change-gated bottom-subtitle ROI strips and merge duplicates."""
    if not gated_frames:
        return []
    engine = _get_ocr_engine()
    if engine is None:
        return []
    try:
        import numpy as np
    except Exception:  # pragma: no cover - optional when OCR stack not installed
        np = None
    segments: list[dict[str, Any]] = []
    prev_norm = ""
    for item in gated_frames:
        ts = float(item.get("timestamp") or 0.0)
        rgb = item.get("rgb")
        if rgb is None:
            continue
        width = int(item.get("width") or 640)
        height = int(item.get("height") or 160)
        try:
            if np is not None:
                img_input: Any = np.frombuffer(rgb, dtype=np.uint8).reshape((height, width, 3))
            else:
                from PIL import Image

                img_input = Image.frombytes("RGB", (width, height), rgb)
            result, _ = engine(img_input)
        except Exception:
            continue
        if not result:
            continue
        texts = [str(row[1]).strip() for row in result if len(row) >= 2 and str(row[1]).strip()]
        if not texts:
            continue
        line = " ".join(texts[:6]).strip()
        norm = _normalize_ocr_line(line)
        if len(norm) < 2:
            continue
        if segments and norm == prev_norm:
            segments[-1]["to"] = round(ts + step_seconds, 2)
            continue
        segments.append(
            {
                "from": round(ts, 2),
                "to": round(ts + step_seconds, 2),
                "content": line,
            }
        )
        prev_norm = norm
    return segments
