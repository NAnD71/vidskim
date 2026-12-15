import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from optogram.media import WatchRunner, _format_time, _terminate_tree
from optogram.paths import Paths


@pytest.mark.asyncio
async def test_visual_reads_require_bounded_targeted_windows(tmp_path):
    runner = WatchRunner(Paths.resolve(tmp_path), "session")
    result = await runner.read_window("https://example.com/video", 0, 301, 4)
    assert result["error"] == "window_too_large"
    result = await runner.read_window("https://example.com/video", 10, 10, 4)
    assert result["error"] == "invalid_window"


@pytest.mark.asyncio
async def test_visual_window_prefers_section_download_and_skips_whisper(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    clip_file = runner.media_dir / "clip-test.mp4"
    clip_file.write_bytes(b"fake-clip")

    async def download_section(url, start, end, audio_only=False, timeout=120):
        assert (start, end) == (10, 30)
        assert audio_only is False
        return clip_file

    commands = []

    async def fake_exec(cmd, timeout=300):
        commands.append(cmd)
        pattern = cmd[-1]
        if "scene_%02d.jpg" in pattern:
            out_dir = Path(pattern).parent
            (out_dir / "scene_01.jpg").write_bytes(b"scene-frame-1")
            (out_dir / "scene_02.jpg").write_bytes(b"scene-frame-2")
            return 0, "", "[Parsed_showinfo_1] n:0 pts_time:3.5\n[Parsed_showinfo_1] n:1 pts_time:12.0\n"
        out_path = Path(pattern.replace("%02d", "01"))
        out_path.write_bytes(f"frame-{len(commands)}".encode())
        return 0, "", ""

    monkeypatch.setattr(runner, "_download_section", download_section)
    monkeypatch.setattr(runner, "_exec", fake_exec)
    monkeypatch.setattr("optogram.media.asr.try_local_ocr", lambda frames: ["[f1] Blender Bake"])

    result = await runner.read_window("https://example.com/video", 10, 30, 2)
    assert result["ok"] is True
    assert result["kind"] == "visual"
    assert result["section_download"] is True
    assert result["sampling_strategy"] == "scene_change"
    assert len(commands) == 1  # single ffmpeg pass when scene-change yields enough frames
    assert len(result["frames"]) == 2
    assert result["ocr"] == ["[f1] Blender Bake"]
    assert all("whisper" not in " ".join(cmd).lower() for cmd in commands)


@pytest.mark.asyncio
async def test_visual_window_tops_up_with_single_uniform_pass_when_scene_sparse(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    clip_file = runner.media_dir / "clip-sparse.mp4"
    clip_file.write_bytes(b"fake-clip")

    async def download_section(url, start, end, audio_only=False, timeout=120):
        return clip_file

    commands = []

    async def fake_exec(cmd, timeout=300):
        commands.append(cmd)
        pattern = cmd[-1]
        out_dir = Path(pattern).parent
        if "scene_%02d.jpg" in pattern:
            (out_dir / "scene_01.jpg").write_bytes(b"scene-at-25s")
            return 0, "", "[Parsed_showinfo_1] n:0 pts_time:25.0\n"
        (out_dir / "uniform_01.jpg").write_bytes(b"uniform-at-10s")
        (out_dir / "uniform_02.jpg").write_bytes(b"uniform-at-30s")
        return 0, "", ""

    monkeypatch.setattr(runner, "_download_section", download_section)
    monkeypatch.setattr(runner, "_exec", fake_exec)
    monkeypatch.setattr("optogram.media.asr.try_local_ocr", lambda frames: [])

    result = await runner.read_window("https://example.com/static", 0, 40, 3)
    assert result["ok"] is True
    assert result["sampling_strategy"] == "scene_plus_uniform"
    assert len(commands) == 2
    assert len(result["frames"]) == 3
    # Chronological order preserved across merged scene + uniform frames (10s -> 25s -> 30s)
    stems = [Path(f).stem for f in result["frames"]]
    assert stems == ["frame_01_10s", "scene_01_25s", "frame_02_30s"]


@pytest.mark.asyncio
async def test_scan_hard_subtitles_change_gates_and_deduplicates_ocr(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    clip_file = runner.media_dir / "clip-subocr.mp4"
    clip_file.write_bytes(b"fake-clip")

    async def download_section(url, start, end, audio_only=False, timeout=120):
        return clip_file

    async def fake_exec_bytes(cmd, timeout=300):
        joined = " ".join(cmd)
        assert "crop=iw:ih*0.25:0:ih*0.75" in joined
        assert "rawvideo" in joined and "pipe:1" in joined
        frame_size = 640 * 160 * 3
        frame_a = b"\x10" * frame_size
        frame_b = b"\xf0" * frame_size
        return 0, frame_a + frame_a + frame_a + frame_b, ""

    monkeypatch.setattr(runner, "_download_section", download_section)
    monkeypatch.setattr(runner, "_exec_bytes", fake_exec_bytes)
    monkeypatch.setattr("optogram.media.frames.PIL_AVAILABLE", False)
    monkeypatch.setattr(
        "optogram.media.asr.ocr_roi_strips",
        lambda gated, step_seconds=2.0: [
            {"from": gated[0]["timestamp"], "to": gated[0]["timestamp"] + 2.0, "content": "第一步打开设置"},
            {"from": gated[-1]["timestamp"], "to": gated[-1]["timestamp"] + 2.0, "content": "第二步点击保存"},
        ],
    )

    res = await runner.scan_hard_subtitles("https://example.com/nosub", 10, 30, video_duration=120)
    assert res["ok"] is True
    assert res["kind"] == "subtitle_ocr"
    assert res["zero_disk_pipe"] is True
    assert res["frames_sampled"] == 4
    assert res["frames_ocr_executed"] == 2
    assert res["frames_skipped_unchanged"] == 2
    assert res["segments_found"] == 2


@pytest.mark.asyncio
async def test_visual_window_applies_roi_crop_and_rejects_invalid_roi(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    bad = await runner.read_window("https://example.com/v", 0, 10, 4, roi="not_a_roi")
    assert bad["ok"] is False
    assert bad["error"] == "invalid_roi"

    clip_file = runner.media_dir / "clip-roi.mp4"
    clip_file.write_bytes(b"fake-clip")

    async def download_section(url, start, end, audio_only=False, timeout=120):
        return clip_file

    commands = []

    async def fake_exec(cmd, timeout=300):
        commands.append(cmd)
        out_dir = Path(cmd[-1]).parent
        if "scene_%02d.jpg" in cmd[-1]:
            (out_dir / "scene_01.jpg").write_bytes(b"roi-scene-1")
            (out_dir / "scene_02.jpg").write_bytes(b"roi-scene-2")
            return 0, "", "[Parsed_showinfo_1] n:0 pts_time:2.0\n[Parsed_showinfo_1] n:1 pts_time:7.0\n"
        return 0, "", ""

    monkeypatch.setattr(runner, "_download_section", download_section)
    monkeypatch.setattr(runner, "_exec", fake_exec)
    monkeypatch.setattr("optogram.media.asr.try_local_ocr", lambda frames: [])

    res = await runner.read_window("https://example.com/v", 0, 10, 2, roi="bottom_right")
    assert res["ok"] is True
    assert res["roi"] == [0.5, 0.5, 0.5, 0.5]
    assert any("crop=iw*0.5000:ih*0.5000:iw*0.5000:ih*0.5000," in " ".join(c) for c in commands)


def test_strip_persistent_ocr_watermarks_removes_static_overlays():
    from optogram.media.asr import strip_persistent_ocr_watermarks

    frames = [
        ["B站@69岁牢二次元", "原曲：MyGO!!!!", "第一句歌词"],
        ["3站@69岁牢二次元", "原曲：MyGO!!!!", "第二句歌词"],
        ["B站@69岁牢二次", "原曲：MyGO!!!!", "第三句歌词"],
        ["B站@69岁牢", "原曲：MyGO!!!!", "第四句歌词"],
        ["B站@69", "第五句歌词"],
        ["第六句歌词"],
    ]
    cleaned, stripped = strip_persistent_ocr_watermarks(frames)
    assert len(stripped) == 2
    assert cleaned == [["第一句歌词"], ["第二句歌词"], ["第三句歌词"], ["第四句歌词"], ["第五句歌词"], ["第六句歌词"]]

    # Short windows (<5 frames) must not strip legitimate lingering subtitles.
    short = [["固定提示", "字幕A"], ["固定提示", "字幕B"], ["固定提示", "字幕C"]]
    cleaned_short, stripped_short = strip_persistent_ocr_watermarks(short)
    assert stripped_short == []
    assert cleaned_short == short


@pytest.mark.asyncio
async def test_visual_window_refuses_silent_full_download_for_long_video(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")

    async def fail_section(url, start, end, audio_only=False, timeout=120):
        return None

    async def should_not_download_full(*args, **kwargs):
        raise AssertionError("Must not silently download full long video")

    monkeypatch.setattr(runner, "_download_section", fail_section)
    monkeypatch.setattr(runner, "_ensure_media", should_not_download_full)

    result = await runner.read_window("https://example.com/long", 100, 140, 2, video_duration=1800)
    assert result["ok"] is False
    assert result["error"] == "clip_download_failed"

    asr_result = await runner.transcribe(
        "https://example.com/long", start=100, end=140, video_duration=1800
    )
    assert asr_result["ok"] is False
    assert asr_result["error"] == "clip_download_failed"


@pytest.mark.asyncio
async def test_media_hd_downgrades_gracefully_and_member_media_is_session_isolated(tmp_path, monkeypatch):
    from optogram.bilibili.credentials import CredentialStore

    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    creds = CredentialStore(paths)
    creds.set_cookie("SESSDATA=expired_sess; DedeUserID=7")
    creds.set_scopes({"media_hd": True, "member_media": True})

    # 1) media_hd: 401 on authenticated 1080p marks expired & gracefully downgrades to anonymous 720p
    runner_hd = WatchRunner(paths, "ses_hd", credentials=creds, private_media=False)
    seen_cmds: list[list[str]] = []

    async def fake_exec_hd(cmd, timeout=300):
        seen_cmds.append(cmd)
        if "--cookies" in cmd:
            # Verify burn-after-use cookie file exists during execution
            cookie_idx = cmd.index("--cookies") + 1
            assert Path(cmd[cookie_idx]).exists()
            return 1, "", "HTTP Error 401: login required"
        # Anonymous fallback succeeds and writes clip file
        out_idx = cmd.index("-o") + 1
        out_path = Path(cmd[out_idx].replace(".%(ext)s", ".mp4"))
        out_path.write_bytes(b"anon-720p-clip")
        return 0, "", ""

    monkeypatch.setattr(runner_hd, "_exec", fake_exec_hd)
    clip = await runner_hd._download_section("https://example.com/pub", 10, 30)
    assert clip is not None and clip.parent == paths.public_media
    assert creds.status()["expired"] is True
    assert runner_hd._last_download_auth["fallback_reason"] == "credential_expired"
    # Burn-after-use cookie file must be shredded after yt-dlp finishes
    assert list((runner_hd.session_dir / "tmp").glob(".bili-cookies-*")) == []

    # 2) member_media: private_media stores strictly inside session_dir and fails cleanly on 403 without marking expired
    creds.set_cookie("SESSDATA=valid_non_member; DedeUserID=7")
    runner_priv = WatchRunner(paths, "ses_priv", credentials=creds, private_media=True)
    assert runner_priv.media_dir == runner_priv.session_dir / "private_media"
    assert runner_priv.media_dir != paths.public_media

    async def fake_exec_403(cmd, timeout=300):
        return 1, "", "HTTP Error 403: upower charging exclusive"

    monkeypatch.setattr(runner_priv, "_exec", fake_exec_403)
    res_priv = await runner_priv.read_window("https://example.com/charge", 10, 30, 2)
    assert res_priv["ok"] is False
    assert res_priv["error"] == "entitlement_required"
    assert creds.status()["expired"] is False
    assert creds.status()["cooldown_active"] is False

    # 3) Full-video transcribe on private_media uses burn-after-use member_media cookie jar & reports credential_used=True
    async def fake_exec_member_audio(cmd, timeout=300):
        if "yt-dlp" in Path(cmd[0]).name.lower():
            assert "--cookies" in cmd
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx].replace(".%(ext)s", ".m4a")).write_bytes(b"member-m4a")
            return 0, "", ""
        Path(cmd[-1]).write_bytes(b"RIFF-wav")
        return 0, "", ""

    monkeypatch.setattr(runner_priv, "_exec", fake_exec_member_audio)
    monkeypatch.setattr(
        "optogram.media.asr.transcribe_wav_local",
        lambda wav, spec, offset, prompt, cancel_event=None: {
            "segments": [{"from": 0.0, "to": 5.0, "content": "充电专属内容"}],
            "language": "zh",
            "device": "cpu",
            "model": "small",
        },
    )
    tr_priv = await runner_priv.transcribe("https://example.com/charge-full")
    assert tr_priv["ok"] is True
    assert tr_priv["credential_used"] is True
    assert "充电专属内容" in tr_priv["report"]
    assert list((runner_priv.session_dir / "tmp").glob(".bili-cookies-*")) == []


@pytest.mark.asyncio
async def test_direct_transcription_supports_window_and_offsets_timestamps(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    audio_file = runner.media_dir / "cached.m4a"
    audio_file.write_bytes(b"fake-m4a")

    async def ensure_media(url, audio_only, timeout=180):
        assert audio_only is True
        return audio_file

    async def fake_exec(cmd, timeout=300):
        Path(cmd[-1]).write_bytes(b"RIFF-fake-wav")
        return 0, "", ""

    monkeypatch.setattr(runner, "_ensure_media", ensure_media)
    monkeypatch.setattr(runner, "_exec", fake_exec)
    monkeypatch.setattr(
        "optogram.media.asr.transcribe_wav_local",
        lambda wav, spec, offset, prompt, cancel_event=None: {
            "segments": [{"from": 120.0, "to": 125.0, "content": "点击烘焙按钮"}],
            "language": "zh",
            "device": "cuda",
            "model": "large-v3",
        },
    )

    result = await runner.transcribe(
        "https://example.com/video", start=120, end=180, initial_prompt="Blender"
    )
    assert result["ok"] is True
    assert result["transcript_status"] == "available"
    assert result["segments"][0]["from"] == 120.0
    assert "点击烘焙按钮" in result["report"]


@pytest.mark.asyncio
async def test_unavailable_transcript_is_an_error_not_success(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    (paths.root / "bin").mkdir(parents=True, exist_ok=True)
    bin_ext = ".exe" if os.name == "nt" else ""
    (paths.root / "bin" / f"ffmpeg{bin_ext}").write_bytes(b"fake")
    (paths.root / "bin" / f"yt-dlp{bin_ext}").write_bytes(b"fake")

    runner = WatchRunner(paths, "session")
    audio_file = runner.media_dir / "cached.m4a"
    audio_file.write_bytes(b"fake-m4a")

    async def ensure_media(url, audio_only, timeout=180):
        return audio_file

    async def fake_exec(cmd, timeout=300):
        Path(cmd[-1]).write_bytes(b"RIFF-fake-wav")
        return 0, "", ""

    monkeypatch.setattr(runner, "_ensure_media", ensure_media)
    monkeypatch.setattr(runner, "_exec", fake_exec)
    monkeypatch.setattr(
        "optogram.media.asr.transcribe_wav_local",
        lambda wav, spec, offset, prompt, cancel_event=None: {
            "segments": [],
            "language": None,
            "device": "cpu",
            "model": "small",
        },
    )

    result = await runner.transcribe("https://example.com/video")
    assert result["ok"] is False
    assert result["error"] == "transcript_unavailable"
    assert result["transcript_status"] == "unavailable"


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree behavior")
def test_timeout_termination_targets_the_process_tree(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "optogram.media.downloader.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs)),
    )
    _terminate_tree(SimpleNamespace(returncode=None, pid=123))
    assert calls[0][0] == ["taskkill", "/PID", "123", "/T", "/F"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group behavior")
def test_timeout_termination_targets_the_posix_process_group(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "optogram.media.downloader.os.killpg",
        lambda pid, sig: calls.append((pid, sig)),
    )
    _terminate_tree(SimpleNamespace(returncode=None, pid=123))
    assert calls == [(123, signal.SIGKILL)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group behavior")
def test_timeout_termination_ignores_an_exited_process_group(monkeypatch):
    def exited(_pid, _sig):
        raise PermissionError

    monkeypatch.setattr("optogram.media.downloader.os.killpg", exited)
    _terminate_tree(SimpleNamespace(returncode=None, pid=123))


def test_time_format():
    assert _format_time(3723) == "01:02:03"
