"""Tests for the repo-sync background loop configuration (#124)."""

import asyncio
import os
import subprocess
import threading
import time

import app.repo_sync as repo_sync
import pytest


def test_sync_interval_defaults_when_unset(monkeypatch):
    monkeypatch.delenv("SUS_REPO_SYNC_INTERVAL", raising=False)
    assert repo_sync._sync_interval() == repo_sync.DEFAULT_SYNC_INTERVAL_SECONDS


def test_sync_interval_reads_env(monkeypatch):
    monkeypatch.setenv("SUS_REPO_SYNC_INTERVAL", "300")
    assert repo_sync._sync_interval() == 300


def test_sync_interval_rejects_invalid(monkeypatch):
    # A zero/negative interval would spin the loop; garbage must not crash it.
    for bad in ("0", "-5", "abc", ""):
        monkeypatch.setenv("SUS_REPO_SYNC_INTERVAL", bad)
        assert repo_sync._sync_interval() == repo_sync.DEFAULT_SYNC_INTERVAL_SECONDS


# --- #126: a timed-out command must not leave its children running --------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_run_timeout_kills_the_whole_process_group(tmp_path):
    # The shell backgrounds a long sleep (the "git-remote-https" stand-in),
    # records its pid, then hangs — so only killing the group stops the sleep.
    pidfile = tmp_path / "child.pid"
    script = f"sleep 60 & echo $! > {pidfile}; wait"
    with pytest.raises(subprocess.TimeoutExpired):
        repo_sync._run(["sh", "-c", script], cwd=tmp_path, timeout=1)

    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child), "grandchild survived the timeout"


def test_run_returns_output_and_exit_code(tmp_path):
    result = repo_sync._run(["sh", "-c", "echo out; echo err >&2; exit 3"],
                            cwd=tmp_path, timeout=10)
    assert (result.returncode, result.stdout, result.stderr) == (3, "out\n", "err\n")


# --- #127: the loop survives a failing first sync and stays off the loop --

def test_sync_loop_survives_a_failing_first_sync(monkeypatch):
    calls = []

    def flaky():
        calls.append(threading.current_thread())
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("git", 60)
        return True

    monkeypatch.setattr(repo_sync, "clone_or_pull", flaky)

    async def run():
        task = asyncio.create_task(repo_sync.start_sync_loop(interval_seconds=0.01))
        for _ in range(200):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert len(calls) >= 3, "loop stopped after the first sync raised"
    # Syncs run in a worker thread, not on the event loop's thread.
    assert all(t is not threading.main_thread() for t in calls)


def test_clone_or_pull_calls_never_overlap(monkeypatch):
    # The background thread and the direct callers (publish, setup) share one
    # clone; overlapping gits would fight over index.lock.
    active = 0
    overlapped = False

    def slow_sync():
        nonlocal active, overlapped
        active += 1
        overlapped = overlapped or active > 1
        time.sleep(0.05)
        active -= 1
        return True

    monkeypatch.setattr(repo_sync, "_clone_or_pull", slow_sync)
    threads = [threading.Thread(target=repo_sync.clone_or_pull) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not overlapped


def test_sync_now_runs_off_the_event_loop_and_never_raises(monkeypatch):
    seen = []

    def failing():
        seen.append(threading.current_thread())
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr(repo_sync, "clone_or_pull", failing)
    asyncio.run(repo_sync.sync_now())  # must not raise
    assert seen and seen[0] is not threading.main_thread()
