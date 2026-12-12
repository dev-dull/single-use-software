"""Restarting an app after a credential change keeps its image and forgets its address."""

import app.credential_restart as restart
import app.routes.run as run_routes
import app.run_pods as run_pods_mod
import pytest


class _Mgr:
    def __init__(self, pods=None, appear_after=None, fail_delete=False, fail_create=False):
        self.pods = dict(pods or {})          # (team, app) -> pod dict
        self.appear_after = appear_after      # finds before a pod shows up
        self.finds = 0
        self.deleted, self.created = [], []
        self.fail_delete, self.fail_create = fail_delete, fail_create

    def find_run_pod(self, team, app_slug, **_kwargs):
        self.finds += 1
        if self.appear_after is not None and self.finds > self.appear_after:
            return {"name": "run-late", "image": "img:late"}
        return self.pods.get((team, app_slug))

    def delete_run_pod(self, name):
        if self.fail_delete:
            raise RuntimeError("forbidden")
        self.deleted.append(name)

    def create_run_pod(self, team, app_slug, image):
        if self.fail_create:
            raise RuntimeError("quota")
        self.created.append((team, app_slug, image))
        return {"name": "run-new"}


@pytest.fixture
def use(monkeypatch):
    monkeypatch.setattr(restart, "_IN_FLIGHT_WAIT_SECONDS", 1.2)
    run_pods_mod._recent_creates.clear()
    run_routes._run_pod_ips.clear()

    def install(mgr):
        monkeypatch.setattr(run_pods_mod, "RunPodManager", lambda: mgr)
        return mgr

    yield install
    run_pods_mod._recent_creates.clear()
    run_routes._run_pod_ips.clear()


def test_restart_recreates_with_the_same_image_and_forgets_the_address(use):
    mgr = use(_Mgr({("sales", "dashboard"): {"name": "run-old", "image": "registry/app:v3"}}))
    run_routes._run_pod_ips[("sales", "dashboard")] = (0.0, True, "10.0.0.1")
    assert restart.restart_run_pods(["sales/dashboard"]) == []
    assert mgr.deleted == ["run-old"]
    assert mgr.created == [("sales", "dashboard", "registry/app:v3")]   # not the default image
    assert ("sales", "dashboard") not in run_routes._run_pod_ips


def test_app_with_no_pod_is_left_to_start_on_demand(use):
    mgr = use(_Mgr())
    assert restart.restart_run_pods(["sales/dashboard"]) == []
    assert mgr.deleted == [] and mgr.created == []


def test_failed_delete_is_reported_and_other_apps_still_restart(use):
    mgr = use(_Mgr({("a", "one"): {"name": "run-1", "image": "i"},
                    ("a", "two"): {"name": "run-2", "image": "i"}}, fail_delete=True))
    assert restart.restart_run_pods(["a/one", "a/two"]) == ["a/one", "a/two"]


def test_failed_replacement_is_not_a_failed_restart(use):
    # The old pod is gone; the run route starts a new one on the next request.
    mgr = use(_Mgr({("a", "one"): {"name": "run-1", "image": "i"}}, fail_create=True))
    assert restart.restart_run_pods(["a/one"]) == []
    assert mgr.deleted == ["run-1"]


def test_pod_being_created_right_now_is_waited_for_and_replaced(use):
    # It may have been built with the old bindings.
    run_pods_mod.mark_created("a", "one")
    mgr = use(_Mgr(appear_after=2))
    assert restart.restart_run_pods(["a/one"]) == []
    assert mgr.deleted == ["run-late"] and mgr.created == [("a", "one", "img:late")]


def test_pod_being_created_that_never_appears_is_reported(use):
    run_pods_mod.mark_created("a", "one")
    use(_Mgr())
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]


def test_unreachable_cluster_reports_every_app(monkeypatch):
    def boom():
        raise RuntimeError("no cluster")

    monkeypatch.setattr(run_pods_mod, "RunPodManager", boom)
    assert restart.restart_run_pods(["a/one", "a/two"]) == ["a/one", "a/two"]
