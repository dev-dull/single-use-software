"""Restarting an app after a credential change keeps its image and forgets its address."""

import app.credential_restart as restart
import app.routes.run as run_routes
import app.run_pods as run_pods_mod
import pytest


class _Mgr:
    def __init__(self, pods=None, appear_after=None, fail_delete=False, fail_create=False):
        self.pods = dict(pods or {})          # (team, app) -> [pod dict, ...]
        self.appear_after = appear_after      # finds before a pod shows up
        self.finds = 0
        self.deleted, self.created = [], []
        self.fail_delete, self.fail_create = fail_delete, fail_create
        self.timeouts, self.strict = [], []

    def find_run_pods(self, team, app_slug, timeout=None):
        self.timeouts.append(timeout)
        self.finds += 1
        if self.appear_after is not None and self.finds > self.appear_after:
            return [{"name": "run-late", "image": "img:late"}]
        return list(self.pods.get((team, app_slug), []))

    def delete_run_pod(self, name):
        if self.fail_delete:
            raise RuntimeError("forbidden")
        self.deleted.append(name)

    def create_run_pod(self, team, app_slug, image, strict_credentials=False):
        self.strict.append(strict_credentials)
        if self.fail_create:
            raise RuntimeError("quota")
        self.created.append((team, app_slug, image))
        return {"name": "run-new"}


@pytest.fixture(autouse=True)
def _no_leftover_pending():
    restart._pending.clear()
    yield
    restart._pending.clear()


@pytest.fixture
def use(monkeypatch):
    monkeypatch.setattr(restart, "_IN_FLIGHT_WAIT_SECONDS", 1.2)
    run_pods_mod._recent_creates.clear()
    run_routes._run_pod_ips.clear()

    import app.credentials as creds

    monkeypatch.setattr(creds.CredentialStore, "for_app", lambda self, team, app_slug: [])

    def install(mgr):
        mgr._core, mgr._namespace = object(), "sus-workloads"
        monkeypatch.setattr(run_pods_mod, "RunPodManager", lambda: mgr)
        return mgr

    yield install
    run_pods_mod._recent_creates.clear()
    run_routes._run_pod_ips.clear()


def test_restart_recreates_with_the_same_image_and_forgets_the_address(use):
    mgr = use(_Mgr({("sales", "dashboard"): [{"name": "run-old", "image": "registry/app:v3"}]}))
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
    class _FailsOnRun1(_Mgr):
        def delete_run_pod(self, name):
            if name == "run-1":
                raise RuntimeError("forbidden")
            self.deleted.append(name)

    mgr = use(_FailsOnRun1({("a", "one"): [{"name": "run-1", "image": "i"}],
                            ("a", "two"): [{"name": "run-2", "image": "i"}]}))
    assert restart.restart_run_pods(["a/one", "a/two"]) == ["a/one"]
    assert mgr.deleted == ["run-2"] and mgr.created == [("a", "two", "i")]


def test_restart_is_refused_when_credentials_cannot_be_looked_up(use, monkeypatch):
    import app.credentials as creds

    def boom(self, team, app_slug):
        raise RuntimeError("index unreadable")

    monkeypatch.setattr(creds.CredentialStore, "for_app", boom)
    mgr = use(_Mgr({("a", "one"): [{"name": "run-1", "image": "i"}]}))
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]
    assert mgr.deleted == [] and mgr.created == []       # the working pod is left alone


def test_failed_replacement_is_reported(use):
    # The old pod is gone and the run route would start one with the default
    # image, which may not be the version that was running.
    mgr = use(_Mgr({("a", "one"): [{"name": "run-1", "image": "i"}]}, fail_create=True))
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]
    assert mgr.deleted == ["run-1"]


def test_every_run_pod_of_the_app_is_replaced_by_one(use):
    # Overlapping operations can leave two; both hold the old environment.
    mgr = use(_Mgr({("a", "one"): [{"name": "run-1", "image": "img:v2"},
                                   {"name": "run-2", "image": "img:v2"}]}))
    assert restart.restart_run_pods(["a/one"]) == []
    assert mgr.deleted == ["run-1", "run-2"]
    assert mgr.created == [("a", "one", "img:v2")]


def test_restarts_of_one_app_do_not_overlap(use):
    import threading

    inside = {"now": 0, "max": 0}

    class _Slow(_Mgr):
        def find_run_pods(self, team, app_slug, timeout=None):
            inside["now"] += 1
            inside["max"] = max(inside["max"], inside["now"])
            __import__("time").sleep(0.05)
            inside["now"] -= 1
            return []

    use(_Slow())
    threads = [threading.Thread(target=restart.restart_run_pods, args=(["a/one"],)) for _ in range(4)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert inside["max"] == 1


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


def test_replacement_is_created_strictly_and_in_flight_lookups_are_bounded(use):
    mgr = use(_Mgr({("a", "one"): [{"name": "run-1", "image": "i"}]}))
    restart.restart_run_pods(["a/one"])
    assert mgr.strict == [True]        # never swap a working pod for one without credentials

    run_pods_mod.mark_created("a", "two")
    waiting = use(_Mgr(appear_after=2))
    restart.restart_run_pods(["a/two"])
    assert waiting.timeouts and all(0 < t <= 1.2 for t in waiting.timeouts)


def test_failed_restarts_are_remembered_until_one_succeeds(use):
    use(_Mgr({("a", "one"): [{"name": "run-1", "image": "i"}]}, fail_delete=True))
    restart.restart_run_pods(["a/one"])
    assert restart.pending_restarts() == ["a/one"]
    use(_Mgr({("a", "one"): [{"name": "run-1", "image": "i"}]}))
    assert restart.restart_run_pods(restart.pending_restarts()) == []
    assert restart.pending_restarts() == []


def test_retry_after_a_failed_replacement_uses_the_image_that_was_running(use):
    use(_Mgr({("a", "one"): [{"name": "run-1", "image": "registry/app:v3"}]}, fail_create=True))
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]
    # The pod is gone now. A retry must still start the version that was
    # running, not report success with nothing created.
    retry = use(_Mgr())
    assert restart.restart_run_pods(restart.pending_restarts()) == []
    assert retry.created == [("a", "one", "registry/app:v3")]
    assert restart.pending_restarts() == []


def test_results_are_recorded_in_the_order_restarts_happen(use):
    import threading

    first_done = threading.Event()

    class _SecondFails(_Mgr):
        calls = 0

        def find_run_pods(self, team, app_slug, timeout=None):
            _SecondFails.calls += 1
            if _SecondFails.calls == 2:
                raise RuntimeError("cluster hiccup")
            return []

    use(_SecondFails())
    assert restart.restart_run_pods(["a/one"]) == []           # succeeds first
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]    # then a later one fails
    assert restart.pending_restarts() == ["a/one"]             # and stays recorded


def test_image_is_kept_when_a_delete_raises_so_the_retry_starts_that_version(use):
    use(_Mgr({("a", "one"): [{"name": "run-1", "image": "registry/app:v3"}]}, fail_delete=True))
    assert restart.restart_run_pods(["a/one"]) == ["a/one"]
    # The delete did take effect after all; nothing is running on the retry.
    retry = use(_Mgr())
    assert restart.restart_run_pods(restart.pending_restarts()) == []
    assert retry.created == [("a", "one", "registry/app:v3")]
