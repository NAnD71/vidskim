"""Knowledge-oriented video ranking, lexical matching, and diversity reranking.

Grounded in Information Retrieval & statistical estimation literature:
- Reciprocal Rank Fusion (Cormack, Clarke & Büttcher, SIGIR 2009): rank-based fusion
  RRF(d) = sum_c 1 / (k + r_c(d)) with k=60 across recall channels (totalrank, stow,
  query variants), normalized to [0, 1] here.
- Segmentation-free CJK 2-gram + ASCII matching (Nie et al., SIGIR 2000): avoids heavy
  Chinese word segmenters; combine title coverage (0.65) with title-plus-description coverage (0.35).
- Empirical Bayes (Beta-Binomial) save-rate smoothing: (fav + m * p0) / (play + m)
  with m=500 and pool-median prior p0 shrinks high-variance low-play ratios toward
  the pool prior, then maps to [0, 1] via eb / (eb + p0).
- Unit-scale [0, 1] signal fusion with uniform weights (1.0 primary, 0.5 secondary/cue,
  -1.0 hard defect, -0.5 soft defect).
- Maximal Marginal Relevance (Carbonell & Goldstein, SIGIR 1998): greedy selection
  argmax [lambda * Rel(d) - (1 - lambda) * max_{s in S} Sim(d, s)] with lambda=0.78,
  2-gram Jaccard title similarity, and a per-author diversity cap.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import urlparse

from .lexicon_loader import lexicon_frozenset, lexicon_tuple

URL_PATTERN = re.compile(r"https?://[^\s<>\"'\]\)）】》]+", re.IGNORECASE)
TIMESTAMP_PATTERN = re.compile(r"\b(?:\d{1,2}:)?\d{1,2}:\d{2}\b")
ASCII_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+#.-]{1,}")
CJK_RUN_PATTERN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")


PRIMARY_DOMAIN_SUFFIXES = lexicon_tuple("ranking", "primary_domain_suffixes")
IGNORED_LINK_HOSTS = lexicon_tuple("ranking", "ignored_link_hosts")
CLICKBAIT_MARKERS = lexicon_tuple("ranking", "clickbait_markers")
GENERIC_QUERY_TERMS = lexicon_frozenset("ranking", "generic_query_terms")
NON_KNOWLEDGE_TYPES = lexicon_tuple("ranking", "non_knowledge_types")
CREATIVE_SHORT_MARKERS = lexicon_tuple("ranking", "creative_short_markers")
TUTORIAL_MARKERS = lexicon_tuple("ranking", "tutorial_markers")
FACT_CHECK_MARKERS = lexicon_tuple("ranking", "fact_check_markers")
REVIEW_MARKERS = lexicon_tuple("ranking", "review_markers")
ANALYSIS_MARKERS = lexicon_tuple("ranking", "analysis_markers")
COMMENT_CLUE_MARKERS = lexicon_tuple("ranking", "comment_clue_markers")
COMMENT_SLOP_MARKERS = lexicon_tuple("ranking", "comment_slop_markers")

_ASCII_MARKER_PATTERNS: dict[str, re.Pattern[str]] = {}


def unique_ranked_items(items: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """A recall list ranks each identified video once, at its first occurrence."""
    seen: set[str] = set()
    for item in items:
        key = str(item.get("video_id") or item.get("bvid") or item.get("url") or "")
        if key and key not in seen:
            seen.add(key)
            yield item


def _marker_in_text(marker: str, lower_text: str) -> bool:
    """Match a marker against lowercased text with word boundaries for pure-ASCII tokens."""
    if marker.isascii():
        pat = _ASCII_MARKER_PATTERNS.get(marker)
        if pat is None:
            pat = re.compile(rf"\b{re.escape(marker.lower())}\b")
            _ASCII_MARKER_PATTERNS[marker] = pat
        return pat.search(lower_text) is not None
    return marker.lower() in lower_text


def _any_marker(markers: tuple[str, ...], text: str) -> bool:
    lower = (text or "").lower()
    return any(_marker_in_text(marker, lower) for marker in markers)


def _cjk_bigrams(text: str) -> set[str]:
    grams: set[str] = set()
    for run in CJK_RUN_PATTERN.findall(text):
        if len(run) == 1:
            continue
        if len(run) == 2:
            grams.add(run)
            continue
        for idx in range(len(run) - 1):
            grams.add(run[idx : idx + 2])
    return grams


def _ascii_tokens(text: str) -> set[str]:
    return {token.lower() for token in ASCII_TOKEN_PATTERN.findall(text)}


def _query_units(query: str) -> tuple[set[str], set[str]]:
    lower = query.lower()
    ascii_units = _ascii_tokens(lower)
    cjk_units = _cjk_bigrams(lower)
    return ascii_units, cjk_units


def lexical_relevance(query: str, title: str, description: str) -> tuple[float, float]:
    """Return (overall_relevance, title_coverage) in [0, 1] using ASCII terms + CJK 2-grams."""
    ascii_q, cjk_q = _query_units(query)
    total = len(ascii_q) + len(cjk_q)
    if total == 0:
        return 0.0, 0.0

    title_lower = title.lower()
    full_lower = f"{title_lower} {description.lower()}"
    title_ascii = _ascii_tokens(title_lower)
    full_ascii = _ascii_tokens(full_lower)
    title_cjk = _cjk_bigrams(title_lower)
    full_cjk = _cjk_bigrams(full_lower)

    ascii_title_hits = sum(1 for t in ascii_q if t in title_ascii or t in title_lower)
    ascii_full_hits = sum(1 for t in ascii_q if t in full_ascii or t in full_lower)
    cjk_title_hits = sum(1 for g in cjk_q if g in title_cjk)
    cjk_full_hits = sum(1 for g in cjk_q if g in full_cjk)

    title_cov = (ascii_title_hits + cjk_title_hits) / total
    full_cov = (ascii_full_hits + cjk_full_hits) / total
    overall = 0.65 * title_cov + 0.35 * full_cov
    return overall, title_cov


def title_similarity(title_a: str, title_b: str) -> float:
    """2-gram + ASCII token Jaccard similarity for lightweight MMR deduplication."""
    set_a = _cjk_bigrams(title_a.lower()) | _ascii_tokens(title_a.lower())
    set_b = _cjk_bigrams(title_b.lower()) | _ascii_tokens(title_b.lower())
    if not set_a or not set_b:
        return 0.0
    union = set_a | set_b
    return len(set_a & set_b) / len(union)


def extract_links(text: str) -> tuple[list[str], str]:
    """Extract external URLs and classify source_tier ('primary' | 'secondary')."""
    if not text:
        return [], "secondary"
    links: list[str] = []
    primary = False
    for match in URL_PATTERN.findall(text):
        cleaned = match.rstrip(".,;:!?，。；：！？")
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if not host or host in IGNORED_LINK_HOSTS or host.endswith(".bilibili.com"):
            continue
        if cleaned not in links:
            links.append(cleaned)
        if (
            any(
                host == suffix or host.endswith(suffix if suffix.startswith(".") else f".{suffix}")
                for suffix in PRIMARY_DOMAIN_SUFFIXES
            )
            or parsed.path.lower().endswith(".pdf")
            or host.startswith("docs.")
        ):
            primary = True
    return links[:5], ("primary" if primary else "secondary")


def has_chapters(description: str) -> bool:
    return len(TIMESTAMP_PATTERN.findall(description or "")) >= 2


def detect_clickbait(title: str) -> bool:
    if _any_marker(CLICKBAIT_MARKERS, title):
        return True
    if title.count("！") + title.count("!") >= 3:
        return True
    tokens = [t.lower() for t in ASCII_TOKEN_PATTERN.findall(title) if len(t) >= 3]
    for token in set(tokens):
        if tokens.count(token) >= 3:
            return True
    return False


def is_non_knowledge(typename: str, duration: int, title: str, description: str) -> bool:
    tname = typename or ""
    if any(marker in tname for marker in NON_KNOWLEDGE_TYPES):
        return True
    combined = f"{title} {description}"
    if duration > 0 and duration < 120:
        if _any_marker(CREATIVE_SHORT_MARKERS, combined):
            return True
        if not _any_marker((*TUTORIAL_MARKERS, *ANALYSIS_MARKERS), combined):
            return True
    return False


def infer_intent(query: str, goal: str) -> str:
    text = f"{query} {goal}"
    if _any_marker(TUTORIAL_MARKERS, text):
        return "howto"
    if _any_marker(FACT_CHECK_MARKERS, text):
        return "fact_check"
    if _any_marker(REVIEW_MARKERS, text):
        return "review"
    return "learn"


def _engagement_numerator(item: dict[str, Any]) -> int:
    """Bilibili uses favorites_count; YouTube falls back to like_count."""
    fav = int(item.get("favorites_count") or 0)
    if fav > 0 or item.get("platform", "bilibili") == "bilibili":
        return fav
    return int(item.get("like_count") or 0)


def pool_stats(pool: list[dict[str, Any]]) -> tuple[float, float, float]:
    """Derive empirical (max_rrf, prior_save_rate, max_log_play) from the query's candidate pool."""
    if not pool:
        return 0.0, 0.03, 1.0
    max_rrf = max((float(item.get("_rrf") or 0.0) for item in pool), default=0.0)
    raw_rates = [
        _engagement_numerator(item) / max(int(item.get("play_count") or 0), 1)
        for item in pool
    ]
    non_zero_rates = [r for r in raw_rates if r > 0]
    if non_zero_rates:
        prior_save_rate = max(0.005, min(0.15, statistics.median(raw_rates)))
    else:
        # Flat-playlist search (e.g. YouTube ytsearch) omits like/favorite counts; signal neutral prior
        prior_save_rate = 0.0
    max_log_play = max((math.log1p(max(0, int(item.get("play_count") or 0))) for item in pool), default=1.0)
    return max_rrf, prior_save_rate, max(max_log_play, 1.0)


def platform_pool_stats(pool: list[dict[str, Any]]) -> dict[str, tuple[float, float, float]]:
    """Normalize within each provider's recall pool; scores are not calibrated probabilities."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in pool:
        plat = str(item.get("platform") or "bilibili")
        grouped.setdefault(plat, []).append(item)
    return {plat: pool_stats(items) for plat, items in grouped.items()}


def smoothed_save_rate(favorites: int, play: int, prior_rate: float = 0.03, prior_views: int = 500) -> float:
    return (max(0, favorites) + prior_views * prior_rate) / (max(0, play) + prior_views)


def extract_comment_clues(comments: list[dict[str, Any]], max_clues: int = 2) -> dict[str, Any]:
    """Prioritize pinned, summary/errata/skip-ad comments and detect explicit slop/repost complaints."""
    scored: list[tuple[tuple[int, int], dict[str, Any]]] = []
    slop_hits = 0
    extra_links: list[str] = []
    primary_from_comments = False

    for comment in comments:
        text = str(comment.get("text") or "")
        if not text:
            continue
        likes = int(comment.get("like_count") or 0)
        is_pinned = bool(comment.get("is_pinned"))
        is_up = bool(comment.get("is_up"))

        links, tier = extract_links(text)
        if links and (is_pinned or is_up or likes >= 20):
            for link in links:
                if link not in extra_links:
                    extra_links.append(link)
            if tier == "primary":
                primary_from_comments = True

        has_clue = _any_marker(COMMENT_CLUE_MARKERS, text) or bool(
            TIMESTAMP_PATTERN.search(text)
        )
        has_slop = _any_marker(COMMENT_SLOP_MARKERS, text)
        if has_slop and likes >= 10:
            slop_hits += 1

        is_bili_promo = is_pinned and "bilibili.com/video/" in text and not links
        if is_bili_promo and not has_clue:
            continue

        if is_pinned and (links or has_clue):
            priority = 3
        elif has_clue or has_slop:
            priority = 2
        elif is_pinned and likes >= 5:
            priority = 1
        elif links and likes >= 20:
            priority = 1
        else:
            continue
        scored.append(((priority, likes), comment))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    clues = [
        {
            "is_pinned": bool(item.get("is_pinned")),
            "like_count": int(item.get("like_count") or 0),
            "text": str(item.get("text") or "")[:220],
        }
        for _, item in scored[:max_clues]
    ]
    return {
        "clues": clues,
        "extra_links": extra_links[:5],
        "primary_from_comments": primary_from_comments,
        "comment_slop_flag": slop_hits >= 1,
    }


def suggest_page_for_goal(pages: list[dict[str, Any]], goal: str) -> dict[str, Any] | None:
    if len(pages) <= 1 or not goal:
        return None
    best_score = 0.0
    best_page: dict[str, Any] | None = None
    for page in pages:
        rel, _ = lexical_relevance(goal, str(page.get("title") or ""), "")
        if rel > best_score:
            best_score = rel
            best_page = page
    if best_page and best_score >= 0.2:
        return best_page
    return None


def score_candidate(
    item: dict[str, Any],
    primary_query: str,
    goal: str,
    intent: str,
    max_rrf: float,
    *,
    prior_save_rate: float = 0.03,
    max_log_play: float = 12.5,
) -> dict[str, Any]:
    """Score a candidate and return the signals used to explain its rank."""
    del goal  # intent already summarizes query + goal
    play = int(item.get("play_count") or 0)
    comm = int(item.get("comment_count") or 0)
    duration = int(item.get("duration_seconds") or 0)
    title = str(item.get("title") or "")
    desc = str(item.get("description") or "")
    typename = str(item.get("typename") or "")

    rrf_raw = float(item.get("_rrf") or 0.0)
    rrf_norm = rrf_raw / max_rrf if max_rrf > 0 else 0.0

    primary_rel, primary_title_cov = lexical_relevance(primary_query, title, desc)
    variant_rels = [lexical_relevance(q, title, desc)[0] for q in item.get("matched_queries", [])]
    best_rel = max([primary_rel, *variant_rels], default=0.0)
    title_missed = primary_title_cov == 0.0 and primary_rel < 0.35
    query_ascii = _ascii_tokens(primary_query)
    title_lower = title.lower()
    ascii_entity_missed = bool(query_ascii) and not any(tok in title_lower for tok in query_ascii)
    spaced_terms = [
        term.strip().lower()
        for term in primary_query.split()
        if len(term.strip()) >= 2 and term.strip().lower() not in GENERIC_QUERY_TERMS
    ]
    partial_term_missed = False
    if len(spaced_terms) >= 2:
        term_hits = sum(
            1
            for term in spaced_terms
            if term in title_lower
            or (len(term) >= 3 and any(g in title_lower for g in _cjk_bigrams(term)))
        )
        partial_term_missed = term_hits < (len(spaced_terms) + 1) // 2

    play_norm = min(math.log1p(max(0, play)) / max(max_log_play, 1.0), 1.0)
    engagement = _engagement_numerator(item)
    raw_save_rate = engagement / max(play, 1)
    if prior_save_rate <= 0.0 and engagement == 0:
        # Platform search response does not expose favorites/likes (e.g. YouTube flat-playlist);
        # assign neutral 0.5 instead of penalizing candidates.
        save_norm = 0.5
    else:
        eff_prior = max(prior_save_rate, 0.005)
        save_rate_smooth = smoothed_save_rate(engagement, play, prior_rate=eff_prior)
        # Bounded relative rate: 0.5 when the smoothed rate equals the pool prior.
        save_norm = save_rate_smooth / (save_rate_smooth + eff_prior)
    comm_rate = comm / max(play, 1)

    links, source_tier = extract_links(desc)
    chapters = has_chapters(desc)
    clickbait = detect_clickbait(title)
    non_knowledge = is_non_knowledge(typename, duration, title, desc)
    has_analysis = _any_marker(ANALYSIS_MARKERS, f"{title} {desc}")

    low_density = (
        (duration >= 600 and raw_save_rate < 0.008 and clickbait)
        or (0 < duration < 300 and comm_rate >= 0.018 and source_tier != "primary")
    )

    signals: list[str] = []
    if chapters:
        signals.append("has_chapters")
    if clickbait:
        signals.append("clickbait")
    if low_density:
        signals.append("low_density_risk")

    # Primary [0, 1] signals (unit weight 1.0 each) + secondary reach (0.5)
    score = best_rel + rrf_norm + save_norm + 0.5 * play_norm

    # Intent-aligned binary structural cues (+0.5 each)
    if intent == "howto":
        structural_cues = int(chapters) + int(duration >= 480)
    elif intent == "fact_check":
        structural_cues = int(source_tier == "primary") + int(has_analysis)
    elif intent == "review":
        structural_cues = int(has_analysis)
    else:
        structural_cues = int(chapters) + int(has_analysis)
    score += 0.5 * structural_cues

    # Uniform defect penalties: -1.0 per hard defect, -0.5 per soft quality risk
    if title_missed or ascii_entity_missed or partial_term_missed:
        score -= 1.0
    if non_knowledge:
        score -= 1.0
    if clickbait:
        score -= 0.5
    if low_density:
        score -= 0.5

    return {
        "score": round(score, 4),
        "text_relevance": round(best_rel, 3),
        "title_coverage": round(primary_title_cov, 3),
        "save_rate": round(raw_save_rate, 4),
        "comment_rate": round(comm_rate, 4),
        "source_tier": source_tier,
        "extracted_links": links,
        "signals": signals,
        "non_knowledge": non_knowledge,
    }


def recommended_depth(
    item: dict[str, Any],
    metrics: dict[str, Any],
    intent: str,
) -> tuple[str, str]:
    duration = int(item.get("duration_seconds") or 0)
    signals = metrics["signals"]
    source_tier = metrics["source_tier"]

    if metrics.get("non_knowledge"):
        return "metadata", "Short or non-knowledge candidate; inspect metadata only."
    if source_tier == "primary" and duration <= 420:
        return "metadata", "Primary links available in description; check links before deeper reading."
    if "low_density_risk" in signals:
        return "comments", "Low-density or clickbait risk; inspect comments before spending transcription budget."
    if duration <= 240:
        return "metadata", "Short candidate; metadata and comments are usually sufficient."
    if intent == "howto" and duration >= 480:
        return "transcript", "Tutorial/workflow steps benefit from transcript before considering frames."
    if "has_chapters" in signals:
        return "transcript", "Structured chapters present; index transcript for targeted reading."
    if int(item.get("comment_count") or 0) >= 20:
        return "comments", "Check public comments for summary/errata clues before full transcription."
    return "transcript", "Long-form content needs transcript evidence for a dependable answer."


def select_mmr(
    scored_candidates: list[tuple[dict[str, Any], dict[str, Any]]],
    limit: int,
    max_per_author: int = 2,
    lambda_param: float = 0.78,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Greedy MMR selection with per-author cap and 2-gram title deduplication."""
    if not scored_candidates:
        return []
    pool = sorted(scored_candidates, key=lambda pair: pair[1]["score"], reverse=True)
    max_score = max(pair[1]["score"] for pair in pool)
    min_score = min(pair[1]["score"] for pair in pool)
    span = max(max_score - min_score, 1e-6)

    selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
    author_counts: dict[str, int] = {}
    remaining = list(range(len(pool)))
    max_sims = [0.0] * len(pool)

    while remaining and len(selected) < limit:
        best_idx = -1
        best_mmr = -1e9
        for idx, pool_idx in enumerate(remaining):
            item, metrics = pool[pool_idx]
            author = str(item.get("author_mid") or item.get("author") or "")
            if author and author_counts.get(author, 0) >= max_per_author:
                continue
            norm_rel = (metrics["score"] - min_score) / span
            # S grew by one title since the previous round; all earlier pairs are unchanged.
            if selected:
                max_sims[pool_idx] = max(max_sims[pool_idx], title_similarity(item["title"], selected[-1][0]["title"]))
            mmr_score = lambda_param * norm_rel - (1.0 - lambda_param) * max_sims[pool_idx]
            if mmr_score > best_mmr:
                best_mmr = mmr_score
                best_idx = idx
        if best_idx < 0:
            break
        chosen_item, chosen_metrics = pool[remaining.pop(best_idx)]
        author = str(chosen_item.get("author_mid") or chosen_item.get("author") or "")
        if author:
            author_counts[author] = author_counts.get(author, 0) + 1
        selected.append((chosen_item, chosen_metrics))

    return selected
