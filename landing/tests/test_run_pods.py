"""RunPodManager.find_run_pod: finished pods are removed, not waited on (#146)."""

from types import SimpleNamespace

from app.run_pods import RunPodManager


def _pod(name, phase, ip=None, deleting=False):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name, labels={}, deletion_timestamp="2026-01-01T00:00:00Z" if deleting else None
        ),
        status=SimpleNamespace(phase=phase, pod_ip=ip),
    )


class _FakeCore:
    def __init__(self, pods, delete_error=None):
        self.pods = pods
        self.deleted = []
        self.delete_error = delete_error

    def list_namespaced_pod(self, namespace, label_selector):
        self.selector = label_selector
        return SimpleNamespace(items=list(self.pods))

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
