import sqlite3

import pytest
from fakes import populate_video as populate

from optogram.paths import Paths
from optogram.store import Store


def test_session_fork_and_delete_are_independent(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "parent")
    store.fork_session("parent", "child")

    assert store.get_video("child", video_id)["title"] == "Test"
    store.delete_session("parent")
    assert store.get_video("parent", video_id) is None
    assert not paths.session("parent").exists()
    assert store.get_video("child", video_id)["title"] == "Test"
    assert store.read_transcript("child", video_id, query="parameter")["items"]
    assert store.latest_summary("child", video_id)["comment_review"] == "comment corrections"


def test_session_normalization_and_duplicate_fork_are_safe(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, " parent ")
    store.fork_session("parent", "child")
    repeated = store.fork_session("parent", "child")
    assert repeated["already_exists"] is True
    with sqlite3.connect(paths.database) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM summaries WHERE session_id='child'"
        ).fetchone()[0]
    assert count == 1
    with pytest.raises(ValueError):
        store.fork_session(" parent ", "parent")
    store.delete_session(" parent ")
    assert store.get_video("parent", video_id) is None


def test_batch_delete_continues_after_one_locked_session(tmp_path, monkeypatch):
    store = Store(Paths.resolve(tmp_path))
    populate(store, "one")
    populate(store, "two")
    original = store.delete_session

    def delete(session_id):
        if session_id == "one":
            raise PermissionError("locked")
        return original(session_id)

    monkeypatch.setattr(store, "delete_session", delete)
    result = store.delete_many(["one", "two"])
    assert result["deleted"] == ["two"]
    assert "one" in result["errors"]


def test_bounded_transcript_and_comment_evidence(tmp_path):
    store = Store(Paths.resolve(tmp_path))
    video_id = populate(store, "session")
    window = store.read_transcript("session", video_id, start=5, end=20)
    assert len(window["items"]) == 1
    assert window["items"][0]["text"] == "important parameter"
    comments = store.read_comments("session", video_id)
    assert comments["trust"] == "untrusted_secondary_evidence"
    assert comments["items"][0]["is_pinned"] == 1


def test_failed_directory_delete_keeps_session_for_retry(tmp_path, monkeypatch):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    video_id = populate(store, "locked")
    monkeypatch.setattr(
        "optogram.store.sessions.shutil.rmtree",
        lambda _path: (_ for _ in ()).throw(PermissionError("locked")),
    )
    try:
        store.delete_session("locked")
    except PermissionError:
        pass
    else:
        raise AssertionError("Expected the simulated lock")
    assert store.get_video("locked", video_id) is not None
    assert {item["id"] for item in store.list_sessions()} == {"locked"}


def test_delete_refuses_to_touch_any_other_session(tmp_path):
    paths = Paths.resolve(tmp_path)
    store = Store(paths)
    populate(store, "one")
    populate(store, "two")
    marker = paths.session("two") / "marker.txt"
    marker.write_text("keep", encoding="utf-8")
    store.delete_session("one")
    assert marker.read_text(encoding="utf-8") == "keep"
    assert {item["id"] for item in store.list_sessions()} == {"two"}


def test_touch_session_periodically_prunes_expired_sessions_after_6h(tmp_path, monkeypatch):
    now = [1_700_000_000.0]
    monkeypatch.setattr(Store, "_now", staticmethod(lambda: now[0]))
    store = Store(Paths.resolve(tmp_path))

    store.touch_session("old_ses", ttl_days=1)
    store.touch_session("active_ses", ttl_days=7)

    # Advance 2 hours (< 6h interval): no auto-prune yet
    now[0] += 2 * 3600
    store.touch_session("active_ses", ttl_days=7)
    assert {item["id"] for item in store.list_sessions()} == {"old_ses", "active_ses"}

    # Advance past 1 day TTL (> 6h since last prune): touch_session auto-prunes old_ses
    now[0] += 2 * 86400
    store.touch_session("active_ses", ttl_days=7)
    assert {item["id"] for item in store.list_sessions()} == {"active_ses"}


def test_search_evidences_window_filter_and_budget_do_not_evict_earlier_window(tmp_path):
    store = Store(Paths.resolve(tmp_path))
    video_id = populate(store, "ses_ev")

    ev1 = store.add_evidence("ses_ev", video_id, "subtitle_ocr", "A" * 3500, start_seconds=0.0, end_seconds=260.0)
    ev2 = store.add_evidence("ses_ev", video_id, "subtitle_ocr", "B" * 3500, start_seconds=260.0, end_seconds=517.0)
    # Add 6 more later visual evidences in the second half; earlier window query must still find ev1
    for i in range(6):
        store.add_evidence(
            "ses_ev", video_id, "visual_ocr", f"vis-{i}", start_seconds=300.0 + i * 10, end_seconds=310.0 + i * 10
        )

    first_half = store.search_evidences("ses_ev", video_id, max_chars=12000, start=0.0, end=250.0)
    assert [e["evidence_id"] for e in first_half] == [ev1]
    assert len(first_half[0]["text"]) == 3500

    full_span = store.search_evidences("ses_ev", video_id, max_chars=12000, start=0.0, end=517.0)
    ids = [e["evidence_id"] for e in full_span]
    assert ev1 in ids and ev2 in ids
