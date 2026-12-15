import asyncio

import pytest
from fakes import FakeService
from fakes import populate_video as populate

from optogram.jobs import ProcessManager
from optogram.paths import Paths
from optogram.store import Store


@pytest.mark.asyncio
async def test_background_jobs_return_partial_results_and_usage(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")
    for other_id in ("timeout", "failure"):
        other = store.get_video("session", video_id)["metadata"]
        other["id"] = other_id
        store.save_video("session", other, "available")
    manager = ProcessManager(store)
    service = FakeService()
    created = manager.create(
        service,
        [video_id, "timeout", "failure"],
        depth="transcript",
        session_id="session",
        time_budget_s=5,
    )
    assert len(created) == 3
    await asyncio.gather(*manager.tasks.values())
    statuses = sorted(manager.get(item["job_id"], include_report=True)["status"] for item in created)
    assert statuses == ["failed", "succeeded", "timeout"]
    assert service.max_active <= 2
    for item in created:
        payload = manager.get(item["job_id"], include_report=True)
        assert payload["token_usage"]["host_model"]["status"] == "not_reported_by_harness"
        assert payload["estimated_cost"]


@pytest.mark.asyncio
async def test_cancel_and_restart_interruption_are_stable(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")
    manager = ProcessManager(store)
    created = manager.create(FakeService(), [video_id], depth="transcript", session_id="session")
    job_id = created[0]["job_id"]
    cancelled = await manager.cancel(job_id)
    assert cancelled["status"] == "cancelled"

    # Cross-session access to status/cancel is denied
    other_created = manager.create(FakeService(), [video_id], depth="transcript", session_id="ses_owner")
    other_job_id = other_created[0]["job_id"]
    assert (await manager.wait(other_job_id, seconds=0, session_id="ses_intruder"))["status"] == "not_found"
    assert (await manager.cancel(other_job_id, session_id="ses_intruder"))["status"] == "not_found"
    assert (await manager.cancel(other_job_id, session_id="ses_owner"))["status"] == "cancelled"

    store.create_job(
        "restart",
        "session",
        video_id,
        "transcript",
        {"job_id": "restart", "status": "running", "created_at": 1, "result": None},
    )
    interrupted = manager.get("restart", include_report=True)
    assert interrupted["status"] == "interrupted"
    assert interrupted["complete"] is False


@pytest.mark.asyncio
async def test_report_is_opt_in_for_token_efficiency(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")
    manager = ProcessManager(store)
    created = manager.create(FakeService(), [video_id], depth="transcript", session_id="session")
    await asyncio.gather(*manager.tasks.values())
    assert "result" not in manager.get(created[0]["job_id"])
    assert "result" in manager.get(created[0]["job_id"], include_report=True)


@pytest.mark.asyncio
async def test_auto_open_allows_candidates_without_manual_open(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    manager = ProcessManager(store)
    service = FakeService(store)
    rejected = manager.create(service, ["BV9999999999"], depth="metadata", session_id="session", auto_open=False)
    assert rejected[0]["status"] == "failed"
    created = manager.create(service, ["BV9999999999"], depth="metadata", session_id="session", auto_open=True)
    job_id = created[0]["job_id"]
    await asyncio.gather(*manager.tasks.values())
    result = manager.get(job_id, include_report=True)
    assert result["status"] == "succeeded"
    assert result["opened_video_id"] == "BV9999999999"


@pytest.mark.asyncio
async def test_transcript_job_uses_cache_only_when_present(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")
    manager = ProcessManager(store)
    service = FakeService(store)
    manager.create(service, [video_id], depth="transcript", session_id="session")
    await asyncio.gather(*manager.tasks.values())
    assert service.kinds == []

    other = store.get_video("session", video_id)["metadata"]
    other["id"] = "empty"
    store.save_video("session", other, "no_public_subtitle")
    manager.create(service, ["empty"], depth="transcript", session_id="session")
    await asyncio.gather(*manager.tasks.values())
    assert service.kinds[-1] == "transcribe"


@pytest.mark.asyncio
async def test_long_video_transcript_job_runs_chunked_and_resumes_from_progress(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")
    # Make it a 900s (15 min) video with no cached subtitles yet
    meta = store.get_video("session", video_id)["metadata"]
    meta["id"] = "long_nosub"
    meta["duration"] = 900
    store.save_video("session", meta, "no_public_subtitle")

    windows_called: list[tuple[float, float]] = []

    class ChunkedFakeService(FakeService):
        async def read(self, video_id, session_id=None, kind="transcript", **kwargs):
            windows_called.append((kwargs.get("start"), kwargs.get("end")))
            # Simulate persisting the first chunk, then failing on chunk 2 so we can test resume
            if len(windows_called) == 2:
                return {"ok": False, "error": "temporary_failure", "kind": "local_transcription"}
            start_s = float(kwargs.get("start") or 0.0)
            end_s = float(kwargs.get("end") or 300.0)
            store.append_segments(
                session_id,
                video_id,
                [{"from": start_s + 1.0, "to": end_s, "content": f"chunk {int(start_s)}-{int(end_s)}"}],
            )
            return {"ok": True, "kind": "local_transcription"}

    manager = ProcessManager(store)
    svc = ChunkedFakeService(store)

    # First run completes chunk 0 (0..300), fails on chunk 1 (300..600)
    j1 = manager.create(svc, ["long_nosub"], depth="transcript", session_id="session")[0]["job_id"]
    await asyncio.gather(*manager.tasks.values())
    st1 = manager.get(j1, include_report=True)
    assert st1["status"] == "failed"
    assert st1["progress"]["chunks_done"] == 1
    assert st1["progress"]["covered_seconds"] == 300
    assert st1["progress"]["resumable"] is True

    # Second run automatically resumes from 300s (never re-runs 0..300) and finishes 300..600 + 600..900
    j2 = manager.create(svc, ["long_nosub"], depth="transcript", session_id="session")[0]["job_id"]
    await asyncio.gather(*manager.tasks.values())
    st2 = manager.get(j2, include_report=True)
    assert st2["status"] == "succeeded"
    assert st2["result"]["chunks_done"] == 3
    assert st2["result"]["coverage_pct"] == 100.0
    assert windows_called == [(0.0, 300.0), (300.0, 600.0), (300.0, 600.0), (600.0, 900.0)]


@pytest.mark.asyncio
async def test_unavailable_transcription_is_not_reported_as_success(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "session")

    store.replace_segments("session", video_id, [])

    class Unavailable(FakeService):
        async def read(self, video_id, **kwargs):
            return {"ok": False, "error": "transcript_unavailable", "frames": []}

    manager = ProcessManager(store)
    created = manager.create(Unavailable(store), [video_id], depth="transcript", session_id="session")
    await asyncio.gather(*manager.tasks.values())
    result = manager.get(created[0]["job_id"], include_report=True)
    assert result["status"] == "failed"
    assert result["complete"] is False
