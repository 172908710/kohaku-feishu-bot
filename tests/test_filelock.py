"""FileLock tests: cross-process semantics on this platform."""

from __future__ import annotations

import multiprocessing as mp

import pytest

import kohaku_feishu.filelock as fl
from kohaku_feishu.filelock import FileLock, LockTimeout


def _child_try_lock(path: str, out_q: mp.Queue) -> None:  # pragma: no cover
    lock = FileLock(path)
    ok = lock.acquire(blocking=False)
    out_q.put(ok)
    if ok:
        lock.release()


class TestFileLock:
    def test_reentrant_within_object(self, tmp_path):
        lock = FileLock(tmp_path / "a.lock")
        assert lock.acquire(blocking=False)
        assert lock.held
        assert lock.acquire(blocking=False)  # second acquire is a no-op
        lock.release()
        assert not lock.held
        lock.release()  # double release is a no-op

    def test_second_object_blocks(self, tmp_path):
        first = FileLock(tmp_path / "a.lock")
        second = FileLock(tmp_path / "a.lock")
        assert first.acquire(blocking=False)
        assert not second.acquire(blocking=False)
        first.release()
        assert second.acquire(blocking=False)
        second.release()

    def test_context_manager(self, tmp_path):
        path = tmp_path / "a.lock"
        with FileLock(path):
            other = FileLock(path)
            assert not other.acquire(blocking=False)
        assert FileLock(path).acquire(blocking=False)

    def test_release_allows_reacquire_with_new_object(self, tmp_path):
        # The lock lives on the file, not the object; a released object can
        # be replaced and the new one can take the lock again.
        path = tmp_path / "a.lock"
        lock = FileLock(path)
        assert lock.acquire(blocking=False)
        lock.release()
        fresh = FileLock(path)
        assert fresh.acquire(blocking=False)
        fresh.release()

    def test_blocking_acquire_times_out_with_clean_error(self, tmp_path, monkeypatch):
        # Controller finding 14: after the wait budget the caller gets a
        # LockTimeout (not "Bad file descriptor" from a double close), and
        # the fd is closed exactly once so the file stays usable.
        monkeypatch.setattr(fl, "_BLOCK_TIMEOUT", 0.05)
        holder = FileLock(tmp_path / "t.lock")
        assert holder.acquire(blocking=False)
        waiter = FileLock(tmp_path / "t.lock")
        with pytest.raises(LockTimeout):
            waiter.acquire()
        assert waiter.held is False
        # Releasing the holder frees the path for a later acquire.
        holder.release()
        assert waiter.acquire(blocking=False)
        waiter.release()

    def test_timeout_error_does_not_close_foreign_fds(self, tmp_path, monkeypatch):
        # A timeout must not corrupt the fd table: after several timeouts
        # the path is still lockable and no stray "bad descriptor" raises.
        monkeypatch.setattr(fl, "_BLOCK_TIMEOUT", 0.02)
        holder = FileLock(tmp_path / "t.lock")
        holder.acquire(blocking=False)
        for _ in range(3):
            with pytest.raises(LockTimeout):
                FileLock(tmp_path / "t.lock").acquire()
        holder.release()
        final = FileLock(tmp_path / "t.lock")
        assert final.acquire(blocking=False)
        final.release()

    def test_unreleased_lock_blocks_others_until_close(self, tmp_path):
        # Documented Windows/POSIX difference: closing the fd releases the
        # region on both, but an *open* fd that was locked still blocks.
        path = tmp_path / "a.lock"
        import gc

        lock = FileLock(path)
        assert lock.acquire(blocking=False)
        other = FileLock(path)
        try:
            assert not other.acquire(blocking=False)
        finally:
            lock.release()  # explicit release keeps the fd story clear
        assert other.acquire(blocking=False)
        other.release()
        del lock, other
        gc.collect()

    def test_cross_process_mutual_exclusion(self, tmp_path):
        ctx = mp.get_context("spawn")
        path = tmp_path / "cross.lock"
        parent = FileLock(path)
        assert parent.acquire(blocking=False)
        out_q: mp.Queue = ctx.Queue()
        child = ctx.Process(target=_child_try_lock, args=(str(path), out_q))
        child.start()
        child.join(timeout=30)
        assert not child.is_alive()
        assert out_q.get(timeout=5) is False  # child could not take it
        parent.release()
        # Now a fresh child can.
        out2: mp.Queue = ctx.Queue()
        child2 = ctx.Process(target=_child_try_lock, args=(str(path), out2))
        child2.start()
        child2.join(timeout=30)
        assert not child2.is_alive()
        assert out2.get(timeout=5) is True

    def test_missing_parent_dir_is_created(self, tmp_path):
        lock = FileLock(tmp_path / "deep" / "nested" / "a.lock")
        assert lock.acquire(blocking=False)
        lock.release()

    @pytest.mark.parametrize("mode", [0o600])
    def test_created_with_owner_mode(self, tmp_path, mode):
        import os
        import stat

        lock = FileLock(tmp_path / "m.lock")
        lock.acquire(blocking=False)
        try:
            if os.name == "posix":
                assert stat.S_IMODE(os.stat(lock.path).st_mode) == mode
        finally:
            lock.release()
