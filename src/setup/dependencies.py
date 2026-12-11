from __future__ import annotations

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import httpx

from ..paths import Paths, executable_name

FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_RELEASE_BASE = "https://ffmpeg.martin-riedl.de/redirect/latest"
FFMPEG_LINUX_BASE = "https://johnvansickle.com/ffmpeg/releases"
YTDLP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
YTDLP_RELEASE_BASE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download"


def _valid_binary(path: Path, version_arg: str = "-version") -> bool:
    try:
        result = subprocess.run(
            [str(path), version_arg],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _download_resumable(url: str, destination: Path, attempts: int = 6, *, label: str = "") -> None:
    from .tui import progress_bar

    partial = destination.with_name(destination.name + ".part")
    last_error: Exception | None = None
    for _ in range(attempts):
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        try:
            with httpx.stream(
                "GET", url, headers=headers, follow_redirects=True, timeout=600
            ) as response:
                if offset and response.status_code == 200:
                    mode = "wb"  # Server ignored Range; restart cleanly.
                    downloaded = 0
                elif response.status_code in {200, 206}:
                    mode = "ab" if offset else "wb"
                    downloaded = offset
                else:
                    response.raise_for_status()
                    mode = "wb"
                    downloaded = 0
                resp_headers = getattr(response, "headers", None) or {}
                raw_len = resp_headers.get("content-length")
                total = (downloaded + int(raw_len)) if raw_len and raw_len.isdigit() else None
                with partial.open(mode) as output:
                    for chunk in response.iter_bytes(1024 * 256):
                        output.write(chunk)
                        downloaded += len(chunk)
                        if label:
                            progress_bar(label, downloaded, total)
            if partial.stat().st_size == 0:
                raise RuntimeError("Downloaded an empty file")
            if label:
                progress_bar(label, partial.stat().st_size, partial.stat().st_size, done=True)
            os.replace(partial, destination)
            return
        except (httpx.HTTPError, OSError, RuntimeError) as error:
            last_error = error
    raise RuntimeError(f"Unable to download {url}: {last_error}")


def _unix_ffmpeg_target() -> tuple[str, str]:
    if sys.platform == "darwin":
        system = "macos"
    elif sys.platform.startswith("linux"):
        system = "linux"
    else:
        raise RuntimeError(f"Unsupported platform for portable FFmpeg: {sys.platform}")
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        architecture = "amd64"
    elif machine in {"arm64", "aarch64"}:
        architecture = "arm64"
    else:
        raise RuntimeError(f"Unsupported architecture for portable FFmpeg: {machine}")
    return system, architecture


def _make_executable(path: Path) -> None:
    if os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _extract_ffmpeg_archive(
    archive: Path, binary_dir: Path, wanted_names: set[str]
) -> dict[str, Path]:
    extracted: dict[str, Path] = {}
    with zipfile.ZipFile(archive) as zipped:
        for member in zipped.namelist():
            leaf = member.rsplit("/", 1)[-1].lower()
            if leaf in wanted_names and leaf not in extracted:
                target = binary_dir / leaf
                with zipped.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                _make_executable(target)
                extracted[leaf] = target
    missing = wanted_names - extracted.keys()
    if missing:
        raise RuntimeError(f"FFmpeg archive did not contain: {', '.join(sorted(missing))}")
    return extracted


def _extract_ffmpeg_tar(archive: Path, binary_dir: Path, wanted_names: set[str]) -> dict[str, Path]:
    extracted: dict[str, Path] = {}
    with tarfile.open(archive, mode="r:xz") as tarred:
        for member in tarred:
            leaf = member.name.rsplit("/", 1)[-1].lower()
            if member.isfile() and leaf in wanted_names and leaf not in extracted:
                source = tarred.extractfile(member)
                if source is None:
                    continue
                target = binary_dir / leaf
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                _make_executable(target)
                extracted[leaf] = target
    missing = wanted_names - extracted.keys()
    if missing:
        raise RuntimeError(f"FFmpeg archive did not contain: {', '.join(sorted(missing))}")
    return extracted


def _download_ffmpeg(binary_dir: Path) -> tuple[Path, Path]:
    ffmpeg_name = executable_name("ffmpeg")
    ffprobe_name = executable_name("ffprobe")
    if os.name == "nt":
        downloads = [
            (
                FFMPEG_URL,
                binary_dir / "ffmpeg-release-essentials.zip",
                {ffmpeg_name, ffprobe_name},
                "zip",
            )
        ]
    else:
        system, architecture = _unix_ffmpeg_target()
        if system == "linux":
            downloads = [
                (
                    f"{FFMPEG_LINUX_BASE}/ffmpeg-release-{architecture}-static.tar.xz",
                    binary_dir / f"ffmpeg-linux-{architecture}-static.tar.xz",
                    {ffmpeg_name, ffprobe_name},
                    "tar.xz",
                )
            ]
        else:
            base = f"{FFMPEG_RELEASE_BASE}/{system}/{architecture}/release"
            downloads = [
                (
                    f"{base}/{ffmpeg_name}.zip",
                    binary_dir / f"{ffmpeg_name}.zip",
                    {ffmpeg_name},
                    "zip",
                ),
                (
                    f"{base}/{ffprobe_name}.zip",
                    binary_dir / f"{ffprobe_name}.zip",
                    {ffprobe_name},
                    "zip",
                ),
            ]

    extracted: dict[str, Path] = {}
    for url, archive, wanted_names, archive_type in downloads:
        label = "+".join(sorted(n.replace(".exe", "") for n in wanted_names))
        for attempt in range(2):
            _download_resumable(url, archive, label=label)
            try:
                if archive_type == "tar.xz":
                    found = _extract_ffmpeg_tar(archive, binary_dir, wanted_names)
                else:
                    found = _extract_ffmpeg_archive(archive, binary_dir, wanted_names)
                extracted.update(found)
                archive.unlink(missing_ok=True)
                break
            except (zipfile.BadZipFile, tarfile.TarError, RuntimeError):
                archive.unlink(missing_ok=True)
                if attempt == 1:
                    raise
    return extracted[ffmpeg_name], extracted[ffprobe_name]


def _ensure_ffmpeg(paths: Paths) -> tuple[Path, Path, str]:
    binary_dir = paths.root / "bin"
    ffmpeg = binary_dir / executable_name("ffmpeg")
    ffprobe = binary_dir / executable_name("ffprobe")
    if (
        ffmpeg.exists()
        and ffprobe.exists()
        and _valid_binary(ffmpeg, "-version")
        and _valid_binary(ffprobe, "-version")
    ):
        return ffmpeg, ffprobe, "existing-portable"

    system_ffmpeg = shutil.which("ffmpeg")
    system_ffprobe = shutil.which("ffprobe")
    if system_ffmpeg and system_ffprobe:
        try:
            shutil.copy2(system_ffmpeg, ffmpeg)
            shutil.copy2(system_ffprobe, ffprobe)
            _make_executable(ffmpeg)
            _make_executable(ffprobe)
            if _valid_binary(ffmpeg, "-version") and _valid_binary(ffprobe, "-version"):
                return ffmpeg, ffprobe, "copied-existing-binary"
        except OSError:
            pass
    ffmpeg, ffprobe = _download_ffmpeg(binary_dir)
    if not _valid_binary(ffmpeg, "-version") or not _valid_binary(ffprobe, "-version"):
        raise RuntimeError("Downloaded FFmpeg binaries failed their execution check")
    return ffmpeg, ffprobe, "resumable-portable-download"


def _ytdlp_url() -> str:
    if sys.platform == "win32":
        return YTDLP_URL
    if sys.platform == "darwin":
        filename = "yt-dlp_macos"
    elif sys.platform.startswith("linux"):
        machine = platform.machine().lower()
        if machine in {"x86_64", "amd64"}:
            filename = "yt-dlp_linux"
        elif machine in {"arm64", "aarch64"}:
            filename = "yt-dlp_linux_aarch64"
        else:
            raise RuntimeError(f"Unsupported architecture for portable yt-dlp: {machine}")
    else:
        raise RuntimeError(f"Unsupported platform for portable yt-dlp: {sys.platform}")
    return f"{YTDLP_RELEASE_BASE}/{filename}"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _parse_checksum_manifest(manifest_text: str, filename: str) -> str | None:
    target = filename.strip().lower()
    for line in manifest_text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        digest = parts[0].strip().lower()
        name = parts[-1].lstrip("*").rsplit("/", 1)[-1].strip().lower()
        if name == target and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            return digest
    return None


def _verify_ytdlp_checksum(ytdlp_path: Path, filename: str) -> None:
    sums_url = f"{YTDLP_RELEASE_BASE}/SHA2-256SUMS"
    response = httpx.get(sums_url, follow_redirects=True, timeout=30)
    response.raise_for_status()
    expected = _parse_checksum_manifest(response.text, filename)
    if not expected:
        raise RuntimeError(f"Checksum entry for {filename} not found in {sums_url}")
    actual = _sha256_file(ytdlp_path)
    if actual != expected:
        ytdlp_path.unlink(missing_ok=True)
        raise RuntimeError(f"yt-dlp SHA-256 checksum mismatch for {filename}: expected {expected}, got {actual}")


def _ensure_yt_dlp(paths: Paths) -> tuple[Path, str]:
    binary_dir = paths.root / "bin"
    ytdlp = binary_dir / executable_name("yt-dlp")
    if ytdlp.exists() and _valid_binary(ytdlp, "--version"):
        return ytdlp, "existing-portable"

    system_ytdlp = shutil.which("yt-dlp")
    if system_ytdlp:
        try:
            shutil.copy2(system_ytdlp, ytdlp)
            _make_executable(ytdlp)
            if _valid_binary(ytdlp, "--version"):
                return ytdlp, "copied-existing-binary"
        except OSError:
            pass
    url = _ytdlp_url()
    filename = url.rsplit("/", 1)[-1]
    _download_resumable(url, ytdlp, label="yt-dlp")
    _verify_ytdlp_checksum(ytdlp, filename)
    _make_executable(ytdlp)
    if not _valid_binary(ytdlp, "--version"):
        raise RuntimeError("Downloaded yt-dlp binary failed its execution check")
    return ytdlp, "resumable-portable-download"


def ensure_whisper_model(paths: Paths, model_name: str) -> dict[str, Any]:
    """Download the requested faster-whisper model into the portable HF cache."""
    if not model_name or model_name == "none":
        return {"model": "none", "status": "skipped"}
    if paths.whisper_model_cached(model_name):
        return {"model": model_name, "status": "already-cached"}
    try:
        from faster_whisper import download_model
    except ImportError:
        return {"model": model_name, "status": "faster_whisper_not_installed"}

    hf_root = paths.models / "hf"
    hf_hub = hf_root / "hub"
    hf_hub.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(hf_root))
    os.environ.setdefault("HF_HUB_CACHE", str(hf_hub))
    est = "~3.0 GB" if model_name == "large-v3" else "~460 MB"
    sys.stderr.write(f"│  Downloading Whisper model '{model_name}' ({est}) -> {hf_hub}\n")
    sys.stderr.flush()
    model_path = download_model(model_name)
    return {"model": model_name, "status": "downloaded", "path": str(model_path)}


def repair_dependencies(paths: Paths, *, whisper_model: str | None = None) -> dict[str, Any]:
    """Copy or download portable binaries (and optional Whisper weights); never invoke a global package manager."""
    paths.ensure_base()
    binary_dir = paths.root / "bin"
    binary_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg, ffprobe, ffmpeg_source = _ensure_ffmpeg(paths)
    ytdlp, ytdlp_source = _ensure_yt_dlp(paths)
    result: dict[str, Any] = {
        "method": "portable-copy-or-resumable-download",
        "global_installers": False,
        "ffmpeg": str(ffmpeg),
        "ffprobe": str(ffprobe),
        "ffmpeg_source": ffmpeg_source,
        "yt_dlp": str(ytdlp),
        "yt_dlp_source": ytdlp_source,
    }
    if whisper_model is not None:
        result["whisper_model"] = ensure_whisper_model(paths, whisper_model)
    return result
