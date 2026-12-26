"""Regression checks for P3, all under isolated temporary roots."""
import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.persistence.history import ArchiveIndex
from codelet.persistence.session import SessionStore, delete_session, load_session, restore_into
from codelet.plugins.builtin.cockpit import CockpitStore
from codelet.session_audit import analyze_session_snapshot
from codelet.web import storage
from codelet.web.server import HistoryView, _merge_notes, _paginate_messages, _transcript


def agent(root):
    return AgentLoop(Config(stream=False), client=SimpleNamespace(), workspace=root)


def test_indexed_pages_preserve_grouped_tools_notes_and_costs(tmp_path, monkeypatch):
    a = agent(tmp_path)
    ctx = a.context
    ctx.add_user_message("question")
    ctx.add_user_message("last")
    ctx.message_timestamps = [1, 200]
    ctx.archived_messages = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "body"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        {"role": "user", "content": "<conversation_summary>hi</conversation_summary>"},
        {"role": "assistant", "content": "ok"},
    ]
    for i in range(40):
        ctx.archived_messages.extend([{"role": "user", "content": str(i)},
                                      {"role": "assistant", "content": "reply " + "a" * 500}])
    ctx.archived_timestamps = list(range(2, len(ctx.archived_messages) + 2))
    ctx.archived_costs = [.1] * len(ctx.archived_messages)
    notes = [{"ts": 2.5, "text": "note"}]
    msgs, times = ctx.display_history()
    expected = _merge_notes(_transcript(msgs, message_timestamps=times, message_costs=ctx.display_costs()), notes)
    store = SessionStore("paged", base_dir=tmp_path)
    store.record(a)
    snap = load_session("paged", tmp_path, lazy_archive=True)
    assert "archived_messages" not in snap
    restore_into(a, snap)
    assert not ctx.archived_messages and ctx.display_history() == (msgs, times)
    reads = []
    original = ArchiveIndex.read

    def track(self, start, end):
        reads.append((start, end))
        return original(self, start, end)

    monkeypatch.setattr(ArchiveIndex, "read", track)
    view = HistoryView(ctx, _transcript, _merge_notes, notes)
    assert not reads
    assert _paginate_messages(view)["messages"] == expected[-25:]
    assert reads[0][1] - reads[0][0] <= 25
    assert list(view) == expected
    for n, row in enumerate(expected):
        assert view[n:n+1] == [row]
    original_size = store.archive_file.stat().st_size
    store.record(a)
    assert store.archive_file.stat().st_size == original_size
    ctx.archived_messages.append({"role": "user", "content": "extra"})
    store.record(a)
    assert not ctx.archived_messages and len(ctx._disk_archive.entries) == 86
    store.archive_file.with_suffix(".idx").write_bytes(b"invalid")
    assert len(load_session("paged", tmp_path, lazy_archive=True)["_disk_archive"].entries) == 86
    assert load_session("paged", tmp_path)["archived_messages"][-1]["content"] == "extra"


def test_incremental_usage_resume_interruption_and_deletion(tmp_path):
    a = agent(tmp_path)
    store = SessionStore("long", base_dir=tmp_path)
    for _ in range(50):
        a.telemetry.record_chat("m", {"input_tokens": 1000, "cache_read_tokens": 800})
    a.telemetry.record_aux("m", {"input_tokens": 200, "ttft_ms": 0}, "title")
    a.telemetry.record_aux("m", {"input_tokens": 200, "cache_read_tokens": 0, "provider_cost_usd": 0}, "title")
    store.record(a)
    first = store.path.read_bytes()
    raw = json.loads(first)
    assert "turns" not in raw["telemetry"]
    assert analyze_session_snapshot(raw, store.path)["cache_hit_ratio"] == .8
    journal, = tmp_path.glob("long.usage.*.jsonl")
    prefix = journal.read_bytes()
    assert len(prefix) < len(json.dumps(a.telemetry.to_dict(), separators=(",", ":")).encode())
    b = agent(tmp_path)
    restore_into(b, load_session("long", tmp_path))
    assert b.telemetry.to_dict() == a.telemetry.to_dict()
    b.telemetry.record_chat("m", {"input_tokens": 123})
    SessionStore("long", base_dir=tmp_path).record(b)
    assert journal.read_bytes().startswith(prefix)
    assert len(journal.read_bytes()[len(prefix):].splitlines()) == 1
    assert len(load_session("long", tmp_path)["telemetry"]["turns"]) == 51
    # Simulate an append followed by a crash before publishing the new snapshot.
    store.path.write_bytes(first)
    loaded = load_session("long", tmp_path)
    assert len(loaded["telemetry"]["turns"]) == 50
    restore_into(a, loaded)
    a.telemetry.record_chat("m", {"input_tokens": 321})
    store.record(a)
    assert load_session("long", tmp_path)["telemetry"]["turns"][-1]["input_tokens"] == 321
    delete_session("long", base_dir=tmp_path, project_dir=tmp_path)
    assert not list(tmp_path.glob("long.usage.*.jsonl"))


def test_cockpit_appends_and_detects_replacement(tmp_path, monkeypatch):
    store = CockpitStore(tmp_path / "usage.jsonl")
    offsets = []
    original = store._iter_rows

    def track(offset=0):
        offsets.append(offset)
        yield from original(offset)

    monkeypatch.setattr(store, "_iter_rows", track)
    store.record({"input_tokens": 80})
    assert store.summary()["today"]["calls"] == 1
    size = store.path.stat().st_size
    store.record({"input_tokens": 10})
    assert store.summary()["today"]["input_tokens"] == 90
    if store.path.stat().st_ino:
        assert offsets == [0, size]
    other = tmp_path / "other"
    other.write_text(json.dumps({"input_tokens": 123, "ts": time.time(), "padding": "x"*500}) + "\n")
    other.replace(store.path)
    assert store.summary()["today"]["input_tokens"] == 123


def upload(name, content):
    return SimpleNamespace(filename=name, file=io.BytesIO(content))


def test_uploads_same_name_partial_rollback_and_recovery(tmp_path, monkeypatch):
    files = storage.save_uploads(tmp_path, [upload("a", b"first"), upload("a", b"second")], set(), "owner")
    one, two = [Path(item["path"]) for item in files]
    assert one.read_bytes() == b"first" and two.read_bytes() == b"second"
    monkeypatch.setattr(storage, "LIMIT", 2)
    with pytest.raises(storage.TooLarge):
        storage.save_uploads(tmp_path, [upload("ok", b"x"), upload("large", b"abc")], set(), "a")
    assert len(list(one.parent.parent.iterdir())) == 2
    ids = [f["upload_id"] for f in files]
    assert storage.claim(tmp_path, files[:1])
    assert storage.manage(tmp_path, "release", ids, set()) == 1
    assert storage.manage(tmp_path, "recycle", ids, set()) == 1
    assert one.exists() and not two.exists()
    assert not storage.claim(tmp_path, files[1:])
    assert storage.manage(tmp_path, "restore", ids, set()) == 1
    assert two.read_bytes() == b"second"
    assert storage.manage(tmp_path, "recycle", ids, set()) == 1
    assert storage.manage(tmp_path, "purge", ids, set()) == 1
    assert one.read_bytes() == b"first" and not two.exists()
    with pytest.raises(ValueError):
        storage.manage(tmp_path, "purge", [".."], set())


def test_live_uploads_user_edits_and_unknown_files_are_protected(tmp_path):
    item, = storage.save_uploads(tmp_path, [upload("file", b"x")], set(), "tab")
    file = Path(item["path"])
    marker = file.parent / storage.PENDING
    old = time.time() - storage.STALE - 1
    os.utime(marker, (old, old))
    assert not storage.overview(tmp_path, {"tab"})["candidates"]
    assert storage.overview(tmp_path, set())["available"] == 1
    ids = [item["upload_id"]]
    file.write_bytes(b"user edit")
    assert storage.manage(tmp_path, "recycle", ids, set()) == 0
    assert file.read_bytes() == b"user edit"


def test_tool_result_in_next_prompt_at_page_boundary(tmp_path):
    ctx = agent(tmp_path).context
    ctx.messages = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "read"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "result"},
                                     {"type": "text", "text": "next question"}]},
    ]
    view = HistoryView(ctx, _transcript, _merge_notes)
    assert view[0:1][0]["steps"][0]["output"] == "result"
    assert view[1:2][0]["text"] == "next question"


def test_missing_usage_journal_preserves_committed_totals(tmp_path):
    a = agent(tmp_path)
    store = SessionStore("recover", base_dir=tmp_path)
    for _ in range(35):
        a.telemetry.record_chat("m", {"input_tokens": 100, "provider_cost_usd": 1})
    store.record(a)
    log, = tmp_path.glob("recover.usage.*.jsonl")
    log.write_bytes(b"broken")
    snap = load_session("recover", tmp_path)
    assert snap["telemetry"]["usage_incomplete"]
    restore_into(a, snap)
    assert a.telemetry.cumulative.input_tokens == 3500
    assert a.telemetry.cumulative.cost_usd == 35


def test_bucket_preview_strips_markdown_and_internal_prefixes():
    from codelet.web.history import _bucket_preview

    assert _bucket_preview("截至 **22:33:50**，今晚仍在 `execute`，**复核中**") == "截至 22:33:50，今晚仍在 execute，复核中"
    assert _bucket_preview("[auto · plugin quant-ops] [quant-ops:read-only-triage] 检查失败原因") == "检查失败原因"
    assert _bucket_preview("## [详情](https://example.com) 摘要") == "详情 摘要"


def test_history_view_archive_before_late_compaction_and_notes_order(tmp_path):
    from datetime import datetime
    from codelet.web.history import _group_transcript_buckets

    def _ts(day: int, hour: int = 12) -> float:
        return datetime(2026, 12, day, hour, 0, 0).timestamp()

    a = agent(tmp_path)
    ctx = a.context
    # Simulate a session where live[0] is a later compaction summary (Dec 08) while
    # archived messages belong to earlier days (Dec 03..05), interleaved with Dec 06/08 notes.
    ctx.archived_messages = [
        {"role": "user", "content": "dec 03 question"},
        {"role": "assistant", "content": "dec 03 answer"},
        {"role": "user", "content": "dec 05 question"},
    ]
    ctx.archived_timestamps = [_ts(3, 10), _ts(3, 10), _ts(5, 11)]
    ctx.archived_costs = [0.0, 0.1, 0.0]
    ctx.messages = [
        {"role": "user", "content": "<conversation_summary>summary made on dec 08</conversation_summary>"},
        {"role": "user", "content": "dec 09 question"},
    ]
    ctx.message_timestamps = [_ts(8, 22), _ts(9, 10)]
    ctx.message_costs = [0.0, 0.0]
    notes = [
        {"ts": _ts(6, 22), "text": "dec 06 preflight"},
        {"ts": _ts(8, 21), "text": "dec 08 preflight"},
        {"ts": _ts(9, 22), "text": "dec 09 preflight"},
    ]
    view = HistoryView(ctx, _transcript, _merge_notes, notes)
    buckets = _group_transcript_buckets(view.headers, "day")
    keys = [b["key"] for b in buckets]
    assert keys == ["2026-12-03", "2026-12-05", "2026-12-06", "2026-12-08", "2026-12-09"]
    # Slicing still renders archived and live turns accurately.
    rendered = view[0:len(view)]
    texts = [m["text"] for m in rendered]
    assert "dec 03 question" in texts
    assert "dec 09 question" in texts
    assert texts.index("dec 03 question") < texts.index("dec 06 preflight") < texts.index("dec 09 question")


def test_history_view_filters_mode_change_without_stopiteration(tmp_path):
    """Sessions containing `<mode_change>` directives in live or archived JSONL
    (including stale v2 .idx caches) must slice cleanly without StopIteration."""
    a = agent(tmp_path)
    ctx = a.context
    archive = tmp_path / "sess.history.jsonl"
    rows = [
        {"ts": 100.0, "cost": 0.0, "msg": {"role": "user", "content": "start task"}},
        {"ts": 101.0, "cost": 0.01, "msg": {"role": "assistant", "content": [{"type": "text", "text": "step 1"}]}},
        {"ts": 102.0, "cost": 0.0, "msg": {"role": "user", "content": "<mode_change>\nPermission mode is now **AUTO**.\n</mode_change>"}},
        {"ts": 103.0, "cost": 0.02, "msg": {"role": "assistant", "content": [{"type": "text", "text": "step 2"}]}},
    ]
    archive.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf8")
    # Write a stale v2 .idx cache where <mode_change> was mistakenly indexed as "user"
    st = archive.stat()
    archive.with_suffix(".idx").write_text(json.dumps({
        "version": 2, "size": st.st_size, "mtime": st.st_mtime_ns,
        "entries": [[0, 100.0, "user", "start task"], [1, 101.0, "assistant", "step 1"],
                    [2, 102.0, "user", "<mode_change>"], [3, 103.0, "assistant", "step 2"]],
    }), encoding="utf8")

    ctx._disk_archive = ArchiveIndex.open(archive)
    ctx.messages = [
        {"role": "user", "content": "<mode_change>Permission mode is now **PLAN**.</mode_change>"},
        {"role": "user", "content": "follow up"},
        {"role": "assistant", "content": "done"},
    ]
    ctx.message_timestamps = [200.0, 201.0, 202.0]
    ctx.message_costs = [0.0, 0.0, 0.01]

    view = HistoryView(ctx, _transcript, _merge_notes)
    sliced = view[0:len(view)]
    roles = [m["role"] for m in sliced]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert all("<mode_change>" not in (m.get("text") or "") for m in sliced)
