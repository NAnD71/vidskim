import json
import os

from optogram.cli import directory_size, handle_doctor
from optogram.paths import Paths, executable_name


def test_doctor_checks_portable_binaries_and_packages(tmp_path, monkeypatch, capsys):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    for name in ("ffmpeg", "ffprobe", "yt-dlp"):
        (paths.root / "bin" / executable_name(name)).write_bytes(b"portable")

    monkeypatch.setattr("optogram.setup.dependencies._valid_binary", lambda path, arg="-version": True)
    handle_doctor(paths, fix=False, live=False)
    output = json.loads(capsys.readouterr().out)
    assert output["writes_outside_root_required"] is False
    assert output["credential_storage_outside_portable_root"] is (os.name != "nt")
    assert output["binaries"] == {"ffmpeg": True, "ffprobe": True, "yt_dlp": True}
    assert set(output["packages"]) == {"pillow", "rapidocr", "faster_whisper"}


def test_directory_size_counts_hardlinks_once(tmp_path):
    source = tmp_path / "blob.bin"
    source.write_bytes(b"1234")
    os.link(source, tmp_path / "snapshot.bin")
    assert directory_size(tmp_path) == 4
