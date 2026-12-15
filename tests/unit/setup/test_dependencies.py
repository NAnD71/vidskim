import io
import os
import stat
import tarfile
import zipfile

import httpx
import pytest

from optogram.paths import Paths, executable_name
from optogram.setup.dependencies import (
    _download_ffmpeg,
    _download_resumable,
    _unix_ffmpeg_target,
    _ytdlp_url,
    repair_dependencies,
)


def test_dependency_repair_uses_only_portable_bootstraps(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    paths.ensure_base()
    calls = []

    def create(name):
        path = tmp_path / "bin" / name
        path.write_bytes(b"portable")
        return path

    def ffmpeg(_paths):
        calls.append("ffmpeg")
        return (
            create(executable_name("ffmpeg")),
            create(executable_name("ffprobe")),
            "test-portable",
        )

    def ytdlp(_paths):
        calls.append("yt-dlp")
        return create(executable_name("yt-dlp")), "test-portable"

    monkeypatch.setattr("optogram.setup.dependencies._ensure_ffmpeg", ffmpeg)
    monkeypatch.setattr("optogram.setup.dependencies._ensure_yt_dlp", ytdlp)

    result = repair_dependencies(paths)
    assert result["method"] == "portable-copy-or-resumable-download"
    assert result["global_installers"] is False
    assert calls == ["ffmpeg", "yt-dlp"]
    assert (tmp_path / "bin" / executable_name("ffmpeg")).exists()
    assert (tmp_path / "bin" / executable_name("yt-dlp")).exists()


def test_resumable_download_keeps_partial_data_after_disconnect(tmp_path, monkeypatch):
    calls = []

    class Response:
        def __init__(self, status, chunks, fail=False):
            self.status_code = status
            self.chunks = chunks
            self.fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self, _size):
            yield from self.chunks
            if self.fail:
                raise httpx.RemoteProtocolError("connection dropped")

    def stream(_method, _url, headers, **_kwargs):
        calls.append(headers)
        if len(calls) == 1:
            return Response(200, [b"abc"], fail=True)
        assert headers["Range"] == "bytes=3-"
        return Response(206, [b"def"])

    monkeypatch.setattr("optogram.setup.dependencies.httpx.stream", stream)
    destination = tmp_path / "archive.zip"
    _download_resumable("https://example.com/archive.zip", destination)
    assert destination.read_bytes() == b"abcdef"
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("system", "machine", "expected"),
    [
        ("linux", "x86_64", ("linux", "amd64")),
        ("linux", "aarch64", ("linux", "arm64")),
        ("darwin", "arm64", ("macos", "arm64")),
        ("darwin", "amd64", ("macos", "amd64")),
    ],
)
def test_unix_ffmpeg_targets(monkeypatch, system, machine, expected):
    monkeypatch.setattr("optogram.setup.dependencies.sys.platform", system)
    monkeypatch.setattr("optogram.setup.dependencies.platform.machine", lambda: machine)
    assert _unix_ffmpeg_target() == expected


@pytest.mark.parametrize(
    ("system", "machine", "filename"),
    [
        ("win32", "AMD64", "yt-dlp.exe"),
        ("darwin", "arm64", "yt-dlp_macos"),
        ("linux", "x86_64", "yt-dlp_linux"),
        ("linux", "aarch64", "yt-dlp_linux_aarch64"),
    ],
)
def test_ytdlp_uses_native_standalone_binaries(monkeypatch, system, machine, filename):
    monkeypatch.setattr("optogram.setup.dependencies.sys.platform", system)
    monkeypatch.setattr("optogram.setup.dependencies.platform.machine", lambda: machine)
    assert _ytdlp_url().endswith(f"/{filename}")


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable permissions")
@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_unix_ffmpeg_archives_extract_both_executables(tmp_path, monkeypatch, system):
    downloads = []
    monkeypatch.setattr("optogram.setup.dependencies.sys.platform", system)
    monkeypatch.setattr("optogram.setup.dependencies.platform.machine", lambda: "x86_64")

    def fake_download(url, destination, **_kwargs):
        downloads.append(url)
        if system == "linux":
            with tarfile.open(destination, "w:xz") as archive:
                for name in ("ffmpeg", "ffprobe"):
                    info = tarfile.TarInfo(f"ffmpeg-release-static/{name}")
                    info.size = len(b"portable")
                    archive.addfile(info, io.BytesIO(b"portable"))
        else:
            name = "ffmpeg" if url.endswith("/ffmpeg.zip") else "ffprobe"
            with zipfile.ZipFile(destination, "w") as archive:
                archive.writestr(name, b"portable")

    monkeypatch.setattr("optogram.setup.dependencies._download_resumable", fake_download)
    ffmpeg, ffprobe = _download_ffmpeg(tmp_path)
    assert ffmpeg.name == "ffmpeg"
    assert ffprobe.name == "ffprobe"
    assert ffmpeg.stat().st_mode & stat.S_IXUSR
    assert ffprobe.stat().st_mode & stat.S_IXUSR
    assert not list(tmp_path.glob("*.zip"))
    assert not list(tmp_path.glob("*.tar.xz"))
    if system == "linux":
        assert downloads == [
            "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
        ]
    else:
        assert len(downloads) == 2


def test_ytdlp_sha256_verification_accepts_match_and_rejects_tampered(tmp_path, monkeypatch):
    import hashlib

    from optogram.setup.dependencies import _parse_checksum_manifest, _verify_ytdlp_checksum

    binary = tmp_path / "yt-dlp.exe"
    binary.write_bytes(b"authentic-ytdlp-binary")
    good_hash = hashlib.sha256(b"authentic-ytdlp-binary").hexdigest()
    manifest = f"{good_hash}  yt-dlp.exe\n{'0' * 64}  yt-dlp_linux\n"

    assert _parse_checksum_manifest(manifest, "yt-dlp.exe") == good_hash
    assert _parse_checksum_manifest(manifest, "missing.exe") is None

    class FakeResp:
        def __init__(self, text: str):
            self.text = text

        def raise_for_status(self):
            return None

    monkeypatch.setattr("optogram.setup.dependencies.httpx.get", lambda *a, **kw: FakeResp(manifest))
    _verify_ytdlp_checksum(binary, "yt-dlp.exe")
    assert binary.exists()

    # Tampered file must fail verification and be deleted
    binary.write_bytes(b"tampered-binary")
    with pytest.raises(RuntimeError, match="SHA-256 checksum mismatch"):
        _verify_ytdlp_checksum(binary, "yt-dlp.exe")
    assert not binary.exists()
