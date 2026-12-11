"""Unsupervised topic segmentation, FTS5 CJK+ASCII indexing, and time-intent parsing.

Grounded in:
- TextTiling (Hearst, Computational Linguistics 1997): partitions transcripts into ~30s
  pseudo-blocks, computes cosine lexical cohesion between adjacent 2-block windows, and
  scores valley depth d(i) = (peak_L - s_i) + (peak_R - s_i), augmented with prosodic
  pause gaps (>=3s) and videoshot visual transitions (+/-15s) to locate chapter boundaries.
- TF-IDF chapter keyword extraction (Salton & Buckley, 1988) over chapter pseudo-documents.
- Segmentation-free CJK character 2-grams + ASCII tokens for SQLite FTS5 unicode61.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from .lexicon_loader import lexicon_frozenset, lexicon_tuple

_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_TIMESTAMP_RE = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
_CN_TIME_RE = re.compile(r"(?:第\s*)?(\d{1,3})\s*分(?:钟)?(?:\s*(\d{1,2})\s*秒)?")
_EN_TIME_RE = re.compile(
    r"(?:\b(?:at|around|near)\s+(\d{1,3})\s*min(?:ute)?s?|\bminute\s+(\d{1,3}))\b",
    re.IGNORECASE,
)
_LAST_MIN_RE = re.compile(
    r"(?:最后|后)\s*(\d{1,2})\s*分(?:钟)?|(?:last|final)\s+(\d{1,2})\s*min(?:ute)?s?",
    re.IGNORECASE,
)
_FIRST_MIN_RE = re.compile(
    r"(?:前|开头)\s*(\d{1,2})\s*分(?:钟)?|(?:first|initial|opening)\s+(\d{1,2})\s*min(?:ute)?s?",
    re.IGNORECASE,
)

_STOP_TERMS = lexicon_frozenset("topics", "stop_terms")
_ENDING_CUES = lexicon_tuple("topics", "ending_cues")
_OPENING_CUES = lexicon_tuple("topics", "opening_cues")
_MIDDLE_CUES = lexicon_tuple("topics", "middle_cues")


def fts_tokens(text: str) -> list[str]:
    """Produce normalized lowercase ASCII words + CJK bigrams for SQLite FTS5 & TextTiling."""
    lowered = (text or "").lower()
    tokens: list[str] = []
    for word in _ASCII_WORD_RE.findall(lowered):
        if len(word) >= 2 or word.isdigit():
            tokens.append(word)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


def fts_tokenize(text: str) -> str:
    """Space-joined token string suitable for SQLite FTS5 unicode61 indexing."""
    return " ".join(fts_tokens(text))


def build_fts_match_query(query: str, max_terms: int = 24) -> str:
    """Convert an arbitrary user query into a safe FTS5 MATCH expression, filtering stop words."""
    raw = list(dict.fromkeys(fts_tokens(query)))
    content = [tok for tok in raw if tok not in _STOP_TERMS]
    seen = (content or raw)[:max_terms]
    if not seen:
        return ""
    return " OR ".join(f'"{tok}"' for tok in seen)


def parse_time_query(query: str, duration: float) -> tuple[float, float] | None:
    """Parse explicit timestamps, relative minute spans, or positional intents from a query."""
    q = (query or "").strip()
    if not q:
        return None
    eff_dur = max(0.0, float(duration or 0.0))

    m_ts = _TIMESTAMP_RE.search(q)
    if m_ts:
        hours = int(m_ts.group(1) or 0)
        mins = int(m_ts.group(2))
        secs = int(m_ts.group(3))
        if mins < 60 and secs < 60:
            ts = float(hours * 3600 + mins * 60 + secs)
            if eff_dur <= 0 or ts <= eff_dur:
                lo = max(0.0, ts - 45.0)
                hi = min(eff_dur, ts + 75.0) if eff_dur > 0 else ts + 75.0
                return (round(lo, 1), round(hi, 1))

    if eff_dur > 60:
        m_last = _LAST_MIN_RE.search(q)
        if m_last:
            mins_val = int(m_last.group(1) or m_last.group(2))
            if 1 <= mins_val <= 60:
                return (round(max(0.0, eff_dur - mins_val * 60.0), 1), round(eff_dur, 1))
        m_first = _FIRST_MIN_RE.search(q)
        if m_first:
            mins_val = int(m_first.group(1) or m_first.group(2))
            if 1 <= mins_val <= 60:
                return (0.0, round(min(eff_dur, mins_val * 60.0), 1))

    m_cn = _CN_TIME_RE.search(q)
    if m_cn and not _LAST_MIN_RE.search(q) and not _FIRST_MIN_RE.search(q):
        mins_val = int(m_cn.group(1))
        secs_val = int(m_cn.group(2) or 0)
        ts = float(mins_val * 60 + secs_val)
        if eff_dur <= 0 or ts <= eff_dur:
            lo = max(0.0, ts - 45.0)
            hi = min(eff_dur, ts + 75.0) if eff_dur > 0 else ts + 75.0
            return (round(lo, 1), round(hi, 1))

    m_en = _EN_TIME_RE.search(q)
    if m_en and not _LAST_MIN_RE.search(q) and not _FIRST_MIN_RE.search(q):
        mins_val = int(m_en.group(1) or m_en.group(2))
        ts = float(mins_val * 60)
        if eff_dur <= 0 or ts <= eff_dur:
            lo = max(0.0, ts - 45.0)
            hi = min(eff_dur, ts + 75.0) if eff_dur > 0 else ts + 75.0
            return (round(lo, 1), round(hi, 1))

    if eff_dur > 60:
        ql = q.lower()
        if any(k in ql for k in _ENDING_CUES):
            return (round(eff_dur * 0.65, 1), round(eff_dur, 1))
        if any(k in ql for k in _OPENING_CUES):
            return (0.0, round(eff_dur * 0.35, 1))
        if any(k in ql for k in _MIDDLE_CUES):
            return (round(eff_dur * 0.30, 1), round(eff_dur * 0.70, 1))
    return None


def _parse_description_chapters(description: str, max_end: float) -> list[tuple[float, str]]:
    anchors: list[tuple[float, str]] = []
    seen_ts: set[int] = set()
    for raw_line in (description or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _TIMESTAMP_RE.search(line)
        if not m:
            continue
        hours = int(m.group(1) or 0)
        mins = int(m.group(2))
        secs = int(m.group(3))
        if mins >= 60 or secs >= 60:
            continue
        ts = float(hours * 3600 + mins * 60 + secs)
        if ts > max_end or int(ts) in seen_ts:
            continue
        label = _TIMESTAMP_RE.sub("", line).strip(" -–—|:：[]()【】\t")[:60]
        seen_ts.add(int(ts))
        anchors.append((ts, label or f"Chapter @{int(ts)}s"))
    anchors.sort(key=lambda pair: pair[0])
    return anchors


def _cosine_counter(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = a.keys() & b.keys()
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _extract_chapter_keywords(chapter_texts: list[str], top_k: int = 4) -> list[list[str]]:
    """Extract distinctive chapter keywords via lightweight TF-IDF across chapters."""
    counters = [Counter(t for t in fts_tokens(txt) if t not in _STOP_TERMS and len(t) >= 2) for txt in chapter_texts]
    n_docs = max(1, len(counters))
    df: Counter[str] = Counter()
    for c in counters:
        for term in c:
            df[term] += 1

    results: list[list[str]] = []
    for c in counters:
        scored: list[tuple[float, str]] = []
        for term, tf in c.items():
            idf = math.log((n_docs + 1.0) / (df[term] + 0.5)) + 1.0
            scored.append((tf * idf, term))
        scored.sort(key=lambda pair: (pair[0], len(pair[1])), reverse=True)
        picked: list[str] = []
        for _, term in scored:
            if any(term in existing or existing in term for existing in picked):
                continue
            picked.append(term)
            if len(picked) >= top_k:
                break
        results.append(picked)
    return results


def build_topic_chapters(
    segments: list[dict[str, Any]],
    *,
    description: str = "",
    duration: float = 0.0,
    min_seconds: int = 60,
    max_seconds: int = 240,
    overlap_seconds: int = 15,
    transition_times: list[float] | None = None,
) -> list[dict[str, Any]]:
    """Build semantic topic chapters via description anchors or unsupervised TextTiling."""
    if not segments:
        return []

    norm_segs = [
        {
            "start": float(s.get("start_seconds") if s.get("start_seconds") is not None else s.get("from", 0.0)),
            "end": float(s.get("end_seconds") if s.get("end_seconds") is not None else s.get("to", 0.0)),
            "text": str(s.get("text") if s.get("text") is not None else s.get("content", "")).strip(),
        }
        for s in segments
    ]
    norm_segs.sort(key=lambda s: s["start"])
    max_end = max(float(duration or 0.0), norm_segs[-1]["end"])
    if max_end <= 0:
        return []

    desc_anchors = _parse_description_chapters(description, max_end)
    if len(desc_anchors) >= 2:
        spans: list[tuple[float, float, str]] = []
        if desc_anchors[0][0] >= 30.0:
            spans.append((0.0, desc_anchors[0][0], "Opening"))
        for idx, (start_t, label) in enumerate(desc_anchors):
            end_t = desc_anchors[idx + 1][0] if idx + 1 < len(desc_anchors) else max_end
            if end_t > start_t:
                spans.append((start_t, end_t, label))
        return _materialize_chapters(norm_segs, spans, overlap_seconds=overlap_seconds, source="description")

    if max_end <= max_seconds:
        return _materialize_chapters(
            norm_segs, [(0.0, max_end, "")], overlap_seconds=overlap_seconds, source="texttiling"
        )

    block_size = 30.0
    blocks: list[dict[str, Any]] = []
    cur_start = 0.0
    while cur_start < max_end:
        cur_end = min(max_end, cur_start + block_size)
        in_blk = [s for s in norm_segs if s["end"] >= cur_start and s["start"] <= cur_end]
        tokens = Counter(
            t for s in in_blk for t in fts_tokens(s["text"]) if t not in _STOP_TERMS
        )
        gap = 0.0
        if blocks and in_blk and blocks[-1]["last_end"] > 0:
            gap = max(0.0, in_blk[0]["start"] - blocks[-1]["last_end"])
        blocks.append(
            {
                "start": cur_start,
                "end": cur_end,
                "tokens": tokens,
                "gap": gap,
                "last_end": in_blk[-1]["end"] if in_blk else (blocks[-1]["last_end"] if blocks else 0.0),
            }
        )
        cur_start += block_size

    n_blocks = len(blocks)
    sims: list[float] = [1.0] * n_blocks
    for i in range(1, n_blocks):
        left = blocks[i - 1]["tokens"] + (blocks[i - 2]["tokens"] if i >= 2 else Counter())
        right = blocks[i]["tokens"] + (blocks[i + 1]["tokens"] if i + 1 < n_blocks else Counter())
        sims[i] = _cosine_counter(left, right)

    trans = [float(t) for t in (transition_times or [])]
    depths: list[float] = [0.0] * n_blocks
    for i in range(1, n_blocks):
        left_peak = max(sims[max(0, i - 2) : i + 1])
        right_peak = max(sims[i : min(n_blocks, i + 3)])
        depth = max(0.0, (left_peak - sims[i]) + (right_peak - sims[i]))
        if blocks[i]["gap"] >= 3.0:
            depth += 0.25
        if any(abs(blocks[i]["start"] - t) <= 15.0 for t in trans):
            depth += 0.25
        depths[i] = depth

    target_seconds = 180.0
    boundaries: list[float] = [0.0]
    last_b = 0.0
    while max_end - last_b > max_seconds:
        lo_t = last_b + min_seconds
        hi_t = min(max_end - 45.0, last_b + max_seconds)
        cand_indices = [i for i in range(1, n_blocks) if lo_t <= blocks[i]["start"] <= hi_t]
        if not cand_indices:
            next_b = min(max_end, last_b + target_seconds)
        else:
            best_i = max(cand_indices, key=lambda idx: depths[idx])
            if depths[best_i] >= 0.15:
                next_b = blocks[best_i]["start"]
            else:
                ideal = min(hi_t, last_b + target_seconds)
                best_i = min(cand_indices, key=lambda idx: abs(blocks[idx]["start"] - ideal))
                next_b = blocks[best_i]["start"]
            nearest = min(norm_segs, key=lambda s: abs(s["start"] - next_b))
            if abs(nearest["start"] - next_b) <= 12.0:
                next_b = nearest["start"]
        if next_b <= last_b + 30.0:
            next_b = min(max_end, last_b + target_seconds)
        boundaries.append(next_b)
        last_b = next_b
    boundaries.append(max_end)

    spans = [(boundaries[i], boundaries[i + 1], "") for i in range(len(boundaries) - 1)]
    return _materialize_chapters(norm_segs, spans, overlap_seconds=overlap_seconds, source="texttiling")


def _materialize_chapters(
    norm_segs: list[dict[str, Any]],
    spans: list[tuple[float, float, str]],
    *,
    overlap_seconds: int,
    source: str,
) -> list[dict[str, Any]]:
    raw_entries: list[tuple[int, float, float, str, list[dict[str, Any]]]] = []
    for idx, (s_start, s_end, title) in enumerate(spans):
        c_start = max(0.0, s_start - (overlap_seconds if idx > 0 else 0))
        in_chunk = [seg for seg in norm_segs if seg["end"] >= c_start and seg["start"] <= s_end]
        if not in_chunk:
            continue
        raw_entries.append((len(raw_entries), c_start, s_end, title, in_chunk))

    texts = [" ".join(seg["text"] for seg in entry[4]) for entry in raw_entries]
    kw_lists = _extract_chapter_keywords(texts, top_k=3) if raw_entries else []

    chapters: list[dict[str, Any]] = []
    for pos, (c_idx, c_start, c_end, title, in_chunk) in enumerate(raw_entries):
        kws = kw_lists[pos] if pos < len(kw_lists) else []
        preview = " ".join(seg["text"] for seg in in_chunk[:3])[:70]
        entry: dict[str, Any] = {
            "chunk": c_idx,
            "start": int(c_start),
            "end": int(c_end),
            "segments": len(in_chunk),
            "keywords": kws,
            "preview": preview,
            "boundary_source": source,
        }
        if title:
            entry["title"] = title
        chapters.append(entry)
    return chapters
