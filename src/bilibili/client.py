from __future__ import annotations

import hashlib
import html
import re
import time
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

import httpx

from .credentials import CredentialError, CredentialStore

BVID_PATTERN = re.compile(r"BV[0-9A-Za-z]{10}")
CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0 Safari/537.36"
)
RISK_HTTP_STATUSES = {412, 429}
RISK_BILI_CODES = {-352, -412}
SUBTITLE_COOKIE_RETRY_HOSTS = {"aisubtitle.hdslb.com", "i0.hdslb.com", "api.bilibili.com"}
MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


class BiliError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def clean_text(value: object, limit: int = 1000) -> str:
    text = html.unescape(CONTROL_PATTERN.sub("", str(value or ""))).strip()
    return text[:limit]


def extract_bvid(value: str) -> str | None:
    match = BVID_PATTERN.search(value)
    return match.group(0) if match else None


def _parse_duration(value: object) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    parts = str(value or "0").split(":")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return 0
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    return 0


def _int_metric(value: object) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass
class FetchResult:
    data: dict[str, Any]
    credential_used: bool


AuditCallback = Callable[[str, str, bool, dict[str, Any]], None]


class BiliClient:
    def __init__(
        self,
        credentials: CredentialStore,
        audit: AuditCallback | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.credentials = credentials
        self.audit = audit or (lambda *_: None)
        self.transport = transport
        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_keys_at = 0.0

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(25, connect=10),
            follow_redirects=False,
            transport=self.transport,
            headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"},
        )

    async def resolve_bvid(self, source: str) -> str:
        direct = extract_bvid(source)
        if direct:
            return direct
        candidate = source.strip()
        if not candidate.startswith(("http://", "https://")):
            candidate = "https://" + candidate
        parsed = urlparse(candidate)
        if parsed.hostname not in {"b23.tv", "www.b23.tv"}:
            raise BiliError("invalid_source", "Expected a BV ID, Bilibili URL, or b23.tv URL")
        allowed_hosts = {
            "b23.tv",
            "www.b23.tv",
            "bilibili.com",
            "www.bilibili.com",
            "m.bilibili.com",
        }
        async with self._client() as client:
            for _ in range(6):
                response = await client.get(candidate)
                direct = extract_bvid(str(response.url))
                if direct:
                    return direct
                if response.status_code not in {301, 302, 303, 307, 308}:
                    response.raise_for_status()
                    resolved = extract_bvid(response.text[:20000])
                    if resolved:
                        return resolved
                    raise BiliError("resolve_failed", "The short URL did not resolve to a BV ID")
                location = response.headers.get("location")
                if not location:
                    raise BiliError("resolve_failed", "The short URL returned an empty redirect")
                candidate = urljoin(str(response.url), location)
                if urlparse(candidate).hostname not in allowed_hosts:
                    raise BiliError("unsafe_redirect", "The short URL redirected outside Bilibili")
        raise BiliError("resolve_failed", "The short URL exceeded the redirect limit")

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, Any],
        purpose: str,
        credential: bool,
        session_id: str,
        referer: str | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = referer
        if credential:
            scope_arg = purpose if purpose in CredentialStore.ALL_SCOPES else None
            health = (
                self.credentials.health(scope=scope_arg)
                if hasattr(self.credentials, "health")
                else {}
            )
            if health.get("expired"):
                raise BiliError(
                    "credential_expired",
                    "Stored Bilibili credential has expired; re-authenticate with credential login-qr.",
                )
            if health.get("cooldown_active"):
                raise BiliError(
                    "credential_cooldown",
                    f"Credential requests are cooling down ({health.get('cooldown_remaining_s', 0)}s remaining).",
                )
            try:
                headers["Cookie"] = self.credentials.cookie_header(purpose)
            except CredentialError as error:
                raise BiliError("credential_unavailable", str(error)) from error
        try:
            async with self._client() as client:
                response = await client.get(url, params=params, headers=headers)
                if credential and response.status_code == 401:
                    if hasattr(self.credentials, "mark_expired"):
                        self.credentials.mark_expired()
                    raise BiliError(
                        "credential_expired",
                        "Stored Bilibili credential returned HTTP 401; re-authenticate with credential login-qr.",
                    )
                if credential and response.status_code in RISK_HTTP_STATUSES:
                    if hasattr(self.credentials, "mark_cooldown"):
                        self.credentials.mark_cooldown(1800, scope=scope_arg)
                    raise BiliError(
                        "credential_cooldown",
                        f"Bilibili returned HTTP {response.status_code}; cooling down credential requests for 30 minutes.",
                    )
                response.raise_for_status()
                payload = response.json()
        except BiliError:
            raise
        except (httpx.HTTPError, ValueError) as error:
            raise BiliError("bilibili_network", f"Bilibili request failed: {error}") from error
        self.audit(
            session_id,
            purpose,
            credential,
            {"endpoint": urlparse(url).path, "http_status": response.status_code},
        )
        if not isinstance(payload, dict):
            raise BiliError("bilibili_response", "Bilibili returned a non-object response")
        if credential and payload.get("code") in {-101, -401}:
            if hasattr(self.credentials, "mark_expired"):
                self.credentials.mark_expired()
            raise BiliError(
                "credential_expired",
                f"Stored Bilibili credential is expired (code {payload.get('code')}); re-authenticate with credential login-qr.",
            )
        if credential and payload.get("code") in RISK_BILI_CODES:
            if hasattr(self.credentials, "mark_cooldown"):
                self.credentials.mark_cooldown(1800, scope=scope_arg)
            raise BiliError(
                "credential_cooldown",
                f"Bilibili returned code {payload.get('code')}; cooling down credential requests for 30 minutes.",
            )
        return payload

    async def probe_credential(self, session_id: str) -> dict[str, Any]:
        """Actively verify stored credential via /x/web-interface/nav without exposing secrets."""
        if not self.credentials.has_cookie():
            return {"configured": False, "logged_in": False, "vip_active": False, "status": "not_configured"}
        try:
            payload = await self._get_json(
                "https://api.bilibili.com/x/web-interface/nav",
                params={},
                purpose="nav",
                credential=True,
                session_id=session_id,
            )
        except BiliError as error:
            return {
                "configured": True,
                "logged_in": False,
                "vip_active": False,
                "status": error.code,
                "message": str(error),
            }
        data = payload.get("data") or {}
        logged_in = bool(data.get("isLogin"))
        if not logged_in:
            if hasattr(self.credentials, "mark_expired"):
                self.credentials.mark_expired()
            return {"configured": True, "logged_in": False, "vip_active": False, "status": "credential_expired"}
        return {
            "configured": True,
            "logged_in": True,
            "vip_active": int(data.get("vipStatus") or 0) == 1,
            "status": "valid",
        }

    async def _core_json(
        self,
        url: str,
        *,
        params: dict[str, Any],
        purpose: str,
        allow_credential: bool,
        session_id: str,
    ) -> FetchResult:
        payload = await self._get_json(
            url, params=params, purpose=purpose, credential=False, session_id=session_id
        )
        if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
            return FetchResult(payload["data"], False)
        if allow_credential:
            authenticated = await self._get_json(
                url, params=params, purpose=purpose, credential=True, session_id=session_id
            )
            if authenticated.get("code") == 0 and isinstance(authenticated.get("data"), dict):
                return FetchResult(authenticated["data"], True)
            auth_code = authenticated.get("code")
            if auth_code in {-403, 62002, 62004}:
                msg = clean_text(authenticated.get("message") or authenticated.get("msg") or "Access denied", 300)
                raise BiliError(
                    "entitlement_required",
                    f"Account lacks access entitlement (code {auth_code}): {msg}",
                )
        code = payload.get("code", "unknown")
        message = clean_text(payload.get("message") or payload.get("msg") or "Request denied", 300)
        if code in {-403, 62002, 62004}:
            raise BiliError(
                "entitlement_required",
                f"Video requires member/charging entitlement (code {code}): {message}",
            )
        raise BiliError("bilibili_api", f"Bilibili API {code}: {message}")

    async def metadata(
        self,
        bvid: str,
        page: int,
        allow_credential: bool,
        session_id: str,
    ) -> dict[str, Any]:
        if page < 1:
            raise BiliError("invalid_page", "Page numbers start at 1")
        result = await self._core_json(
            "https://api.bilibili.com/x/web-interface/view",
            params={"bvid": bvid},
            purpose="metadata",
            allow_credential=allow_credential,
            session_id=session_id,
        )
        data = result.data
        pages = data.get("pages") or []
        if not pages or page > len(pages):
            raise BiliError("invalid_page", f"Page {page} does not exist for {bvid}")
        selected = pages[page - 1]
        owner = data.get("owner") or {}
        stat = data.get("stat") or {}
        rights = data.get("rights") or {}
        is_member_exclusive = bool(
            data.get("is_upower_exclusive")
            or rights.get("arc_pay")
            or rights.get("ugc_pay")
        )
        copyright_code = data.get("copyright")
        copyright_label = (
            "original" if copyright_code == 1 else ("repost" if copyright_code == 2 else "unknown")
        )
        pages_summary = [
            {
                "page": idx + 1,
                "title": clean_text(entry.get("part"), 120),
                "duration": _int_metric(entry.get("duration")),
            }
            for idx, entry in enumerate(pages[:25])
        ]
        return {
            "id": f"{bvid}_p{page}",
            "bvid": bvid,
            "aid": data.get("aid"),
            "cid": selected.get("cid"),
            "page": page,
            "page_count": len(pages),
            "pages_summary": pages_summary,
            "title": clean_text(data.get("title"), 500),
            "part_title": clean_text(selected.get("part"), 500),
            "description": clean_text(data.get("desc"), 1600),
            "duration": selected.get("duration", data.get("duration")),
            "owner": clean_text(owner.get("name"), 200),
            "owner_mid": owner.get("mid"),
            "typename": clean_text(data.get("tname") or data.get("tname_v2"), 80),
            "published_at": data.get("pubdate"),
            "copyright": copyright_label,
            "is_member_exclusive": is_member_exclusive,
            "stat": {
                "view": _int_metric(stat.get("view")),
                "like": _int_metric(stat.get("like")),
                "coin": _int_metric(stat.get("coin")),
                "favorite": _int_metric(stat.get("favorite")),
                "reply": _int_metric(stat.get("reply")),
                "share": _int_metric(stat.get("share")),
            },
            "url": f"https://www.bilibili.com/video/{bvid}?p={page}",
            "metadata_credential_used": result.credential_used,
        }

    async def transcript(
        self,
        video: dict[str, Any],
        allow_credential: bool,
        session_id: str,
    ) -> dict[str, Any]:
        url = "https://api.bilibili.com/x/player/v2"
        params = {"bvid": video["bvid"], "cid": video["cid"]}
        video_referer = f"https://www.bilibili.com/video/{video['bvid']}/"
        public = await self._get_json(
            url,
            params=params,
            purpose="subtitle",
            credential=False,
            session_id=session_id,
            referer=video_referer,
        )
        payload = public
        credential_used = False
        if allow_credential and not self._subtitle_tracks(public):
            try:
                authenticated = await self._get_json(
                    url,
                    params=params,
                    purpose="subtitle",
                    credential=True,
                    session_id=session_id,
                    referer=video_referer,
                )
            except BiliError as error:
                if error.code in {"credential_expired", "credential_cooldown"}:
                    return {
                        "status": error.code,
                        "segments": [],
                        "credential_used": False,
                        "credential_may_help": False,
                        "message": str(error),
                    }
                raise
            if self._subtitle_tracks(authenticated):
                payload = authenticated
                credential_used = True
        tracks = self._subtitle_tracks(payload)
        if not tracks:
            return {
                "status": "no_public_subtitle" if not allow_credential else "no_subtitle",
                "segments": [],
                "credential_used": False,
                "credential_may_help": not allow_credential,
            }
        track = tracks[0]
        subtitle_url = track.get("subtitle_url") or ""
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        parsed_sub = urlparse(subtitle_url)
        host = (parsed_sub.hostname or "").lower()
        if parsed_sub.scheme != "https" or not (
            host == "api.bilibili.com" or host == "hdslb.com" or host.endswith(".hdslb.com")
        ):
            return {"status": "unsupported_subtitle_url", "segments": [], "credential_used": False}
        download_credential_used = False
        try:
            async with self._client() as client:
                response = await client.get(subtitle_url, headers={"Referer": video_referer})
                if (
                    response.status_code in {401, 403}
                    and credential_used
                    and host in SUBTITLE_COOKIE_RETRY_HOSTS
                ):
                    download_credential_used = True
                    response = await client.get(
                        subtitle_url,
                        headers={
                            "Referer": video_referer,
                            "Cookie": self.credentials.cookie_header("subtitle"),
                        },
                    )
                response.raise_for_status()
                body = response.json()
        except (httpx.HTTPError, ValueError, CredentialError) as error:
            raise BiliError("subtitle_download", f"Unable to fetch subtitle track: {error}") from error
        self.audit(
            session_id,
            "subtitle_download",
            download_credential_used,
            {"host": host},
        )
        segments = []
        for item in (body.get("body") or [])[:20000]:
            content = clean_text(item.get("content"), 1000)
            if content:
                segments.append(
                    {
                        "from": float(item.get("from", 0)),
                        "to": float(item.get("to", 0)),
                        "content": content,
                    }
                )
        return {
            "status": "available" if segments else "empty_subtitle",
            "language": track.get("lan_doc") or track.get("lan"),
            "segments": segments,
            "credential_used": credential_used,
            "credential_may_help": False,
        }

    @staticmethod
    def _subtitle_tracks(payload: dict[str, Any]) -> list[dict[str, Any]]:
        data = payload.get("data") or {}
        subtitle = data.get("subtitle") or {}
        tracks = subtitle.get("subtitles") or []
        if not isinstance(tracks, list):
            return []
        return [
            t for t in tracks if isinstance(t, dict) and str(t.get("subtitle_url") or "").strip()
        ]

    async def _wbi_keys_for_signing(self, session_id: str) -> tuple[str, str]:
        if self._wbi_keys and time.time() - self._wbi_keys_at < 3600:
            return self._wbi_keys
        payload = await self._get_json(
            "https://api.bilibili.com/x/web-interface/nav",
            params={},
            purpose="metadata",
            credential=False,
            session_id=session_id,
        )
        data = payload.get("data") or {}
        images = data.get("wbi_img") or {}
        img_key = images.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
        sub_key = images.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
        if not img_key or not sub_key:
            raise BiliError("wbi_keys_unavailable", "Bilibili did not return WBI signing keys")
        self._wbi_keys = (img_key, sub_key)
        self._wbi_keys_at = time.time()
        return self._wbi_keys

    async def _sign_wbi(self, params: dict[str, Any], session_id: str) -> dict[str, Any]:
        img_key, sub_key = await self._wbi_keys_for_signing(session_id)
        raw = img_key + sub_key
        mixin_key = "".join(raw[index] for index in MIXIN_KEY_ENC_TAB)[:32]
        signed = dict(params)
        signed["wts"] = int(time.time())
        query = urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return signed

    async def search_videos(
        self,
        query: str,
        session_id: str,
        page: int = 1,
        limit: int = 20,
        order: str | None = None,
        allow_credential_fallback: bool = False,
    ) -> list[dict[str, Any]]:
        """Return lightweight Bilibili search candidates; anonymous-first with optional opt-in fallback."""
        raw_params: dict[str, Any] = {"search_type": "video", "keyword": query, "page": page}
        if order:
            raw_params["order"] = order

        def _extract_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
            data = payload.get("data") or {}
            raw_items = data.get("result") or data.get("list") or []
            if isinstance(raw_items, dict):
                raw_items = list(raw_items.values())
            items_out: list[dict[str, Any]] = []
            for item in raw_items[:limit]:
                bvid = extract_bvid(str(item.get("bvid") or item.get("id") or ""))
                if not bvid:
                    continue
                title = clean_text(re.sub(r"<[^>]+>", "", str(item.get("title") or "")), 300)
                items_out.append(
                    {
                        "bvid": bvid,
                        "aid": item.get("aid"),
                        "title": title,
                        "author": clean_text(item.get("author") or item.get("upic"), 160),
                        "author_mid": item.get("mid"),
                        "typename": clean_text(item.get("typename") or item.get("tname"), 60),
                        "duration_seconds": _parse_duration(item.get("duration")),
                        "play_count": _int_metric(item.get("play")),
                        "comment_count": _int_metric(item.get("review")),
                        "favorites_count": _int_metric(item.get("favorites")),
                        "published_at": item.get("pubdate"),
                        "description": clean_text(item.get("description"), 500),
                        "tags": clean_text(item.get("tag"), 200),
                        "url": f"https://www.bilibili.com/video/{bvid}",
                    }
                )
            return items_out

        anon_error: BiliError | None = None
        results: list[dict[str, Any]] = []
        try:
            payload = await self._get_json(
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                params=await self._sign_wbi(raw_params, session_id),
                purpose="metadata",
                credential=False,
                session_id=session_id,
            )
            if payload.get("code") == 0:
                results = _extract_items(payload)
            else:
                anon_error = BiliError(
                    "search_failed",
                    f"Bilibili search failed {payload.get('code')}: {payload.get('message') or payload.get('msg')}",
                )
        except BiliError as error:
            anon_error = error

        if results:
            return results

        can_fallback = (
            allow_credential_fallback
            and hasattr(self.credentials, "scope_enabled")
            and self.credentials.scope_enabled("search_fallback")
        )
        if can_fallback:
            try:
                auth_payload = await self._get_json(
                    "https://api.bilibili.com/x/web-interface/wbi/search/type",
                    params=await self._sign_wbi(raw_params, session_id),
                    purpose="search_fallback",
                    credential=True,
                    session_id=session_id,
                )
                if auth_payload.get("code") == 0:
                    return _extract_items(auth_payload)
            except BiliError:
                pass

        if anon_error is not None:
            raise anon_error
        return []

    async def comments(
        self,
        video: dict[str, Any],
        session_id: str,
        limit: int = 60,
        allow_credential: bool = False,
    ) -> dict[str, Any]:
        """Read public comments anonymously by default; opt-in 'comments' scope unlocks deeper pages."""
        if not video.get("aid"):
            return {"status": "unavailable", "comments": [], "message": "Missing aid"}
        use_cred = (
            allow_credential
            and hasattr(self.credentials, "scope_enabled")
            and self.credentials.scope_enabled("comments")
        )
        if use_cred:
            try:
                replies: list[dict[str, Any]] = []
                next_cursor = 0
                for _ in range(2):
                    payload = await self._get_json(
                        "https://api.bilibili.com/x/v2/reply/main",
                        params={"type": 1, "oid": video["aid"], "mode": 3, "next": next_cursor, "ps": 20},
                        purpose="comments",
                        credential=True,
                        session_id=session_id,
                    )
                    if payload.get("code") != 0:
                        break
                    data = payload.get("data") or {}
                    if next_cursor == 0:
                        top = data.get("top") or {}
                        if isinstance(top.get("upper"), dict):
                            replies.append({**top["upper"], "_pinned": True})
                        for item in data.get("top_replies") or []:
                            replies.append({**item, "_pinned": True})
                    page_items = data.get("replies") or []
                    replies.extend(page_items)
                    cursor_obj = data.get("cursor") or {}
                    if cursor_obj.get("is_end") or not page_items:
                        break
                    next_cursor = int(cursor_obj.get("next") or 0)
                    if next_cursor <= 0:
                        break
                if replies:
                    return {
                        "status": "available",
                        "comments": self._normalize_comments(replies, video.get("owner_mid"), limit),
                        "credential_used": True,
                        "message": "",
                    }
            except BiliError:
                pass

        attempts = (
            (
                "https://api.bilibili.com/x/v2/reply/main",
                {"type": 1, "oid": video["aid"], "mode": 3, "next": 0, "ps": 20},
            ),
            (
                "https://api.bilibili.com/x/v2/reply",
                {"type": 1, "oid": video["aid"], "sort": 2, "pn": 1, "ps": 20},
            ),
        )
        errors: list[str] = []
        for url, params in attempts:
            try:
                payload = await self._get_json(
                    url, params=params, purpose="comments", credential=False, session_id=session_id
                )
                if payload.get("code") != 0:
                    errors.append(str(payload.get("code")))
                    continue
                data = payload.get("data") or {}
                replies = []
                top = data.get("top") or {}
                if isinstance(top.get("upper"), dict):
                    replies.append({**top["upper"], "_pinned": True})
                for item in data.get("top_replies") or []:
                    replies.append({**item, "_pinned": True})
                replies.extend(data.get("replies") or [])
                comments = self._normalize_comments(replies, video.get("owner_mid"), limit)
                return {"status": "available", "comments": comments, "credential_used": False, "message": ""}
            except BiliError as error:
                errors.append(str(error))
        return {
            "status": "unavailable_anonymous",
            "comments": [],
            "message": "; ".join(errors)[:500],
            "credential_escalation_allowed": False,
        }

    def _normalize_comments(
        self, replies: list[dict[str, Any]], owner_mid: object, limit: int
    ) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()

        def append(item: dict[str, Any], parent_id: object = None, pinned: bool = False) -> None:
            if len(normalized) >= limit:
                return
            comment_id = str(item.get("rpid") or item.get("id") or "")
            if not comment_id or comment_id in seen:
                return
            content = clean_text((item.get("content") or {}).get("message"), 1000)
            if not content:
                return
            seen.add(comment_id)
            member = item.get("member") or {}
            control = item.get("reply_control") or {}
            normalized.append(
                {
                    "id": comment_id,
                    "parent_id": str(parent_id) if parent_id is not None else None,
                    "like_count": int(item.get("like") or 0),
                    "is_pinned": bool(pinned or item.get("_pinned")),
                    "is_up": bool(control.get("is_up")) or str(member.get("mid")) == str(owner_mid),
                    "created_at": item.get("ctime"),
                    "text": content,
                    "reply_count": int(item.get("rcount") or item.get("count") or 0),
                }
            )

        for reply in replies:
            append(reply, pinned=bool(reply.get("_pinned")))
            for child in (reply.get("replies") or [])[:2]:
                append(child, parent_id=reply.get("rpid"))
        return normalized

    async def danmaku(
        self,
        video: dict[str, Any],
        session_id: str,
        limit: int = 3000,
    ) -> dict[str, Any]:
        """Read public anonymous danmaku XML for spike detection. Never uses personal cookies."""
        cid = video.get("cid")
        if not cid:
            return {"status": "unavailable", "items": [], "count": 0, "message": "Missing cid"}
        urls = (
            f"https://comment.bilibili.com/{cid}.xml",
            f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}",
        )
        errors: list[str] = []
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://www.bilibili.com/",
            "Accept-Encoding": "gzip, deflate",
        }
        async with self._client() as client:
            for url in urls:
                try:
                    response = await client.get(url, headers=headers)
                    self.audit(session_id, "danmaku", False, {"url": url, "status": response.status_code})
                    if response.status_code != 200:
                        errors.append(f"HTTP {response.status_code}")
                        continue
                    raw = response.content
                    xml_text = self._decode_danmaku_bytes(raw)
                    items = self._parse_danmaku_xml(xml_text, limit=limit)
                    return {"status": "available", "items": items, "count": len(items), "message": ""}
                except Exception as error:
                    errors.append(str(error))
        return {
            "status": "unavailable",
            "items": [],
            "count": 0,
            "message": "; ".join(errors)[:300],
        }

    @staticmethod
    def _decode_danmaku_bytes(raw: bytes) -> str:
        if not raw:
            return ""
        if raw.lstrip().startswith(b"<"):
            return raw.decode("utf-8", errors="replace")
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS | 16, zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits).decode("utf-8", errors="replace")
            except zlib.error:
                continue
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def _parse_danmaku_xml(xml_text: str, limit: int = 3000) -> list[dict[str, Any]]:
        if not xml_text.strip():
            return []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        items: list[dict[str, Any]] = []
        for elem in root.findall("d"):
            if len(items) >= limit:
                break
            attrs = (elem.attrib.get("p") or "").split(",")
            text = clean_text(elem.text, 120)
            if not attrs or not text:
                continue
            try:
                ts = float(attrs[0])
            except ValueError:
                continue
            items.append({"time": ts, "text": text})
        items.sort(key=lambda item: item["time"])
        return items

    async def videoshot(
        self,
        video: dict[str, Any],
        session_id: str,
        max_sprites: int = 3,
    ) -> dict[str, Any]:
        """Fetch Bilibili progress-bar sprite sheets anonymously (zero video download)."""
        bvid = video.get("bvid")
        cid = video.get("cid")
        if not bvid or not cid:
            return {"status": "unavailable", "sprites": [], "index": [], "message": "Missing bvid/cid"}
        try:
            payload = await self._get_json(
                "https://api.bilibili.com/x/player/videoshot",
                params={"bvid": bvid, "cid": cid, "index": 1},
                purpose="videoshot",
                credential=False,
                session_id=session_id,
            )
        except BiliError as error:
            return {"status": "unavailable", "sprites": [], "index": [], "message": str(error)[:300]}
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            return {
                "status": "unavailable",
                "sprites": [],
                "index": [],
                "message": f"videoshot code {payload.get('code')}",
            }
        data = payload["data"]
        raw_images = data.get("image") or []
        if not isinstance(raw_images, list) or not raw_images:
            return {"status": "empty", "sprites": [], "index": [], "message": "No sprite URLs"}

        sprite_urls: list[str] = []
        for raw_url in raw_images[:max_sprites]:
            url = str(raw_url or "").strip()
            if url.startswith("//"):
                url = "https:" + url
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme == "https" and (host == "hdslb.com" or host.endswith(".hdslb.com")):
                sprite_urls.append(url)
        if not sprite_urls:
            return {"status": "unsupported_sprite_url", "sprites": [], "index": [], "message": ""}

        sprites: list[bytes] = []
        headers = {"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"}
        async with self._client() as client:
            for url in sprite_urls:
                try:
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 200 and resp.content:
                        sprites.append(resp.content)
                except httpx.HTTPError:
                    continue
        self.audit(
            session_id,
            "videoshot_sprites",
            False,
            {"requested": len(sprite_urls), "downloaded": len(sprites)},
        )
        raw_index = data.get("index") or []
        timestamps = [float(x) for x in raw_index if isinstance(x, (int, float))] if isinstance(raw_index, list) else []
        return {
            "status": "available" if sprites else "unavailable",
            "sprites": sprites,
            "index": timestamps,
            "img_x_len": int(data.get("img_x_len") or 10),
            "img_y_len": int(data.get("img_y_len") or 10),
            "img_x_size": int(data.get("img_x_size") or 160),
            "img_y_size": int(data.get("img_y_size") or 90),
            "message": "",
        }
