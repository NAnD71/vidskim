from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from optogram.media import asr


def test_transcribe_wav_falls_back_to_cpu_on_cuda_runtime_dll_error(tmp_path: Path, monkeypatch):
    asr._WHISPER_MODELS.clear()
    load_calls: list[tuple[str, str]] = []

    class FakeWhisperModel:
        def __init__(self, source, device="cpu", compute_type="int8", local_files_only=False):
            load_calls.append((device, compute_type))
            self.device = device

        def transcribe(self, wav_path, **kwargs):
            if self.device == "cuda":
                # Simulate driver present but cuBLAS DLL missing at runtime during generator iteration
                def _failing_gen():
                    raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
                    yield  # pragma: no cover

                return _failing_gen(), SimpleNamespace(language="zh")
            segs = [SimpleNamespace(start=1.0, end=4.5, text="CPU fallback transcript")]
            return iter(segs), SimpleNamespace(language="zh")

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeWhisperModel))
    wav = tmp_path / "sample.wav"
    wav.write_bytes(b"RIFF")

    result = asr.transcribe_wav_local(wav, ("small", None), offset_seconds=10.0)
    assert result["device"] == "cpu"
    assert result["language"] == "zh"
    assert result["segments"] == [{"from": 11.0, "to": 14.5, "content": "CPU fallback transcript"}]
    assert load_calls == [("cuda", "float16"), ("cpu", "int8")]

    # Cached model is now CPU; second call must not reload CUDA
    result2 = asr.transcribe_wav_local(wav, ("small", None), offset_seconds=0.0)
    assert result2["device"] == "cpu"
    assert load_calls == [("cuda", "float16"), ("cpu", "int8")]
    asr._WHISPER_MODELS.clear()


def test_transcribe_wav_does_not_swallow_non_cuda_errors(tmp_path: Path, monkeypatch):
    asr._WHISPER_MODELS.clear()

    class BrokenModel:
        def __init__(self, source, device="cpu", compute_type="int8", local_files_only=False):
            self.device = device

        def transcribe(self, wav_path, **kwargs):
            raise ValueError("corrupted wav header")

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=BrokenModel))
    wav = tmp_path / "bad.wav"
    wav.write_bytes(b"bad")

    with pytest.raises(ValueError, match="corrupted wav header"):
        asr.transcribe_wav_local(wav, ("small", None))
    asr._WHISPER_MODELS.clear()
