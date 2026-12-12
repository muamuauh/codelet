"""Offline P3 measurements. Run from the checkout with the project's Python."""
from __future__ import annotations

import gc
import inspect
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codelet.agent_loop import AgentLoop
from codelet.config import Config
from codelet.persistence import session
from codelet.web import server


def measure_history(root: Path) -> None:
    agent = AgentLoop(Config(stream=False), client=SimpleNamespace(), workspace=root)
    ctx = agent.context
    ctx.add_user_message("first")
    ctx.add_user_message("tail")
    ctx.archived_messages = [
        {"role": "assistant" if i % 2 == 0 else "user", "content": f"{i}_" + "a" * 8192}
        for i in range(3000)
    ]
    ctx.archived_timestamps = list(range(1, 3001))
    session.SessionStore("bench", base_dir=root).record(agent)
    ctx.archived_messages = []
    kwargs = {"lazy_archive": True} if "lazy_archive" in inspect.signature(session.load_session).parameters else {}
    archive = session.archive_path("bench", root)
    for attempt in range(4):
        session._ARCHIVE_CACHE.clear()
        gc.collect()
        tracemalloc.start()
        start = time.perf_counter()
        snap = session.load_session("bench", root, **kwargs)
        session.restore_into(agent, snap)
        store = session.SessionStore("bench", base_dir=root)
        rows = server.Connection._history_transcript(SimpleNamespace(agent=agent))
        page = server._paginate_messages(rows)
        assert page["total_messages"] == 3002 and page["messages"][-1]["text"] == "tail"
        elapsed = (time.perf_counter() - start) * 1000
        peak = tracemalloc.get_traced_memory()[1]
        del rows, page, snap, store
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
        print(f"history {attempt}: {elapsed:.1f} ms, peak {peak/2**20:.2f} MiB, retained {retained/2**20:.2f} MiB")
        ctx.archived_messages = []
        if hasattr(ctx, "_disk_archive"):
            ctx._disk_archive = None
    index = archive.with_suffix(".idx")
    print("archive bytes", archive.stat().st_size, "index bytes", index.stat().st_size if index.exists() else 0)


def measure_saves(root: Path) -> None:
    agent = AgentLoop(Config(stream=False), client=SimpleNamespace(), workspace=root)
    store = session.SessionStore("logs", base_dir=root)
    sample = {"input_tokens": 5000, "output_tokens": 200, "cache_read_tokens": 3000}
    for _ in range(1000):
        agent.telemetry.record_chat("sample", sample).ts = 1797000000.01
    store.record(agent)
    written = 0
    initial_size = sum(p.stat().st_size for p in root.glob("logs*"))
    start = time.perf_counter()
    for _ in range(20):
        before = {p.name: p.stat().st_size for p in root.glob("logs*")}
        agent.telemetry.record_chat("sample", sample).ts = 1797000000.01
        store.record(agent)
        for p in root.glob("logs*"):
            written += p.stat().st_size - (0 if p == store.path else before.get(p.name, 0))
    print(f"20 saves: {written} logical bytes, {(time.perf_counter() - start) * 1000:.1f} ms")
    final_size = sum(p.stat().st_size for p in root.glob("logs*"))
    print("file sizes before/after", initial_size, final_size, "growth", final_size - initial_size)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        measure_history(Path(tmp))
        measure_saves(Path(tmp))
