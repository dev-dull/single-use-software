"""Build and run pods receive the credentials bound to their app, by reference."""

from app.credentials import CredentialStore
from app.pods import BuildPodManager
from app.run_pods import RunPodManager

from tests.fake_k8s import FakeCore

SECRET = "postgres://user:hunter2@db/prod"


def _core_with_binding():
    core = FakeCore()
    CredentialStore(core=core, namespace="sus-workloads").create(
        "Sales Database", "", {"DATABASE_URL": SECRET}, ["sales/dashboard"])
    return core


def _env(manifest):
    return {e.name: e for e in manifest.spec.containers[0].env}


def _run_manager(core):
    mgr = RunPodManager.__new__(RunPodManager)  # skip cluster config loading
    mgr._core, mgr._namespace = core, "sus-workloads"
    mgr._cpu_request = mgr._cpu_limit = "100m"
    mgr._mem_request = mgr._mem_limit = "128Mi"
    return mgr


def _build_manager(core):
    mgr = BuildPodManager.__new__(BuildPodManager)
    mgr._core, mgr._namespace, mgr._image = core, "sus-workloads", "build:test"
    mgr._cpu_request = mgr._cpu_limit = "100m"
    mgr._mem_request = mgr._mem_limit = "128Mi"
    mgr._get_repo_url = lambda: "https://example.test/repo.git"
    return mgr


def test_run_pod_gets_bound_credentials_by_reference():
    env = _env(_run_manager(_core_with_binding())._pod_manifest(
        "run-x", "sales", "dashboard", "build:test"))
    ref = env["DATABASE_URL"].value_from.secret_key_ref
    assert (ref.name, ref.key, ref.optional) == ("sales-database", "DATABASE_URL", True)
    assert env["DATABASE_URL"].value is None
    assert env["SUS_CREDENTIAL_KEYS"].value == "DATABASE_URL"
    assert env["APP_TEAM"].value == "sales"          # the platform's own entries are intact
    assert env["GIT_TOKEN"].value_from.secret_key_ref.name == "sus-git-token"


def test_run_pod_for_another_app_gets_nothing():
    env = _env(_run_manager(_core_with_binding())._pod_manifest(
        "run-y", "sales", "other", "build:test"))
    assert "DATABASE_URL" not in env and "SUS_CREDENTIAL_KEYS" not in env


def test_build_pod_gets_bound_credentials_by_reference():
    manifest = _build_manager(_core_with_binding())._pod_manifest(
        name="build-x", user_id="alice", app_slug="dashboard", branch="b", team="sales")
    env = _env(manifest)
    assert env["DATABASE_URL"].value_from.secret_key_ref.name == "sales-database"
    assert env["SUS_CREDENTIAL_KEYS"].value == "DATABASE_URL"
    assert env["ANTHROPIC_API_KEY"].value_from.secret_key_ref.name == "sus-anthropic-api-key"
    assert SECRET not in repr(manifest)


def test_build_pod_for_another_app_gets_nothing():
    env = _env(_build_manager(_core_with_binding())._pod_manifest(
        name="build-y", user_id="alice", app_slug="other", branch="b", team="sales"))
    assert "DATABASE_URL" not in env


def test_a_bound_key_cannot_replace_a_platform_variable():
    core = _core_with_binding()
    core.secrets["sales-database"]["data"]["GIT_TOKEN"] = "eA=="   # added by hand
    core.secrets["sales-database"]["data"]["APP_TEAM"] = "eA=="
    env_list = _run_manager(core)._pod_manifest(
        "run-x", "sales", "dashboard", "build:test").spec.containers[0].env
    names = [e.name for e in env_list]
    assert names.count("GIT_TOKEN") == 1 and names.count("APP_TEAM") == 1
    assert _env(_run_manager(core)._pod_manifest(
        "run-x", "sales", "dashboard", "build:test"))["GIT_TOKEN"].value_from.secret_key_ref.name == "sus-git-token"


def test_anonymous_builder_gets_no_credentials():
    # Pods reach the build route as "guest", and a build session has a terminal.
    for user in ("guest", ""):
        env = _env(_build_manager(_core_with_binding())._pod_manifest(
            name="build-g", user_id=user, app_slug="dashboard", branch="b", team="sales"))
        assert "DATABASE_URL" not in env and "SUS_CREDENTIAL_KEYS" not in env
