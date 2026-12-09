"""Tests for the repo-sync background loop configuration (#124)."""

import app.repo_sync as repo_sync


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
