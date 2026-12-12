"""RunPodManager.find_run_pod: finished pods are removed, not waited on (#146)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import app.run_pods as run_pods_mod

from app.run_pods import RunPodManager


def _pod(name, phase, ip=None, deleting=False, deleting_for=5):
    deleted_at = datetime.now(timezone.utc) - timedelta(seconds=deleting_for)
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, labels={}, deletion_timestamp=deleted_at if deleting else None
        ),
        status=SimpleNamespace(phase=phase, pod_ip=ip),
    )


class _FakeCore:
    def __init__(self, pods, delete_error=None):
        self.pods = pods
        self.deleted = []
        self.delete_error = delete_error
        self.create_error = None

    def list_namespaced_pod(self, namespace, label_selector):
        self.selector = label_selector
        return SimpleNamespace(items=list(self.pods))

    def create_namespaced_pod(self, namespace, body):
        if self.create_error:
            raise self.create_error
        return _pod(body.metadata.name, "Pending")

    def delete_namespaced_pod(self, name, namespace, body):
        self.deleted.append(name)
        if self.delete_error:
            raise self.delete_error


def _manager(pods, **kwargs):
    mgr = RunPodManager.__new__(RunPodManager)  # skip cluster config loading
    mgr._core = _FakeCore(pods, **kwargs)
    mgr._namespace = "sus-workloads"
    return mgr


def test_finished_pod_is_deleted_and_reported_absent():
    for phase in ("Succeeded", "Failed"):
        mgr = _manager([_pod("run-a", phase)])
        assert mgr.find_run_pod("team", "app") is None
        assert mgr._core.deleted == ["run-a"]


def test_failed_delete_of_finished_pod_still_reports_absent():
    mgr = _manager([_pod("run-a", "Succeeded")], delete_error=RuntimeError("boom"))
    assert mgr.find_run_pod("team", "app") is None


def test_pod_being_deleted_is_skipped_and_left_alone():
    mgr = _manager([_pod("run-a", "Running", "10.0.0.1", deleting=True)])
    assert mgr.find_run_pod("team", "app") is None
    assert mgr._core.deleted == []


def test_running_pod_is_preferred_over_pending_and_finished():
    mgr = _manager([
        _pod("run-done", "Succeeded"),
        _pod("run-pending", "Pending"),
        _pod("run-live", "Running", "10.0.0.2"),
    ])
    found = mgr.find_run_pod("team", "app")
    assert found["name"] == "run-live" and found["pod_ip"] == "10.0.0.2"
    assert mgr._core.deleted == ["run-done"]


def test_pending_pod_is_returned_so_no_duplicate_is_created():
    mgr = _manager([_pod("run-pending", "Pending")])
    assert mgr.find_run_pod("team", "app")["name"] == "run-pending"
    assert mgr._core.deleted == []


def test_no_pods():
    mgr = _manager([])
    assert mgr.find_run_pod("team", "app") is None
    assert "sus.dev/team=team" in mgr._core.selector and "sus.dev/app=app" in mgr._core.selector


def test_deleting_pod_is_reported_only_on_request_and_never_with_an_ip():
    mgr = _manager([_pod("run-old", "Running", "10.0.0.1", deleting=True)])
    assert mgr.find_run_pod("team", "app") is None
    found = mgr.find_run_pod("team", "app", include_deleting=True)
    assert found["name"] == "run-old" and found["pod_ip"] is None


def test_usable_pod_wins_over_a_deleting_one():
    mgr = _manager([
        _pod("run-old", "Running", "10.0.0.1", deleting=True),
        _pod("run-new", "Pending"),
    ])
    assert mgr.find_run_pod("team", "app", include_deleting=True)["name"] == "run-new"


def test_pod_stuck_in_deletion_stops_blocking_a_replacement():
    mgr = _manager([_pod("run-stuck", "Running", "10.0.0.1", deleting=True, deleting_for=3600)])
    assert mgr.find_run_pod("team", "app", include_deleting=True) is None
    assert mgr._core.deleted == []


def test_create_run_pod_marks_the_app_as_recently_created(monkeypatch):
    run_pods_mod._recent_creates.clear()
    mgr = _manager([])
    monkeypatch.setattr(mgr, "_pod_manifest", lambda name, *a, **k: SimpleNamespace(
        metadata=SimpleNamespace(name=name)))
    assert not run_pods_mod.recently_created("team", "app")
    mgr.create_run_pod("team", "app", "image")
    assert run_pods_mod.recently_created("team", "app")

    mgr._core.create_error = RuntimeError("quota")
    try:
        mgr.create_run_pod("team", "other", "image")
    except RuntimeError:
        pass
    assert not run_pods_mod.recently_created("team", "other")
    run_pods_mod._recent_creates.clear()


def test_failed_create_keeps_another_attempts_reservation():
    run_pods_mod._recent_creates.clear()
    a = run_pods_mod.mark_created("team", "app")      # viewer A, still creating
    b = run_pods_mod.mark_created("team", "app")      # rollback B starts
    run_pods_mod.unmark_created("team", "app", b)     # ... and fails
    assert run_pods_mod.recently_created("team", "app")   # A is still protected
    run_pods_mod.unmark_created("team", "app", a)     # A fails too
    assert not run_pods_mod.recently_created("team", "app")

    # The other order: A fails while B is still in flight.
    a = run_pods_mod.mark_created("team", "app")
    b = run_pods_mod.mark_created("team", "app")
    run_pods_mod.unmark_created("team", "app", a)
    assert run_pods_mod.recently_created("team", "app")
    run_pods_mod._recent_creates.clear()


def test_find_run_pods_returns_every_usable_pod():
    mgr = _manager([
        _pod("run-a", "Running", "10.0.0.1"),
        _pod("run-b", "Pending"),
        _pod("run-done", "Succeeded"),
        _pod("run-going", "Running", "10.0.0.3", deleting=True),
    ])
    assert [p["name"] for p in mgr.find_run_pods("team", "app")] == ["run-a", "run-b"]
    assert mgr._core.deleted == []      # a plain lookup; it removes nothing
