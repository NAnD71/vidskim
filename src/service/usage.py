from __future__ import annotations

import json
import re
import time
from typing import Any

CJK_PATTERN = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
WORD_PATTERN = re.compile(r"[A-Za-z0-9_]+")
PUNCT_PATTERN = re.compile(r"[^\sA-Za-z0-9_\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")


def estimate_tokens(value: Any) -> int:
    """Calibrated offline token estimate for JSON/CJK payloads (never provider billing)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    cjk = len(CJK_PATTERN.findall(text))
    stripped = CJK_PATTERN.sub(" ", text)
    words = len(WORD_PATTERN.findall(stripped))
    punct = len(PUNCT_PATTERN.findall(stripped))
    return int(round(cjk * 1.15 + words * 1.15 + punct * 0.4))


def count_tokens_real(value: Any, encoding_name: str = "o200k_base") -> tuple[int, str]:
    """Count tokens using tiktoken when installed; falls back to calibrated heuristic."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    try:
        import tiktoken

        enc = tiktoken.get_encoding(encoding_name)
        return len(enc.encode(text)), f"tiktoken:{encoding_name}"
    except Exception:
        return estimate_tokens(text), "heuristic"


def evidence_usage(
    evidence: Any,
    *,
    started_at: float,
    engine: str = "local/no-cloud",
    frames_sent: int = 0,
    provider_reported: dict[str, int] | None = None,
) -> dict[str, Any]:
    elapsed_ms = max(0, int((time.time() - started_at) * 1000))
    usage: dict[str, Any] = {
        "engine_model": {
            "name": engine,
            "input_tokens": 0,
            "output_tokens": 0,
            "status": "not_called",
        },
        "host_model": {
            "input_tokens": None,
            "output_tokens": None,
            "status": "not_reported_by_harness",
        },
        "evidence_output": {
            "estimated_tokens": estimate_tokens(evidence),
            "status": "estimate_not_billing",
        },
        "vision": {
            "frames_sent": frames_sent,
            "image_tokens": None,
            "status": "provider_dependent" if frames_sent else "no_frames_sent",
        },
        "wall_ms": elapsed_ms,
    }
    if provider_reported is not None:
        usage["engine_model"] = {
            "name": engine,
            "input_tokens": provider_reported.get("input_tokens"),
            "output_tokens": provider_reported.get("output_tokens"),
            "status": "provider_reported",
        }
    return usage


def estimate_depth_cost(depth: str) -> dict[str, Any]:
    """Planning hints, not predicted billing or wall-time guarantees."""
    estimates = {
        "metadata": {
            "engine_llm": "no_call",
            "typical_new_work": "public API only; no video download or ASR",
            "estimated_evidence_tokens": "200-700",
        },
        "comments": {
            "engine_llm": "no_call",
            "typical_new_work": "metadata plus first public comment page",
            "estimated_evidence_tokens": "500-1600",
        },
        "transcript": {
            "engine_llm": "no_call",
            "typical_new_work": "subtitle if available; otherwise local ASR and one local frame",
            "estimated_evidence_tokens": "1000-6000",
            "vision": "local only unless a vision model is explicitly configured",
        },
        "visual": {
            "engine_llm": "optional_provider",
            "typical_new_work": "bounded video window, scene frames and local OCR; no implicit Whisper",
            "estimated_evidence_tokens": "500-3000",
            "vision": "frame count and provider token rules determine image cost",
        },
    }
    return estimates.get(depth, estimates["metadata"])


def stable_envelope(
    status: str,
    *,
    complete: bool,
    started_at: float,
    evidence: Any = None,
    warnings: list[str] | None = None,
    errors: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result = {
        "status": status,
        "complete": complete,
        "evidence": evidence,
        "warnings": warnings or [],
        "errors": errors or [],
        "token_usage": evidence_usage(evidence, started_at=started_at),
    }
    result.update(extra)
    return result
