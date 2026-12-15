"""Zero-dependency Clack/browse-style terminal UI for optogram setup and downloads."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def _enable_windows_ansi() -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        for handle_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return True
    except Exception:
        return False


def supports_color(stream: Any = None) -> bool:
    target = stream or sys.stderr
    if os.environ.get("NO_COLOR"):
        return False
    if not hasattr(target, "isatty") or not target.isatty():
        return False
    return _enable_windows_ansi()


def _has_posix_tty() -> bool:
    if sys.platform == "win32":
        return False
    try:
        with open("/dev/tty", "rb"):
            return True
    except OSError:
        return False


def is_interactive() -> bool:
    if not (hasattr(sys.stderr, "isatty") and sys.stderr.isatty()):
        return False
    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        return True
    return _has_posix_tty()


class Style:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.enabled else text

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)


@dataclass(frozen=True)
class Choice:
    value: str
    label: str
    badge: str = ""
    hint: str = ""


def read_key() -> str:
    """Read a single logical keypress on Windows (msvcrt) or POSIX (termios)."""
    if sys.platform == "win32":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            code = msvcrt.getwch()
            return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(code, "")
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == " ":
            return "SPACE"
        if ch == "\x1b":
            return "ESC"
        return ch.lower()

    import termios
    import tty

    tty_file = None
    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        stream = sys.stdin
    else:
        tty_file = open("/dev/tty", encoding="utf-8", errors="ignore")
        stream = tty_file
    fd = stream.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = stream.read(1)
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == " ":
            return "SPACE"
        if ch == "\x1b":
            next1 = stream.read(1)
            if next1 == "[":
                next2 = stream.read(1)
                return {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT"}.get(next2, "ESC")
            return "ESC"
        return ch.lower()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        if tty_file is not None:
            tty_file.close()


def _write(text: str) -> None:
    sys.stderr.write(text)
    sys.stderr.flush()


def _clear_lines(count: int) -> None:
    if count <= 0:
        return
    _write(f"\x1b[{count}A\r\x1b[J")


def banner(title: str, subtitle: str = "") -> None:
    st = Style(supports_color())
    line = f"{st.cyan('┌')}  {st.bold(title)}"
    if subtitle:
        line += f"  {st.dim(subtitle)}"
    _write(f"\n{line}\n{st.dim('│')}\n")


def outro(message: str, *, ok: bool = True) -> None:
    st = Style(supports_color())
    glyph = st.green("└") if ok else st.yellow("└")
    _write(f"{glyph}  {message}\n\n")


def note(title: str, lines: list[str]) -> None:
    st = Style(supports_color())
    _write(f"{st.cyan('◇')}  {st.bold(title)}\n")
    for item in lines:
        _write(f"{st.dim('│')}  {item}\n")
    _write(f"{st.dim('│')}\n")


def select_one(
    title: str,
    choices: list[Choice],
    *,
    default_index: int = 0,
    preview_fn: Callable[[str], list[str]] | None = None,
) -> str | None:
    """Interactive single-select widget (↑/↓ + Enter) with optional live preview panel."""
    st = Style(supports_color())
    if not choices:
        return None
    if not is_interactive():
        return choices[min(default_index, len(choices) - 1)].value

    idx = max(0, min(default_index, len(choices) - 1))
    rendered_lines = 0

    def render() -> int:
        buf = [
            f"{st.cyan('◆')}  {st.bold(title)}  {st.dim('(↑/↓ move · Enter confirm · q cancel)')}",
        ]
        for i, item in enumerate(choices):
            active = i == idx
            bullet = st.cyan("●") if active else st.dim("○")
            label = st.bold(item.label) if active else item.label
            badge = f"  {st.cyan(item.badge)}" if item.badge else ""
            hint = f"  {st.dim(item.hint)}" if item.hint else ""
            buf.append(f"{st.dim('│')}  {bullet} {label}{badge}{hint}")
        if preview_fn is not None:
            buf.append(f"{st.dim('│')}")
            for line in preview_fn(choices[idx].value):
                buf.append(f"{st.dim('│')}  {line}")
        text = "\n".join(buf) + "\n"
        _write(text)
        return len(buf)

    _write("\x1b[?25l")  # hide cursor
    try:
        rendered_lines = render()
        while True:
            key = read_key()
            if key in ("UP", "k"):
                idx = (idx - 1) % len(choices)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(choices)
            elif key == "ENTER":
                _clear_lines(rendered_lines)
                chosen = choices[idx]
                _write(
                    f"{st.green('◇')}  {st.bold(title)}  {st.green(chosen.label)}\n"
                    f"{st.dim('│')}\n"
                )
                return chosen.value
            elif key in ("ESC", "q"):
                _clear_lines(rendered_lines)
                _write(f"{st.yellow('◇')}  {st.bold(title)}  {st.dim('cancelled')}\n{st.dim('│')}\n")
                return None
            else:
                continue
            _clear_lines(rendered_lines)
            rendered_lines = render()
    except KeyboardInterrupt:
        _clear_lines(rendered_lines)
        return None
    finally:
        _write("\x1b[?25h")  # restore cursor


def multi_select(
    title: str,
    choices: list[Choice],
    *,
    default_selected: set[str] | None = None,
) -> list[str] | None:
    """Interactive multi-select checkbox widget (↑/↓ move, Space toggle, a all, Enter confirm)."""
    st = Style(supports_color())
    if not choices:
        return []
    selected = set(default_selected or set())
    if not is_interactive():
        return [c.value for c in choices if c.value in selected]

    idx = 0
    rendered_lines = 0

    def render() -> int:
        buf = [
            f"{st.cyan('◆')}  {st.bold(title)}  {st.dim('(↑/↓ move · Space toggle · a all · Enter confirm · q cancel)')}",
        ]
        for i, item in enumerate(choices):
            active = i == idx
            checked = item.value in selected
            pointer = st.cyan("›") if active else " "
            box = st.green("◼") if checked else st.dim("◻")
            label = st.bold(item.label) if active else item.label
            badge = f"  {st.green(item.badge) if 'detected' in item.badge else st.dim(item.badge)}" if item.badge else ""
            hint = f"  {st.dim(item.hint)}" if item.hint else ""
            buf.append(f"{st.dim('│')} {pointer} {box} {label}{badge}{hint}")
        buf.append(f"{st.dim('│')}  {st.dim(f'Selected: {len(selected)}/{len(choices)}')}")
        text = "\n".join(buf) + "\n"
        _write(text)
        return len(buf)

    _write("\x1b[?25l")
    try:
        rendered_lines = render()
        while True:
            key = read_key()
            if key in ("UP", "k"):
                idx = (idx - 1) % len(choices)
            elif key in ("DOWN", "j"):
                idx = (idx + 1) % len(choices)
            elif key == "SPACE":
                val = choices[idx].value
                if val in selected:
                    selected.remove(val)
                else:
                    selected.add(val)
            elif key == "a":
                if len(selected) == len(choices):
                    selected.clear()
                else:
                    selected = {c.value for c in choices}
            elif key == "ENTER":
                _clear_lines(rendered_lines)
                ordered = [c.value for c in choices if c.value in selected]
                summary = ", ".join(ordered) if ordered else "none"
                _write(
                    f"{st.green('◇')}  {st.bold(title)}  {st.green(summary)}\n"
                    f"{st.dim('│')}\n"
                )
                return ordered
            elif key in ("ESC", "q"):
                _clear_lines(rendered_lines)
                _write(f"{st.yellow('◇')}  {st.bold(title)}  {st.dim('cancelled')}\n{st.dim('│')}\n")
                return None
            else:
                continue
            _clear_lines(rendered_lines)
            rendered_lines = render()
    except KeyboardInterrupt:
        _clear_lines(rendered_lines)
        return None
    finally:
        _write("\x1b[?25h")


def confirm(title: str, *, default: bool = True) -> bool:
    """Interactive Y/n confirmation."""
    st = Style(supports_color())
    if not is_interactive():
        return default
    hint = "Y/n" if default else "y/N"
    _write(f"{st.cyan('◆')}  {st.bold(title)}  {st.dim(f'({hint})')} ")
    try:
        while True:
            key = read_key()
            if key == "ENTER":
                answer = default
                break
            if key == "y":
                answer = True
                break
            if key in ("n", "ESC", "q"):
                answer = False
                break
    except KeyboardInterrupt:
        answer = False
    label = st.green("Yes") if answer else st.yellow("No")
    _write(f"{label}\n{st.dim('│')}\n")
    return answer


WHISPER_MODEL_SIZES_MB: dict[str, int] = {
    "small": 460,
    "large-v3": 3000,
    "none": 0,
}


def download_manifest(
    profile: str,
    *,
    whisper_model: str = "small",
    has_uv: bool = False,
    has_python: bool = False,
    has_ffmpeg: bool = False,
    has_ytdlp: bool = False,
    has_whisper_model: bool = False,
) -> dict[str, Any]:
    """Structured breakdown of large downloads and disk usage for a portable install."""
    effective_whisper = "none" if profile == "core" else (whisper_model or "small")
    whisper_mb = 0 if (effective_whisper == "none" or has_whisper_model) else WHISPER_MODEL_SIZES_MB.get(effective_whisper, 460)
    items: list[dict[str, Any]] = [
        {
            "name": "uv bootstrap",
            "est_mb": 0 if has_uv else 15,
            "destination": "<root>/runtime/uv",
            "status": "reused (system uv)" if has_uv else "download",
        },
        {
            "name": "Isolated Python 3.12",
            "est_mb": 0 if has_python else 35,
            "destination": "<root>/runtime/python",
            "status": "reused" if has_python else "download",
        },
        {
            "name": "Core Python packages (fastmcp, httpx, Pillow, RapidOCR)",
            "est_mb": 90,
            "destination": "<root>/runtime/venv",
            "status": "download",
        },
    ]
    if profile == "full":
        items.append(
            {
                "name": "Local Whisper ASR (faster-whisper, ctranslate2, PyAV)",
                "est_mb": 180,
                "destination": "<root>/runtime/venv",
                "status": "download",
            }
        )
    items.extend(
        [
            {
                "name": "FFmpeg + FFprobe (static portable archive)",
                "est_mb": 0 if has_ffmpeg else 100,
                "destination": "<root>/bin",
                "status": "already installed" if has_ffmpeg else "download",
            },
            {
                "name": "yt-dlp (standalone portable binary)",
                "est_mb": 0 if has_ytdlp else 16,
                "destination": "<root>/bin",
                "status": "already installed" if has_ytdlp else "download",
            },
            {
                "name": (
                    f"Whisper model weights ({effective_whisper})"
                    if effective_whisper != "none"
                    else "Whisper model weights"
                ),
                "est_mb": whisper_mb,
                "destination": "<root>/cache/models/hf",
                "status": (
                    "skipped"
                    if effective_whisper == "none"
                    else ("already cached" if has_whisper_model else "download during install")
                ),
            },
        ]
    )
    total_upfront_mb = sum(int(item["est_mb"]) for item in items)
    return {
        "profile": profile,
        "whisper_model": effective_whisper,
        "total_upfront_mb": total_upfront_mb,
        "items": items,
    }


def format_download_lines(manifest: dict[str, Any]) -> list[str]:
    st = Style(supports_color())
    lines = [st.bold(f"Downloads & disk footprint (profile: {manifest['profile']}, whisper: {manifest['whisper_model']})")]
    for item in manifest["items"]:
        mb = item["est_mb"]
        size_str = f"~{mb:>4} MB" if mb > 0 else "   0 MB"
        status = item["status"]
        colored_size = st.yellow(size_str) if mb >= 80 else (st.cyan(size_str) if mb > 0 else st.dim(size_str))
        lines.append(f"{colored_size}  {item['name']}  {st.dim('[' + status + ']')}")
    lines.append(
        st.bold(f"Estimated upfront download: ~{manifest['total_upfront_mb']} MB")
        + st.dim("  (all under portable root; 0 global PATH/registry writes)")
    )
    return lines


def render_download_manifest(manifest: dict[str, Any]) -> None:
    lines = format_download_lines(manifest)
    note(lines[0], lines[1:])


def progress_bar(label: str, downloaded: int, total: int | None, *, done: bool = False) -> None:
    """Render an inline download progress bar on stderr (safe for JSON stdout)."""
    if not hasattr(sys.stderr, "isatty") or not sys.stderr.isatty():
        if done:
            mb = downloaded / (1024 * 1024)
            _write(f"Downloaded {label}: {mb:.1f} MB\n")
        return
    st = Style(supports_color())
    dl_mb = downloaded / (1024 * 1024)
    if total and total > 0:
        pct = min(100, int(downloaded * 100 / total))
        tot_mb = total / (1024 * 1024)
        filled = int(20 * pct / 100)
        bar = "█" * filled + "░" * (20 - filled)
        status_icon = st.green("✓") if done else st.cyan("↓")
        line = f"\r{st.dim('│')}  {status_icon} {st.cyan(label):<24} [{st.green(bar)}] {pct:3d}%  {dl_mb:6.1f}/{tot_mb:6.1f} MB"
    else:
        line = f"\r{st.dim('│')}  {st.cyan(label):<24} {dl_mb:.1f} MB"
    if done:
        _write(line + "\n")
    else:
        _write(line)


def simulate_download_progress(manifest: dict[str, Any], *, seconds_per_item: float = 5.0) -> bool:
    """Animate simulated download progress in interactive preview mode (no network/disk I/O)."""
    if not is_interactive():
        return True
    st = Style(supports_color())
    _write(f"{st.cyan('◇')}  {st.bold('Simulating download & install progress')}  {st.dim('(preview only · Ctrl+C to stop)')}\n")
    steps = max(1, int(round(seconds_per_item * 10)))
    step_sleep = seconds_per_item / steps
    _write("\x1b[?25l")
    try:
        for item in manifest["items"]:
            mb = int(item["est_mb"])
            short_name = str(item["name"]).split("(")[0].strip()[:22]
            if mb <= 0:
                status_text = item["status"]
                _write(f"{st.dim('│')}  {st.dim('·')} {st.dim(f'{short_name:<24} {status_text}')}\n")
                continue
            total_bytes = mb * 1024 * 1024
            for step in range(1, steps + 1):
                downloaded = int(total_bytes * step / steps)
                progress_bar(short_name, downloaded, total_bytes, done=(step == steps))
                if step < steps:
                    time.sleep(step_sleep)
        _write(f"{st.dim('│')}\n")
        return True
    except KeyboardInterrupt:
        _write(f"\n{st.dim('│')}\n")
        return False
    finally:
        _write("\x1b[?25h")
