"""Run route: the live run pod wins over the address stored at publish (#150),
and a finished pod is replaced instead of waited on (#146)."""

import asyncio
import threading

import app.repo_sync as repo_sync
import app.routes.run as run_mod
import app.run_pods as run_pods_mod
import pytest
from app.deps import resolve_identity
from app.identity import UserIdentity
from app.main import app
from fastapi.responses import Response
from fastapi.testclient import TestClient

_USER = UserIdentity(id="alice", display_name="Alice", groups=["default"])


class _Store:
    def __init__(self, pod_ip=None):
        self.pod_ip = pod_ip

    def get(self, _team, _app):
        return {"pod_ip": self.pod_ip} if self.pod_ip else None


class _RunPods:
    """find_run_pod returns each queued answer in turn, then the last one."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.finds = 0
        self.created = []

    def find_run_pod(self, _team, _app, **_kwargs):
        self.finds += 1
        if len(self.answers) > 1:
            return self.answers.pop(0)
        return self.answers[0] if self.answers else None

    def create_run_pod(self, **kwargs):
        self.created.append(kwargs)
        return {"name": "run-new", "pod_ip": None, "phase": "Pending"}


def _pod(ip):
    return {"name": "run-x", "phase": "Running" if ip else "Pending", "pod_ip": ip}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    (clone / "team" / "app").mkdir(parents=True)
    (clone / "team" / "app" / "sus.json").write_text("{}")
    monkeypatch.setattr(repo_sync, "APPS_DIR", clone)
    monkeypatch.setenv("SUS_BUILD_IMAGE", "build:test")
    run_mod._run_pod_ips.clear()
    run_mod._run_pod_replaced_at.clear()
    run_pods_mod._recent_creates.clear()

    live = set()
    calls = []

    async def fake_proxy(request, pod_ip, pod_port=3000, path="/", identity=None):
        calls.append(pod_ip)
        if pod_ip in live:
            return Response(content=f"APP@{pod_ip}", status_code=200)
        return Response(content="Bad Gateway", status_code=502)

    monkeypatch.setattr(run_mod, "http_proxy", fake_proxy)

    def setup(store, pods):
        monkeypatch.setattr(run_mod, "_get_published_store", lambda: store)
        monkeypatch.setattr(run_mod, "_get_run_pod_mgr", lambda: pods)

    app.dependency_overrides[resolve_identity] = lambda: _USER
    yield setup, live, calls, TestClient(app)
    app.dependency_overrides.clear()
    run_mod._run_pod_ips.clear()
    run_pods_mod._recent_creates.clear()


def test_live_run_pod_wins_over_stale_stored_ip(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.2")
    setup(_Store("10.0.0.1"), _RunPods(_pod("10.0.0.2")))
    assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.2"
    assert calls == ["10.0.0.2"]


def test_stored_ip_is_used_when_there_is_no_run_pod(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.1")
    setup(_Store("10.0.0.1"), _RunPods())
    assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.1"


def test_lookup_is_reused_between_requests(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.2")
    pods = _RunPods(_pod("10.0.0.2"))
    setup(_Store(), pods)
    for _ in range(3):
        assert client.get("/run/team/app/proxy/x").status_code == 200
    assert pods.finds == 1


def test_replaced_pod_is_found_again_after_a_502(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.2")
    pods = _RunPods(_pod("10.0.0.2"))
    setup(_Store(), pods)
    assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.2"

    # The pod is replaced; the remembered address is now dead.
    live.clear(); live.add("10.0.0.3")
    pods.answers = [_pod("10.0.0.3")]
    assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.3"
    assert calls == ["10.0.0.2", "10.0.0.2", "10.0.0.3"]
    assert pods.created == []


def test_stale_stored_ip_with_no_pod_creates_one_instead_of_looping(harness):
    setup, live, calls, client = harness
    pods = _RunPods()  # e.g. the only pod had finished and was removed
    setup(_Store("10.0.0.1"), pods)
    r = client.get("/run/team/app/proxy/")
    assert r.status_code == 200 and "Starting" in r.text
    assert len(pods.created) == 1


def test_pending_pod_shows_starting_page_without_creating_another(harness):
    setup, live, calls, client = harness
    pods = _RunPods(_pod(None))
    setup(_Store("10.0.0.1"), pods)
    r = client.get("/run/team/app/proxy/")
    assert "Starting" in r.text and pods.created == []


def test_failed_lookup_falls_back_to_stored_ip(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.1")

    class _Broken(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            raise RuntimeError("kubernetes unavailable")

    setup(_Store("10.0.0.1"), _Broken())
    assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.1"


def test_burst_of_requests_creates_only_one_pod(harness):
    setup, live, calls, client = harness
    pods = _RunPods()  # the new pod is not visible to a lookup yet
    setup(_Store(), pods)
    for _ in range(4):
        assert "Starting" in client.get("/run/team/app/proxy/").text
    assert len(pods.created) == 1


def test_no_pod_is_remembered_briefly_then_looked_up_again(harness, monkeypatch):
    setup, live, calls, client = harness
    live.add("10.0.0.1")
    pods = _RunPods()
    setup(_Store("10.0.0.1"), pods)  # served from the publish-time address
    for _ in range(3):
        assert client.get("/run/team/app/proxy/").text == "APP@10.0.0.1"
    assert pods.finds == 1

    monkeypatch.setattr(run_mod, "_RUN_POD_MISS_TTL_SECONDS", 0.0)
    client.get("/run/team/app/proxy/")
    assert pods.finds == 2


def test_failed_create_can_be_retried(harness):
    setup, live, calls, client = harness

    class _FailsOnce(_RunPods):
        def create_run_pod(self, **kwargs):
            self.created.append(kwargs)
            if len(self.created) == 1:
                raise RuntimeError("quota")
            return {"name": "run-new"}

    pods = _FailsOnce()
    setup(_Store(), pods)
    assert client.get("/run/team/app/proxy/").status_code == 503
    assert "Starting" in client.get("/run/team/app/proxy/").text
    assert len(pods.created) == 2


def test_stored_ip_is_not_used_while_a_run_pod_is_starting(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.1")  # the stored address answers, but is no longer ours
    pods = _RunPods(_pod(None))
    setup(_Store("10.0.0.1"), pods)
    r = client.get("/run/team/app/proxy/")
    assert "Starting" in r.text
    assert calls == [] and pods.created == []


def test_post_is_not_replayed_after_a_502(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.2")
    pods = _RunPods(_pod("10.0.0.2"))
    setup(_Store(), pods)
    assert client.get("/run/team/app/proxy/").status_code == 200

    live.clear(); live.add("10.0.0.3")
    pods.answers = [_pod("10.0.0.3")]
    calls.clear()
    client.post("/run/team/app/proxy/increment")
    assert calls == ["10.0.0.2"]  # not sent again to the new pod
    # The fresh lookup still happened, so the next request reaches the new pod.
    assert client.post("/run/team/app/proxy/increment").text == "APP@10.0.0.3"


def test_overlapping_requests_create_only_one_pod(harness):
    setup, live, calls, client = harness
    both_looking = threading.Barrier(2, timeout=5)

    class _SlowFind(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            if self.gate:
                both_looking.wait()  # hold until both requests are mid-lookup
            return None

    pods = _SlowFind()
    pods.gate = False
    setup(_Store(), pods)
    run_mod._run_pod_ips[("team", "app")] = (__import__("time").monotonic(), False, None)
    pods.gate = True

    import httpx

    async def burst():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            return await asyncio.gather(
                c.get("/run/team/app/proxy/"), c.get("/run/team/app/proxy/")
            )

    responses = asyncio.run(burst())
    assert all("Starting" in r.text for r in responses)
    assert len(pods.created) == 1


def test_unusable_names_never_reach_the_lookup_or_its_cache(harness):
    setup, live, calls, client = harness
    live.add("10.0.0.1")
    pods = _RunPods(_pod("10.0.0.1"))
    setup(_Store("10.0.0.1"), pods)
    for url in ("/run/a,b/app/proxy/", "/run/team/x%20in%20(y)/proxy/", "/run/.git/app/proxy/"):
        assert client.get(url).status_code == 503
    assert pods.finds == 0 and calls == [] and run_mod._run_pod_ips == {}


def test_lookup_cache_is_bounded(harness, monkeypatch):
    setup, live, calls, client = harness
    setup(_Store(), _RunPods())
    monkeypatch.setattr(run_mod, "_RUN_POD_CACHE_MAX_ENTRIES", 5)
    for i in range(40):
        client.get(f"/run/team/probe{i}/proxy/")
    assert len(run_mod._run_pod_ips) <= 5


def test_pod_being_deleted_blocks_a_viewer_created_pod(harness):
    # During a publish or rollback the old pod is deleted and the new one is
    # created by that operation; a viewer's request must not add a second.
    setup, live, calls, client = harness

    class _Deleting(_RunPods):
        def find_run_pod(self, _team, _app, include_deleting=False):
            self.finds += 1
            return {"name": "run-old", "pod_ip": None, "deleting": True} if include_deleting else None

    pods = _Deleting()
    setup(_Store(), pods)
    assert "Starting" in client.get("/run/team/app/proxy/").text
    assert pods.created == []


def test_slow_lookup_does_not_replace_a_newer_answer(harness):
    setup, live, calls, client = harness
    first_started = threading.Event()
    release_first = threading.Event()

    class _Ordered(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            if self.finds == 1:
                first_started.set()
                release_first.wait(5)
                return _pod("10.0.0.1")  # an old view of the cluster
            return _pod("10.0.0.2")

    setup(_Store(), _Ordered())

    async def scenario():
        slow = asyncio.create_task(run_mod._run_pod_lookup("team", "app"))
        await asyncio.to_thread(first_started.wait, 5)
        await asyncio.sleep(0.01)
        fast = await run_mod._run_pod_lookup("team", "app", fresh=True)
        release_first.set()
        return await slow, fast

    slow, fast = asyncio.run(scenario())
    assert fast == (True, "10.0.0.2")
    assert slow == (True, "10.0.0.2")
    assert run_mod._run_pod_ips[("team", "app")][2] == "10.0.0.2"


def test_failed_older_lookup_keeps_a_newer_answer(harness):
    setup, live, calls, client = harness
    first_started = threading.Event()
    release_first = threading.Event()

    class _FirstFails(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            if self.finds == 1:
                first_started.set()
                release_first.wait(5)
                raise RuntimeError("kubernetes hiccup")
            return _pod("10.0.0.2")

    setup(_Store("10.0.0.1"), _FirstFails())

    async def scenario():
        slow = asyncio.create_task(run_mod._run_pod_lookup("team", "app"))
        await asyncio.to_thread(first_started.wait, 5)
        await asyncio.sleep(0.01)
        await run_mod._run_pod_lookup("team", "app", fresh=True)
        release_first.set()
        return await slow

    assert asyncio.run(scenario()) == (True, "10.0.0.2")
    assert run_mod._run_pod_ips[("team", "app")][2] == "10.0.0.2"


def test_pod_created_by_publish_or_rollback_stops_an_auto_create(harness):
    # The lookup saw nothing, but a rollback created the successor meanwhile.
    setup, live, calls, client = harness

    class _RollbackDuringLookup(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            run_pods_mod.mark_created("team", "app")  # what create_run_pod does
            return None

    pods = _RollbackDuringLookup()
    setup(_Store(), pods)
    run_mod._run_pod_ips[("team", "app")] = (__import__("time").monotonic(), False, None)
    assert "Starting" in client.get("/run/team/app/proxy/").text
    assert pods.created == []


def test_lookup_in_flight_when_the_pod_is_replaced_does_not_remember_the_old_address(harness):
    setup, live, calls, client = harness
    started, release = threading.Event(), threading.Event()

    class _ReplacedMidLookup(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            if self.finds == 1:
                started.set()
                release.wait(5)
                return _pod("10.0.0.1")       # the pod that is about to be replaced
            return _pod("10.0.0.2")

    setup(_Store(), _ReplacedMidLookup())

    async def scenario():
        slow = asyncio.create_task(run_mod._run_pod_lookup("team", "app"))
        await asyncio.to_thread(started.wait, 5)
        run_mod.forget_run_pod("team", "app")     # what a credential restart does
        release.set()
        return await slow

    assert asyncio.run(scenario()) == (True, "10.0.0.2")
    assert run_mod._run_pod_ips[("team", "app")][2] == "10.0.0.2"


def test_lookup_replaced_twice_reports_a_pod_without_an_address(harness):
    # "No pod" would send the request to the publish-time address.
    setup, live, calls, client = harness

    class _AlwaysReplaced(_RunPods):
        def find_run_pod(self, _team, _app, **_kwargs):
            self.finds += 1
            run_mod.forget_run_pod("team", "app")     # replaced during every lookup
            return None

    pods = _AlwaysReplaced()
    setup(_Store("10.0.0.9"), pods)
    assert asyncio.run(run_mod._run_pod_lookup("team", "app")) == (True, None)
    assert pods.finds == 2 and ("team", "app") not in run_mod._run_pod_ips
