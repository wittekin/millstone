import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from millstone.runtime.locks import AdvisoryLock
from millstone.runtime.parallel_state import ParallelState


class TestParallelState:
    def test_task_result_roundtrip(self, tmp_path):
        shared = tmp_path / "parallel"
        state = ParallelState(
            shared_state_dir=shared, state_lock=AdvisoryLock(tmp_path / "locks" / "state.lock")
        )

        state.write_task_result("t1", {"status": "ok", "n": 1})
        assert state.read_task_result("t1") == {"status": "ok", "n": 1}

    def test_result_replaces_previous_state_atomically(self, tmp_path, monkeypatch):
        shared = tmp_path / "parallel"
        state = ParallelState(
            shared_state_dir=shared, state_lock=AdvisoryLock(tmp_path / "locks" / "state.lock")
        )
        state.write_task_result("t1", {"n": 0})
        target = shared / "tasks" / "t1" / "result.json"
        replacement = {"n": 1, "blob": "x" * 20000}
        replace = os.replace
        published = []

        def check_before_replace(source, destination):
            assert Path(destination) == target
            assert Path(source).parent == target.parent
            assert state.read_task_result("t1") == {"n": 0}
            assert json.loads(Path(source).read_bytes()) == replacement
            replace(source, destination)
            published.append(Path(source))

        with monkeypatch.context() as patch:
            patch.setattr("millstone.runtime.parallel_state.os.replace", check_before_replace)
            state.write_task_result("t1", replacement)

        assert state.read_task_result("t1") == replacement
        assert len(published) == 1
        assert not published[0].exists()

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Concurrent worktree state access uses POSIX file sharing"
    )
    def test_atomic_write_no_partial(self, tmp_path):
        shared = tmp_path / "parallel"
        state = ParallelState(
            shared_state_dir=shared, state_lock=AdvisoryLock(tmp_path / "locks" / "state.lock")
        )

        blob = "x" * 20000
        state.write_task_result("t1", {"n": 0, "blob": blob})
        stop = threading.Event()
        reader_ready = threading.Event()
        errors: list[Exception] = []

        def reader():
            while not stop.is_set():
                try:
                    data = state.read_task_result("t1")
                    assert data is not None
                    assert data == {"n": data["n"], "blob": blob}
                    reader_ready.set()
                except Exception as e:
                    errors.append(e)
                    stop.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            assert reader_ready.wait(timeout=5.0), errors
            for n in range(1, 101):
                state.write_task_result("t1", {"n": n, "blob": blob})
        finally:
            stop.set()
            t.join(timeout=2.0)

        assert errors == []
        assert not t.is_alive()
        assert state.read_task_result("t1") == {"n": 100, "blob": blob}

    def test_taskmap_persistence(self, tmp_path):
        shared = tmp_path / "parallel"
        lock = AdvisoryLock(tmp_path / "locks" / "state.lock")
        state = ParallelState(shared_state_dir=shared, state_lock=lock)

        mapping = {"a": 1, "b": {"index": 2}}
        state.save_taskmap(mapping)
        assert state.load_taskmap() == mapping

    def test_heartbeat_roundtrip(self, tmp_path):
        shared = tmp_path / "parallel"
        state = ParallelState(
            shared_state_dir=shared, state_lock=AdvisoryLock(tmp_path / "locks" / "state.lock")
        )
        before = time.time()
        state.write_heartbeat("t1")
        hb = state.read_heartbeat("t1")
        assert hb is not None
        assert abs(hb - before) < 1.0

    def test_load_control_state_missing(self, tmp_path):
        shared = tmp_path / "parallel"
        state = ParallelState(
            shared_state_dir=shared, state_lock=AdvisoryLock(tmp_path / "locks" / "state.lock")
        )
        assert state.load_control_state() is None
