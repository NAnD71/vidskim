from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from typing import Any

from ..intelligence import ranking
from .formatting import format_published_date
from .usage import estimate_depth_cost, evidence_usage

_RECENCY_WINDOW_SECONDS: dict[str, int] = {
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}


def _normalize_recency(value: str | None) -> str:
    norm = (value or "any").strip().lower()
    return norm if norm in _RECENCY_WINDOW_SECONDS else "any"


def _normalize_platform(value: str | None) -> str:
    norm = (value or "bilibili").strip().lower()
    if norm in {"yt", "ytb", "youtube"}:
        return "youtube"
    if norm in {"all", "both", "multi"}:
        return "all"
    return "bilibili"


def _candidate_key(item: dict[str, Any]) -> str:
    return str(item.get("video_id") or item.get("bvid") or item.get("url") or "")


class SearchMixin:
    async def _recall_search_pool(
        self,
        session_id: str,
        query: str,
        *,
        related_queries: list[str] | None,
        page: int,
        min_duration: int | None,
        max_duration: int | None,
        recency: str = "any",
        platform: str = "bilibili",
        now: float | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        variants = list(dict.fromkeys([query, *(related_queries or [])]))[:4]
        tasks: list[Any] = []

        if platform in {"bilibili", "all"}:
            client = self._client(session_id)
            params = inspect.signature(client.search_videos).parameters
            supports_order = "order" in params
            supports_fallback = "allow_credential_fallback" in params
            allow_search_fallback = self.credentials.scope_enabled("search_fallback")

            optogram_plan: list[tuple[str, str | None]] = [(query, None)]
            if supports_order:
                optogram_plan.append((query, "stow"))
                if recency != "any":
                    optogram_plan.append((query, "pubdate"))
            for extra in variants[1:]:
                optogram_plan.append((extra, None))

            async def fetch_bili(text: str, order: str | None):
                try:
                    kwargs: dict[str, Any] = {"page": page, "limit": 20}
                    if order and supports_order:
                        kwargs["order"] = order
                    if supports_fallback and allow_search_fallback:
                        kwargs["allow_credential_fallback"] = True
                    items = await asyncio.wait_for(
                        client.search_videos(text, session_id, **kwargs),
                        timeout=20,
                    )
                    for it in items:
                        it.setdefault("platform", "bilibili")
                    return text, f"bilibili:{order or 'totalrank'}", items, None
                except Exception as error:
                    return (
                        text,
                        f"bilibili:{order or 'totalrank'}",
                        [],
                        {"platform": "bilibili", "query": text, "order": order or "totalrank", "message": str(error)},
                    )

            tasks.extend(fetch_bili(text, order) for text, order in optogram_plan)

        if platform in {"youtube", "all"}:
            yt_client = self._youtube_client(session_id)
            yt_params = inspect.signature(yt_client.search_videos).parameters
            yt_supports_recency = "recency" in yt_params
            yt_plan: list[tuple[str, str | None]] = [(query, None)]
            for extra in variants[1:3]:
                yt_plan.append((extra, None))

            async def fetch_yt(text: str, order: str | None):
                try:
                    yt_kwargs: dict[str, Any] = {"page": page, "limit": 20, "order": order}
                    if yt_supports_recency:
                        yt_kwargs["recency"] = recency
                    items = await asyncio.wait_for(
                        yt_client.search_videos(text, session_id, **yt_kwargs),
                        timeout=25,
                    )
                    return text, f"youtube:{recency if recency != 'any' else (order or 'relevance')}", items, None
                except Exception as error:
                    return (
                        text,
                        f"youtube:{recency if recency != 'any' else (order or 'relevance')}",
                        [],
                        {"platform": "youtube", "query": text, "order": order or "relevance", "message": str(error)},
                    )

            tasks.extend(fetch_yt(text, order) for text, order in yt_plan)

        fetched = await asyncio.gather(*tasks)
        errors = [error for _, _, _, error in fetched if error]
        min_pub_ts = (
            (float(now if now is not None else time.time()) - _RECENCY_WINDOW_SECONDS[recency])
            if recency in _RECENCY_WINDOW_SECONDS
            else None
        )
        merged: dict[str, dict[str, Any]] = {}
        for text, channel, items, _ in fetched:
            for rank, item in enumerate(ranking.unique_ranked_items(items), start=1):
                if min_duration is not None and item["duration_seconds"] < min_duration:
                    continue
                if max_duration is not None and item["duration_seconds"] > max_duration:
                    continue
                if min_pub_ts is not None:
                    pub = item.get("published_at")
                    try:
                        pub_ts = float(pub)
                    except (TypeError, ValueError):
                        pub_ts = 0.0
                    if pub_ts > 0:
                        if pub_ts < min_pub_ts:
                            continue
                    elif not item.get("_recency_verified"):
                        continue
                # Reciprocal Rank Fusion (Cormack et al., SIGIR 2009), k=60
                rrf_inc = 1.0 / (60.0 + rank)
                key = _candidate_key(item)
                existing = merged.get(key)
                if existing:
                    if text not in existing["matched_queries"]:
                        existing["matched_queries"].append(text)
                    if channel not in existing["_channels"]:
                        existing["_channels"].append(channel)
                    existing["_rrf"] += rrf_inc
                    for field in ("play_count", "comment_count", "favorites_count", "like_count"):
                        existing[field] = max(int(existing.get(field) or 0), int(item.get(field) or 0))
                    if not existing.get("typename") and item.get("typename"):
                        existing["typename"] = item["typename"]
                else:
                    merged[key] = {
                        **item,
                        "platform": item.get("platform") or "bilibili",
                        "matched_queries": [text],
                        "_channels": [channel],
                        "_rrf": rrf_inc,
                    }
        return list(merged.values()), errors

    async def _probe_search_candidate(
        self, session_id: str, goal: str, item: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        key = _candidate_key(item)
        try:
            opened = await asyncio.wait_for(
                self.open(
                    item["url"],
                    session_id=session_id,
                    goal=goal,
                    depth="quick",
                    allow_auto_subtitle=False,
                    anonymous_only=True,
                ),
                timeout=25,
            )
            if opened.get("error"):
                return key, {"status": "failed", "error": opened.get("error")}
            meta = opened.get("metadata") or {}
            comment_items = (opened.get("comment_planning_preview") or {}).get("items") or []
            clue_info = ranking.extract_comment_clues(comment_items, max_clues=2)
            full_desc_links, full_desc_tier = ranking.extract_links(str(meta.get("description") or ""))
            merged_links = list(dict.fromkeys([*full_desc_links, *clue_info["extra_links"]]))[:5]
            probe_primary = full_desc_tier == "primary" or clue_info["primary_from_comments"]
            stats = meta.get("stats") or {}
            payload: dict[str, Any] = {
                "status": "ok",
                "video_id": opened.get("video_id"),
                "transcript_status": (opened.get("transcript") or {}).get("status"),
                "comments_status": (opened.get("comments") or {}).get("status"),
                "copyright": meta.get("copyright"),
                "page_count": meta.get("page_count", 1),
                "credential_events": opened.get("credential_events", []),
                "_links": merged_links,
                "_primary": probe_primary,
                "_comment_slop_flag": clue_info["comment_slop_flag"],
            }
            if stats:
                if stats.get("coin_rate") is not None:
                    payload["coin_rate"] = stats.get("coin_rate")
                if stats.get("coin_like_ratio") is not None:
                    payload["coin_like_ratio"] = stats.get("coin_like_ratio")
            if meta.get("suggested_page"):
                payload["suggested_page"] = meta["suggested_page"]
            if clue_info["clues"]:
                payload["top_comment_clues"] = clue_info["clues"]
            return key, payload
        except Exception as error:
            return key, {"status": "failed", "error": str(error)}

    @staticmethod
    def _format_search_entry(
        item: dict[str, Any],
        metrics: dict[str, Any],
        probe_info: dict[str, Any] | None,
        intent: str,
        *,
        detail: bool,
    ) -> tuple[dict[str, Any], str]:
        source_tier = metrics["source_tier"]
        extracted_links = list(metrics["extracted_links"])
        signals = list(metrics["signals"])

        if probe_info and probe_info.get("status") == "ok":
            for link in probe_info.pop("_links", []):
                if link not in extracted_links:
                    extracted_links.append(link)
            if probe_info.pop("_primary", False):
                source_tier = "primary"
            if probe_info.pop("_comment_slop_flag", False) and "low_density_risk" not in signals:
                signals.append("low_density_risk")
            metrics = {**metrics, "source_tier": source_tier, "signals": signals}

        depth, reason = ranking.recommended_depth(item, metrics, intent)
        desc = str(item.get("description") or "").strip()
        has_ok_probe = bool(probe_info and probe_info.get("status") == "ok")
        published_date = format_published_date(item.get("published_at"))

        plat = str(item.get("platform") or "bilibili")
        if detail:
            compact_desc = desc[:180] + ("..." if len(desc) > 180 else "")
            entry: dict[str, Any] = {
                "platform": plat,
                "video_id": _candidate_key(item),
                **({"bvid": item["bvid"]} if plat == "bilibili" else {"external_id": item.get("external_id")}),
                "title": item["title"],
                "author": item["author"],
                "typename": item.get("typename") or "",
                "duration_seconds": item["duration_seconds"],
                "play_count": item["play_count"],
                "favorites_count": item["favorites_count"],
                "comment_count": item["comment_count"],
                "save_rate": metrics["save_rate"],
                "comment_rate": metrics["comment_rate"],
                "published_at": item.get("published_at"),
                "published": published_date,
                "description": compact_desc,
                "url": item["url"],
                "source_tier": source_tier,
                "signals": signals,
                "recommended_depth": depth,
                "recommendation_reason": reason,
                "ranking": {
                    "score": metrics["score"],
                    "text_relevance": metrics["text_relevance"],
                    "matched_queries": item["matched_queries"],
                },
            }
            if extracted_links:
                entry["extracted_links"] = extracted_links[:5]
            if probe_info:
                entry["probe"] = probe_info
            return entry, depth

        entry = {
            **({"platform": plat, "video_id": _candidate_key(item), "url": item["url"]} if plat != "bilibili" else {"bvid": item["bvid"]}),
            "title": item["title"],
            "author": item["author"],
            "duration_seconds": item["duration_seconds"],
            "play_count": item["play_count"],
            "save_rate": metrics["save_rate"],
            "recommended_depth": depth,
        }
        if published_date:
            entry["published"] = published_date
        if source_tier != "secondary":
            entry["source_tier"] = source_tier
        if signals:
            entry["signals"] = signals
        if desc and not has_ok_probe:
            entry["description"] = desc[:80] + ("..." if len(desc) > 80 else "")
        if extracted_links:
            entry["extracted_links"] = extracted_links[:5]
        if probe_info:
            compact_probe: dict[str, Any] = {"status": probe_info["status"]}
            if has_ok_probe:
                for key in (
                    "transcript_status",
                    "copyright",
                    "coin_rate",
                    "coin_like_ratio",
                    "suggested_page",
                    "top_comment_clues",
                ):
                    val = probe_info.get(key)
                    if val is not None and val != []:
                        compact_probe[key] = val
                if probe_info.get("page_count", 1) > 1:
                    compact_probe["page_count"] = probe_info["page_count"]
                if probe_info.get("comments_status") not in {None, "available"}:
                    compact_probe["comments_status"] = probe_info["comments_status"]
            elif probe_info.get("error"):
                compact_probe["error"] = probe_info["error"]
            entry["probe"] = compact_probe
        return entry, depth

    async def search(
        self,
        query: str,
        session_id: str | None = None,
        goal: str = "summary",
        related_queries: list[str] | None = None,
        limit: int = 10,
        page: int = 1,
        probe: int = 2,
        min_duration: int | None = None,
        max_duration: int | None = None,
        recency: str = "any",
        platform: str = "bilibili",
        detail: bool = False,
    ) -> dict[str, Any]:
        started = time.time()
        session_id = self.store.touch_session(session_id)
        limit = max(1, min(limit, 20))
        probe = max(0, min(probe, 5))
        recency = _normalize_recency(recency)
        platform = _normalize_platform(platform)
        intent = ranking.infer_intent(query, goal)

        pool, errors = await self._recall_search_pool(
            session_id,
            query,
            related_queries=related_queries,
            page=page,
            min_duration=min_duration,
            max_duration=max_duration,
            recency=recency,
            platform=platform,
            now=started,
        )
        stats_by_platform = ranking.platform_pool_stats(pool)
        scored_pool = []
        for item in pool:
            plat = str(item.get("platform") or "bilibili")
            max_rrf, prior_save_rate, max_log_play = stats_by_platform.get(plat, (0.0, 0.03, 1.0))
            scored_pool.append(
                (
                    item,
                    ranking.score_candidate(
                        item,
                        query,
                        goal,
                        intent,
                        max_rrf,
                        prior_save_rate=prior_save_rate,
                        max_log_play=max_log_play,
                    ),
                )
            )
        selected = ranking.select_mmr(scored_pool, limit=limit, max_per_author=2)

        probe_results = await asyncio.gather(
            *(self._probe_search_candidate(session_id, goal, item) for item, _ in selected[:probe])
        )
        probe_map = dict(probe_results)

        results: list[dict[str, Any]] = []
        used_depths: set[str] = set()
        for item, metrics in selected:
            entry, depth = self._format_search_entry(
                item, metrics, probe_map.get(_candidate_key(item)), intent, detail=detail
            )
            used_depths.add(depth)
            results.append(entry)

        probe_failures = sum(1 for value in probe_map.values() if value["status"] == "failed")
        complete = not errors and probe_failures == 0
        soft_rate_limited = len(pool) == 0 and not errors
        if soft_rate_limited:
            status = "empty_or_rate_limited"
            complete = False
        else:
            status = "ok" if complete else ("partial" if results else "error")
        rate_limit_warning = (
            "Anonymous WBI search returned 0 candidates (possible soft rate limit); "
            "pace requests or enable opt-in scope 'search_fallback'."
        )
        if detail:
            out_detail: dict[str, Any] = {
                "status": status,
                "complete": complete,
                "query_id": f"search_{uuid.uuid4().hex[:12]}",
                "query": query,
                "related_queries": related_queries or [],
                "goal": goal,
                "intent": intent,
                "platform": platform,
                "recency": recency,
                "results": results,
                "result_count": len(results),
                "candidate_count": len(pool),
                "depth_cost_guide": {depth: estimate_depth_cost(depth) for depth in sorted(used_depths)},
                "errors": errors,
                "token_usage": evidence_usage(results, started_at=started),
                "timings": {"total_ms": int((time.time() - started) * 1000)},
            }
            if soft_rate_limited:
                out_detail["warning"] = rate_limit_warning
            return out_detail
        payload_out: dict[str, Any] = {
            "status": status,
            "complete": complete,
            "query": query,
            "intent": intent,
            "results": results,
            "result_count": len(results),
            "candidate_count": len(pool),
        }
        if recency != "any":
            payload_out["recency"] = recency
        if platform != "bilibili":
            payload_out["platform"] = platform
        if soft_rate_limited:
            payload_out["warning"] = rate_limit_warning
        if errors:
            payload_out["errors"] = errors
        return self._with_usage(payload_out, started, detail=False)
