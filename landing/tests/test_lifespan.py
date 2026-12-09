"""The app's background tasks start and stop with its lifespan."""

import asyncio

import app.main as main
import app.repo_sync as repo_sync
from fastapi.testclient import TestClient


def test_lifespan_starts_and_cancels_background_tasks(monkeypatch):
    events = []

    def fake_loop(name):
        async def loop(*_args, **_kwargs):
            events.append(f"{name} started")
            try:
                await asyncio.Event().wait()
            finally:
                events.append(f"{name} stopped")
        return loop

    # The real managers need a cluster; the loops would touch git and k8s.
    monkeypatch.setattr(main, "BuildPodManager", lambda: object())
    monkeypatch.setattr(main, "SessionStore", lambda: object())
    monkeypatch.setattr(main, "start_cleanup_loop", fake_loop("cleanup"))
    monkeypatch.setattr(repo_sync, "start_sync_loop", fake_loop("sync"))

    with TestClient(main.app) as client:
        assert client.get("/healthz").status_code == 200
        assert sorted(events) == ["cleanup started", "sync started"]

    assert sorted(events) == [
        "cleanup started", "cleanup stopped", "sync started", "sync stopped",
    ]
