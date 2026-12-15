from __future__ import annotations

import io
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import segno

from ..paths import Paths
from .client import USER_AGENT
from .credentials import CredentialError, CredentialStore

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"


def _make_qr_svg(qr_url: str) -> str:
    buf = io.BytesIO()
    segno.make(qr_url, error="m").save(
        buf, kind="svg", scale=6, border=4, xmldecl=False, omitsize=True
    )
    return buf.getvalue().decode("utf-8")


def _render_qr_page(svg: str, token: str) -> bytes:
    html_doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>optogram 扫码授权</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    display: flex; align-items: center; justify-content: center;
    min-height: 100vh; margin: 0; background: #f7f7f7; color: #111;
  }}
  .box {{
    background: #fff; border: 1px solid #d4d4d4; padding: 28px 32px;
    text-align: center; width: 300px;
  }}
  h1 {{ margin: 0 0 18px; font-size: 14px; font-weight: 600; letter-spacing: 0.02em; }}
  .qr {{ display: flex; justify-content: center; margin: 0 auto 14px; min-height: 220px; align-items: center; }}
  .qr svg {{ display: block; width: 220px; height: 220px; }}
  .status {{ font-size: 12px; color: #555; min-height: 18px; }}
  .actions {{ display: flex; gap: 8px; margin-top: 18px; }}
  button {{
    flex: 1; background: #fff; color: #222; border: 1px solid #ccc;
    padding: 7px 0; font-size: 12px; cursor: pointer;
  }}
  button:hover {{ background: #f0f0f0; border-color: #999; }}
  button:disabled {{ opacity: 0.4; cursor: default; }}
</style>
</head>
<body>
  <div class="box">
    <h1>optogram 扫码授权</h1>
    <div class="qr" id="qr">{svg}</div>
    <div class="status" id="st">等待扫码</div>
    <div class="actions" id="act">
      <button type="button" onclick="dismiss('later')">下次再说</button>
      <button type="button" onclick="dismiss('never')">不再提醒</button>
    </div>
  </div>
<script>
let qrVersion = 1;
function finish(text) {{
  document.getElementById('st').textContent = text;
  document.getElementById('qr').innerHTML = '';
  document.getElementById('act').style.display = 'none';
  clearInterval(timer);
}}
async function dismiss(mode) {{
  for (const b of document.querySelectorAll('button')) b.disabled = true;
  try {{
    await fetch('/dismiss?t={token}&mode=' + mode, {{ method: 'POST' }});
  }} catch (_) {{}}
  finish(mode === 'never' ? '已关闭提醒' : '已跳过');
}}
async function pollStatus() {{
  try {{
    const res = await fetch('/status?t={token}');
    if (!res.ok) {{ finish('已失效'); return; }}
    const data = await res.json();
    if (data.version && data.version !== qrVersion) {{
      qrVersion = data.version;
      const qrRes = await fetch('/qr?t={token}');
      if (qrRes.ok) document.getElementById('qr').innerHTML = await qrRes.text();
    }}
    if (data.state === 'waiting') document.getElementById('st').textContent = '等待扫码';
    if (data.state === 'scanned') document.getElementById('st').textContent = '已扫码，请确认';
    if (data.state === 'succeeded') finish('授权成功');
    if (data.state === 'dismissed') finish('已跳过');
    if (data.state === 'muted') finish('已关闭提醒');
    if (data.state === 'expired' || data.state === 'failed') finish('已失效');
  }} catch (_) {{
    finish('已失效');
  }}
}}
const timer = setInterval(pollStatus, 1200);
document.addEventListener('visibilitychange', () => {{
  if (document.visibilityState === 'visible') pollStatus();
}});
</script>
</body>
</html>"""
    return html_doc.encode("utf-8")


def _extract_cookies_from_poll(response: httpx.Response, data: dict[str, Any]) -> str:
    found: dict[str, str] = {}
    for name in ("SESSDATA", "DedeUserID"):
        val = response.cookies.get(name)
        if val:
            found[name] = val
    redirect_url = str(data.get("url") or "")
    if redirect_url:
        parsed = parse_qs(urlparse(redirect_url).query)
        for name in ("SESSDATA", "DedeUserID"):
            if name not in found and parsed.get(name):
                found[name] = parsed[name][0]
    if not found.get("SESSDATA"):
        raise CredentialError("Bilibili QR login succeeded but SESSDATA was not returned")
    return "; ".join(f"{k}={v}" for k, v in found.items())


def _generate_qr(client: httpx.Client, headers: dict[str, str]) -> tuple[str, str]:
    gen = client.get(QR_GENERATE_URL, headers=headers).json()
    if gen.get("code") != 0:
        raise CredentialError(f"QR generate failed: {gen.get('message') or gen.get('code')}")
    gen_data = gen.get("data") or {}
    qr_url = str(gen_data.get("url") or "")
    qr_key = str(gen_data.get("qrcode_key") or "")
    if not qr_url or not qr_key:
        raise CredentialError("QR generate returned empty url or qrcode_key")
    return qr_url, qr_key


def _create_qr_session(
    paths: Paths,
    timeout_seconds: int | None = None,
    auto_subtitle: bool = True,
    url_file: Path | None = None,
    require_heartbeat: bool = False,
    open_grace_seconds: float = 30.0,
    idle_shutdown_seconds: float = 45.0,
    poll_interval_seconds: float = 2.5,
) -> tuple[str, threading.Thread, dict[str, Any]]:
    headers = {"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"}
    with httpx.Client(timeout=8, follow_redirects=False) as client:
        qr_url, qr_key = _generate_qr(client, headers)

    token = secrets.token_urlsafe(16)
    lock = threading.Lock()
    stop_event = threading.Event()
    started_at = time.time()
    holder: dict[str, Any] = {
        "svg": _make_qr_svg(qr_url),
        "qr_key": qr_key,
        "version": 1,
        "state": "waiting",
        "client_seen_at": None,
    }
    outcome: dict[str, Any] = {"logged_in": False, "reason": "pending", "qr_burned": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def _authorized(self) -> tuple[str, dict[str, list[str]]] | None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if qs.get("t", [""])[0] != token:
                self.send_response(403)
                self.end_headers()
                return None
            return parsed.path, qs

        def do_GET(self) -> None:  # noqa: N802
            auth = self._authorized()
            if auth is None:
                return
            path, _qs = auth
            if path == "/":
                with lock:
                    holder["client_seen_at"] = time.time()
                    body = _render_qr_page(holder["svg"], token) if holder["svg"] else b""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/qr":
                with lock:
                    holder["client_seen_at"] = time.time()
                    svg = holder["svg"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(svg)
                return
            if path == "/status":
                with lock:
                    holder["client_seen_at"] = time.time()
                    payload = {"state": holder["state"], "version": holder["version"]}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            auth = self._authorized()
            if auth is None:
                return
            path, qs = auth
            if path == "/dismiss":
                mode = qs.get("mode", ["later"])[0]
                if mode == "never":
                    CredentialStore(paths).set_qr_prompt_disabled(True)
                    with lock:
                        holder["state"] = "muted"
                        holder["svg"] = ""
                    outcome.update({"logged_in": False, "reason": "muted", "qr_burned": True})
                else:
                    with lock:
                        holder["state"] = "dismissed"
                        holder["svg"] = ""
                    outcome.update({"logged_in": False, "reason": "dismissed", "qr_burned": True})
                stop_event.set()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(404)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    local_url = f"http://127.0.0.1:{port}/?t={token}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if url_file is not None:
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.write_text(local_url, encoding="utf-8")

    def poll_loop() -> None:
        deadline = None if timeout_seconds is None else (time.time() + max(30, timeout_seconds))
        try:
            with httpx.Client(timeout=15, follow_redirects=False) as poll_client:
                while not stop_event.is_set() and (deadline is None or time.time() < deadline):
                    if require_heartbeat:
                        with lock:
                            seen = holder["client_seen_at"]
                        now = time.time()
                        if seen is None:
                            if now - started_at > open_grace_seconds:
                                outcome.update({"logged_in": False, "reason": "unopened", "qr_burned": True})
                                return
                            stop_event.wait(0.5)
                            continue
                        if now - seen > idle_shutdown_seconds:
                            outcome.update({"logged_in": False, "reason": "tab_closed", "qr_burned": True})
                            return
                    with lock:
                        current_key = holder["qr_key"]
                    try:
                        resp = poll_client.get(
                            QR_POLL_URL, params={"qrcode_key": current_key}, headers=headers
                        )
                        payload = resp.json()
                    except Exception:
                        stop_event.wait(poll_interval_seconds)
                        continue
                    data = payload.get("data") or {}
                    code = data.get("code")
                    if code == 0:
                        cookie_str = _extract_cookies_from_poll(resp, data)
                        store = CredentialStore(paths)
                        store.set_cookie(cookie_str)
                        store.set_auto_subtitle(auto_subtitle)
                        with lock:
                            holder["state"] = "succeeded"
                            holder["svg"] = ""
                        stop_event.wait(1.5)
                        outcome.update(
                            {
                                "logged_in": True,
                                "reason": "ok",
                                "storage": store.status()["storage"],
                                "auto_subtitle": store.auto_subtitle_enabled(),
                                "plaintext_displayed": False,
                                "qr_burned": True,
                            }
                        )
                        return
                    if code == 86090:
                        with lock:
                            holder["state"] = "scanned"
                    elif code == 86038:
                        if deadline is None:
                            try:
                                new_url, new_key = _generate_qr(poll_client, headers)
                                with lock:
                                    holder["qr_key"] = new_key
                                    holder["svg"] = _make_qr_svg(new_url)
                                    holder["version"] += 1
                                    holder["state"] = "waiting"
                            except Exception:
                                stop_event.wait(5.0)
                            continue
                        with lock:
                            holder["state"] = "expired"
                            holder["svg"] = ""
                        stop_event.wait(1.0)
                        outcome.update({"logged_in": False, "reason": "qr_expired", "qr_burned": True})
                        return
                    stop_event.wait(poll_interval_seconds)
            if not stop_event.is_set():
                with lock:
                    holder["state"] = "expired"
                    holder["svg"] = ""
                outcome.update({"logged_in": False, "reason": "timeout", "qr_burned": True})
        except Exception as error:
            with lock:
                holder["state"] = "failed"
                holder["svg"] = ""
            outcome.update({"logged_in": False, "reason": str(error), "qr_burned": True})
        finally:
            with lock:
                holder["svg"] = ""
            server.shutdown()
            server.server_close()
            if url_file is not None:
                try:
                    url_file.unlink(missing_ok=True)
                except OSError:
                    pass

    poller = threading.Thread(target=poll_loop, daemon=True)
    poller.start()
    return local_url, poller, outcome


def start_qr_login_background(
    paths: Paths,
    timeout_seconds: int | None = None,
    auto_subtitle: bool = True,
) -> str | None:
    """Start a non-blocking, heartbeat-gated QR login server; stops immediately when tab is closed or unopened."""
    try:
        local_url, _poller, _outcome = _create_qr_session(
            paths,
            timeout_seconds=timeout_seconds,
            auto_subtitle=auto_subtitle,
            require_heartbeat=True,
        )
        return local_url
    except Exception:
        return None


def login_with_qr(
    paths: Paths,
    timeout_seconds: int | None = 180,
    auto_subtitle: bool = True,
    url_file: Path | None = None,
) -> dict[str, Any]:
    """Blocking CLI wrapper: waits until QR scan completes, is dismissed, or times out."""
    _local_url, poller, outcome = _create_qr_session(
        paths,
        timeout_seconds=timeout_seconds,
        auto_subtitle=auto_subtitle,
        url_file=url_file,
    )
    poller.join()
    return outcome
