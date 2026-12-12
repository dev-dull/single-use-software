"""CredentialStore: Secrets plus a platform-owned index, and never a value out."""

import base64
import json

import pytest
from app.credentials import (
    INDEX_CONFIGMAP, CredentialError, CredentialStore, env_for_app, injectable_keys,
    key_problem, normalise_apps, slugify,
)
from kubernetes.client.rest import ApiException

from tests.fake_k8s import FakeCore


@pytest.fixture
def core():
    return FakeCore()


@pytest.fixture
def store(core):
    return CredentialStore(core=core, namespace="sus-workloads")


def _index(core):
    return json.loads(core.configmaps[INDEX_CONFIGMAP]["data"]["index.json"])


def test_create_stores_a_secret_and_an_index_entry(store, core):
    name = store.create("Sales Database", "prod", {"DATABASE_URL": "postgres://u:p@h/db"},
                        ["sales/dashboard"])
    assert name == "sales-database"
    assert core.value(name, "DATABASE_URL") == "postgres://u:p@h/db"
    assert core.secrets[name]["labels"] == {"sus.dev/credential": "true"}
    entry = _index(core)[name]
    assert len(entry.pop("id")) == 16
    assert entry.pop("secret_uid") == core.secrets[name]["uid"]
    assert entry == {
        "display_name": "Sales Database", "description": "prod", "apps": ["sales/dashboard"]}


def test_nothing_the_store_returns_contains_a_value(store, core):
    store.create("Sales Database", "", {"DATABASE_URL": "s3cr3t-value"}, ["sales/dashboard"])
    everything = json.dumps([store.list(), store.get("sales-database"),
                             store.for_app("sales", "dashboard")])
    assert "s3cr3t-value" not in everything
    assert base64.b64encode(b"s3cr3t-value").decode() not in everything
    assert "s3cr3t-value" not in json.dumps(core.configmaps)


def test_list_never_lists_secrets(store, core):
    store.create("One", "", {"A_KEY": "1"}, [])
    assert [c["name"] for c in store.list()] == ["one"]  # FakeCore fails on a list call


@pytest.mark.parametrize("display_name", ["", "   ", "!!!", "sus-git-token", "cred-mgr-index"])
def test_create_rejects_unusable_or_reserved_names(store, core, display_name):
    with pytest.raises(CredentialError):
        store.create(display_name, "", {"A_KEY": "1"}, [])
    assert core.secrets == {}


@pytest.mark.parametrize("key", [
    "1ABC", "has-dash", "has space", "", "PATH", "path", "SUS_API_URL", "GIT_TOKEN",
    "ANTHROPIC_API_KEY", "APP_TEAM", "_dn_abc", "_ds_abc", "LD_PRELOAD",
])
def test_key_names_must_be_safe_environment_variables(store, key):
    assert key_problem(key)
    with pytest.raises(CredentialError):
        store.create("Thing", "", {key: "v"}, [])


def test_create_refuses_a_duplicate_and_an_existing_secret(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, [])
    with pytest.raises(CredentialError) as exc:
        store.create("thing", "", {"A_KEY": "2"}, [])
    assert exc.value.status == 409
    core.add_secret("someone-elses", X="1")
    with pytest.raises(CredentialError):
        store.create("Someone Elses", "", {"A_KEY": "2"}, [])
    assert core.value("someone-elses", "X") == "1"
    assert core.value("thing", "A_KEY") == "1"


def test_create_needs_a_key(store):
    with pytest.raises(CredentialError):
        store.create("Thing", "", {}, [])


@pytest.mark.parametrize("apps", [["nope"], ["a/b/c"], ["../x/y"], ["team/.git"], ["a b/c"]])
def test_bad_app_names_are_rejected(apps):
    with pytest.raises(CredentialError):
        normalise_apps(apps)


def test_apps_are_normalised():
    assert normalise_apps([" b/app ", "a/app", "b/app", "", "/a/app/"]) == ["a/app", "b/app"]


def test_update_keeps_untouched_values_and_applies_changes(store, core):
    store.create("Thing", "", {"KEEP": "old", "CHANGE": "old", "DROP": "old"}, ["a/one"])
    affected = store.update("thing", "Thing 2", "desc", {"CHANGE": "new", "ADDED": "x"},
                            ["DROP"], ["a/one", "b/two"])
    assert core.value("thing", "KEEP") == "old"
    assert core.value("thing", "CHANGE") == "new"
    assert core.value("thing", "ADDED") == "x"
    assert "DROP" not in core.secrets["thing"]["data"]
    entry = _index(core)["thing"]
    entry.pop("id"); entry.pop("secret_uid")
    assert entry == {"display_name": "Thing 2", "description": "desc", "apps": ["a/one", "b/two"]}
    assert affected == ["a/one", "b/two"]


def test_update_of_bindings_only_restarts_just_the_apps_that_changed(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, ["a/one", "a/two"])
    affected = store.update("thing", "Thing", "", {}, [], ["a/two", "a/three"])
    assert affected == ["a/one", "a/three"]
    assert ("replace_secret", "thing") not in core.calls


def test_update_cannot_remove_the_last_key(store, core):
    store.create("Thing", "", {"ONLY": "1"}, [])
    with pytest.raises(CredentialError):
        store.update("thing", "Thing", "", {}, ["ONLY"], [])
    assert core.value("thing", "ONLY") == "1"


def test_update_of_unknown_or_unindexed_name_is_refused(store, core):
    core.add_secret("sus-git-token", GIT_TOKEN="platform")
    core.add_secret("not-ours", X="1")
    for name in ("sus-git-token", "not-ours", "missing"):
        with pytest.raises(CredentialError) as exc:
            store.update(name, "x", "", {"A_KEY": "pwned"}, [], [])
        assert exc.value.status == 404
    assert core.value("sus-git-token", "GIT_TOKEN") == "platform"
    assert core.value("not-ours", "X") == "1"


def test_delete_removes_secret_and_index_entry(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, ["a/one"])
    assert store.delete("thing") == ["a/one"]
    assert "thing" not in core.secrets and "thing" not in _index(core)
    with pytest.raises(CredentialError):
        store.delete("thing")


def test_delete_only_touches_indexed_credentials(store, core):
    core.add_secret("sus-git-token", GIT_TOKEN="platform")
    core.add_secret("not-ours", X="1")
    for name in ("sus-git-token", "not-ours"):
        with pytest.raises(CredentialError):
            store.delete(name)
    assert set(core.secrets) == {"sus-git-token", "not-ours"}


def test_index_save_retries_on_conflict(store, core):
    store.create("One", "", {"A_KEY": "1"}, [])
    core.conflicts = 2
    store.create("Two", "", {"A_KEY": "1"}, [])
    assert set(_index(core)) == {"one", "two"}


def test_index_save_gives_up_after_repeated_conflicts(store, core):
    store.create("One", "", {"A_KEY": "1"}, [])
    core.conflicts = 99
    with pytest.raises(CredentialError) as exc:
        store.update("one", "One", "", {}, [], ["a/b"])
    assert exc.value.status == 503


def test_for_app_returns_only_bound_credentials_and_usable_keys(store, core):
    store.create("Bound", "", {"DATABASE_URL": "x", "API_KEY": "y"}, ["sales/dashboard"])
    store.create("Other", "", {"OTHER_KEY": "z"}, ["sales/other"])
    core.secrets["bound"]["data"]["_dn_Qm91bmQ"] = "MQ=="      # old marker key
    core.secrets["bound"]["data"]["bad-name"] = "MQ=="          # added by hand
    core.secrets["bound"]["data"]["GIT_TOKEN"] = "MQ=="         # would shadow the platform's
    assert store.for_app("sales", "dashboard") == [("bound", ["API_KEY", "DATABASE_URL"])]
    assert store.for_app("sales", "nothing") == []


def test_injectable_keys_reports_what_it_skipped():
    assert injectable_keys(["OK", "_dn_x", "bad-name", "PATH"]) == (["OK"], ["bad-name", "PATH"])


def test_env_for_app_uses_secret_refs_and_lists_names(store, core):
    store.create("Bound", "", {"DATABASE_URL": "postgres://secret", "API_KEY": "y"}, ["sales/dashboard"])
    store.create("Second", "", {"API_KEY": "other", "EXTRA": "e"}, ["sales/dashboard"])
    env = env_for_app("sales", "dashboard", core=core, namespace="sus-workloads")
    by_name = {e.name: e for e in env}
    assert set(by_name) == {"API_KEY", "DATABASE_URL", "EXTRA", "SUS_CREDENTIAL_KEYS"}
    ref = by_name["DATABASE_URL"].value_from.secret_key_ref
    assert (ref.name, ref.key, ref.optional) == ("bound", "DATABASE_URL", True)
    assert by_name["DATABASE_URL"].value is None           # never an inline value
    assert by_name["API_KEY"].value_from.secret_key_ref.name == "bound"  # first one wins
    assert by_name["SUS_CREDENTIAL_KEYS"].value == "API_KEY,DATABASE_URL,EXTRA"
    assert "postgres://secret" not in repr(env)


def test_env_for_app_is_empty_and_quiet_when_nothing_is_bound_or_lookup_fails(core):
    assert env_for_app("sales", "dashboard", core=core, namespace="ns") == []

    class Broken(FakeCore):
        def read_namespaced_config_map(self, *_a):
            raise ApiException(status=500)

    assert env_for_app("sales", "dashboard", core=Broken(), namespace="ns") == []


def test_missing_secret_is_shown_as_missing_and_not_injected(store, core):
    store.create("Gone", "", {"A_KEY": "1"}, ["a/b"])
    del core.secrets["gone"]
    assert store.get("gone")["missing"] is True
    assert store.for_app("a", "b") == []
    with pytest.raises(CredentialError):
        store.update("gone", "Gone", "", {"A_KEY": "2"}, [], ["a/b"])


def test_credentials_from_the_old_app_are_imported_unbound(store, core):
    dn = base64.urlsafe_b64encode(b"New Home Listings").decode().rstrip("=")
    core.add_secret("new-home-listings", DB_CONN="x", **{f"_dn_{dn}": "1"})
    core.add_secret("cred-mgr-index", **{"__v1__": "1", "new-home-listings": "1",
                                         "gone": "1", "sus-git-token": "1"})
    core.add_secret("sus-git-token", GIT_TOKEN="platform")
    listed = store.list()
    assert [(c["name"], c["display_name"], c["keys"], c["apps"]) for c in listed] == [
        ("new-home-listings", "New Home Listings", ["DB_CONN"], [])]
    # Importing again changes nothing, and a later edit is not overwritten.
    store.update("new-home-listings", "Renamed", "", {}, [], ["example/new-home-listings"])
    assert store.list()[0]["display_name"] == "Renamed"
    assert store.for_app("example", "new-home-listings") == [("new-home-listings", ["DB_CONN"])]


def test_slugify():
    assert slugify("  Sales  Database! ") == "sales-database"
    assert len(slugify("x" * 100)) == 63


def test_create_takes_the_secret_back_out_if_it_cannot_be_indexed(store, core):
    store.create("One", "", {"A_KEY": "1"}, [])
    core.conflicts = 99          # every index save now fails
    with pytest.raises(CredentialError):
        store.create("Two", "", {"A_KEY": "1"}, [])
    assert "two" not in core.secrets
    core.conflicts = 0
    assert store.create("Two", "", {"A_KEY": "1"}, []) == "two"   # the name is usable again


def test_index_entry_for_a_platform_secret_is_never_injected(store, core):
    core.add_secret("sus-git-token", GIT_TOKEN="platform", OTHER="x")
    core.configmaps[INDEX_CONFIGMAP] = {"version": 1, "data": {"index.json": json.dumps(
        {"sus-git-token": {"display_name": "x", "description": "", "apps": ["a/b"]}})}}
    assert store.for_app("a", "b") == []
    assert env_for_app("a", "b", core=core, namespace="sus-workloads") == []


def test_restart_set_comes_from_the_bindings_the_save_replaced(store, core):
    # This save was prepared when nothing was bound; meanwhile someone bound an app.
    store.create("Thing", "", {"A_KEY": "1"}, [])
    real_read = store._read_index
    calls = {"n": 0}

    def read_then_someone_else_binds():
        calls["n"] += 1
        result = real_read()
        if calls["n"] == 1:      # after this save's first look, another save lands
            CredentialStore(core=core, namespace="sus-workloads")._update(
                "thing", "Thing", "", {}, [], ["a/started"])
        return result

    store._read_index = read_then_someone_else_binds
    affected = store.update("thing", "Thing", "", {}, [], [])
    assert affected == ["a/started"]          # it loses the credential, so it restarts
    assert store.get("thing")["apps"] == []


def test_edit_does_not_bring_back_a_credential_deleted_meanwhile(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, ["a/one"])
    real_read = store._read_index
    calls = {"n": 0}

    def read_then_someone_else_deletes():
        calls["n"] += 1
        result = real_read()
        if calls["n"] == 1:
            CredentialStore(core=core, namespace="sus-workloads")._delete("thing")
        return result

    store._read_index = read_then_someone_else_deletes
    with pytest.raises(CredentialError) as exc:
        store.update("thing", "Thing", "", {}, [], ["a/two"])
    assert exc.value.status == 409
    assert "thing" not in _index(core)


def test_values_saved_but_index_not_still_names_the_apps_to_restart(store, core):
    store.create("Thing", "", {"A_KEY": "old"}, ["a/one"])
    core.conflicts = 99
    with pytest.raises(CredentialError) as exc:
        store.update("thing", "Renamed", "", {"A_KEY": "new"}, [], ["a/one"])
    assert core.value("thing", "A_KEY") == "new"
    assert exc.value.affected == ["a/one"] and "values were saved" in str(exc.value)
    assert "new" not in str(exc.value).replace("new values", "")


def test_delete_that_cannot_update_the_index_still_names_the_apps(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, ["a/one"])
    core.conflicts = 99
    with pytest.raises(CredentialError) as exc:
        store.delete("thing")
    assert "thing" not in core.secrets and exc.value.affected == ["a/one"]
    core.conflicts = 0
    assert store.delete("thing") == ["a/one"]      # a second delete finishes the job
    assert "thing" not in _index(core)


def test_is_managed(store, core):
    store.create("Thing", "", {"A_KEY": "1"}, [])
    core.add_secret("other", X="1")
    assert store.is_managed("thing") and not store.is_managed("other")


@pytest.mark.parametrize("body", ["[]", '"x"', '{"a": []}', "not json"])
def test_damaged_index_is_reported_and_never_overwritten(store, core, body):
    core.add_secret("existing", A_KEY="1")
    core.configmaps[INDEX_CONFIGMAP] = {"version": 1, "data": {"index.json": body}}
    with pytest.raises(CredentialError) as exc:
        store.create("New", "", {"A_KEY": "1"}, [])
    assert exc.value.status == 500
    assert core.configmaps[INDEX_CONFIGMAP]["data"]["index.json"] == body
    assert "new" not in core.secrets


def test_total_size_is_checked_with_a_plain_message(store, core):
    big = "x" * (60 * 1024)
    values = {f"KEY_{i}": big for i in range(14)}     # each fine, together too much
    with pytest.raises(CredentialError) as exc:
        store.create("Big", "", values, [])
    assert "too large" in str(exc.value) and core.secrets == {}
    store.create("Fits", "", {f"KEY_{i}": big for i in range(12)}, [])
    with pytest.raises(CredentialError):
        store.update("fits", "Fits", "", {"MORE": big, "MORE2": big}, [], [])


def test_marker_keys_do_not_count_towards_the_key_limit(store, core):
    from app.credentials import MAX_KEYS

    store.create("Full", "", {f"KEY_{i}": "v" for i in range(MAX_KEYS)}, [])
    core.secrets["full"]["data"]["_dn_RnVsbA"] = "MQ=="      # imported marker
    store.update("full", "Full", "", {"KEY_0": "changed"}, [], [])
    assert core.value("full", "KEY_0") == "changed"
    assert "_dn_RnVsbA" in core.secrets["full"]["data"]      # left in place


def test_edit_is_refused_once_the_name_becomes_protected(store, core, monkeypatch):
    store.create("Thing", "", {"A_KEY": "1"}, [])
    monkeypatch.setenv("SUS_PROTECTED_SECRETS", "thing")
    with pytest.raises(CredentialError):
        store.update("thing", "Thing", "", {"A_KEY": "2"}, [], [])
    assert core.value("thing", "A_KEY") == "1"


def test_partial_failure_restarts_apps_bound_since_the_form_was_opened(store, core):
    store.create("Thing", "", {"A_KEY": "old"}, [])
    real_read = store._read_index
    calls = {"n": 0}

    def read(*a):
        calls["n"] += 1
        result = real_read()
        if calls["n"] == 1:      # another operator binds an app, which starts
            CredentialStore(core=core, namespace="sus-workloads")._update(
                "thing", "Thing", "", {}, [], ["a/late"])
            core.conflicts = 99  # ... and then this save's index write fails
        return result

    store._read_index = read
    with pytest.raises(CredentialError) as exc:
        store.update("thing", "Thing", "", {"A_KEY": "new"}, [], [])
    assert core.value("thing", "A_KEY") == "new"
    assert exc.value.affected == ["a/late"]


def test_stale_form_cannot_change_a_credential_recreated_under_the_same_name(store, core):
    store.create("Thing", "", {"A_KEY": "first"}, ["a/one"])
    opened_with = store.get("thing")["id"]
    store.delete("thing")
    store.create("Thing", "", {"A_KEY": "second"}, [])
    with pytest.raises(CredentialError) as exc:
        store.update("thing", "Thing", "", {"A_KEY": "from-old-form"}, [], ["a/one"],
                     expected_id=opened_with)
    assert exc.value.status == 409
    assert core.value("thing", "A_KEY") == "second" and store.get("thing")["apps"] == []
    # The current form still works.
    store.update("thing", "Thing", "", {}, [], ["a/two"], expected_id=store.get("thing")["id"])
    assert store.get("thing")["apps"] == ["a/two"]


def test_delayed_delete_does_not_remove_a_replacement(store, core):
    store.create("Thing", "", {"A_KEY": "first"}, [])
    opened_with = store.get("thing")["id"]
    store.delete("thing", expected_id=opened_with)
    store.create("Thing", "", {"A_KEY": "second"}, [])
    with pytest.raises(CredentialError):
        store.delete("thing", expected_id=opened_with)      # the second click arrives late
    assert core.value("thing", "A_KEY") == "second" and "thing" in _index(core)


def test_key_names_have_a_length_limit_and_entrypoint_names_are_reserved():
    assert "too long" in key_problem("K" * 254)
    assert key_problem("K" * 253) is None
    assert key_problem("DISABLE_AUTOUPDATER")
    assert injectable_keys(["DISABLE_AUTOUPDATER", "OK"]) == (["OK"], ["DISABLE_AUTOUPDATER"])


def test_values_are_not_written_into_a_different_secret_with_the_same_name(store, core):
    store.create("Thing", "", {"A_KEY": "first"}, [])
    # The Secret is deleted and another made under the same name behind the page's back.
    del core.secrets["thing"]
    core.add_secret("thing", A_KEY="someone-elses")
    with pytest.raises(CredentialError) as exc:
        store.update("thing", "Thing", "", {"A_KEY": "mine"}, [], [])
    assert exc.value.status == 409 and core.value("thing", "A_KEY") == "someone-elses"


def test_delete_refuses_to_remove_a_different_secret_with_the_same_name(store, core):
    store.create("Thing", "", {"A_KEY": "first"}, [])
    del core.secrets["thing"]
    core.add_secret("thing", A_KEY="someone-elses")
    with pytest.raises(CredentialError) as exc:
        store.delete("thing")
    assert exc.value.status == 409 and core.value("thing", "A_KEY") == "someone-elses"


def test_damaged_index_message_does_not_suggest_deleting_it(store, core):
    core.configmaps[INDEX_CONFIGMAP] = {"version": 1, "data": {"index.json": "[]"}}
    with pytest.raises(CredentialError) as exc:
        store.list()
    assert "Do not delete it" in str(exc.value) and "restore" in str(exc.value)


def test_strict_lookup_raises_instead_of_starting_without_credentials(core):
    class Broken(FakeCore):
        def read_namespaced_config_map(self, *_a):
            raise ApiException(status=500)

    with pytest.raises(ApiException):
        env_for_app("a", "b", core=Broken(), namespace="ns", strict=True)


def test_size_check_counts_real_bytes_not_base64_padding(store, core):
    from app.credentials import MAX_TOTAL_BYTES, _decoded_len
    import base64 as b64

    for n in (0, 1, 2, 3, 4, 5, 100):
        assert _decoded_len(b64.b64encode(b"x" * n).decode()) == n
    size = MAX_TOTAL_BYTES // 12 - 2
    values = {f"K{i}": "x" * size for i in range(10)} | {"KA": "x" * size, "KB": "x" * size}
    store.create("Full", "", values, [])                      # exactly at the limit
    store.update("full", "Full", "", {"K0": "y" * size}, [], [])   # same size: still fits
    assert core.value("full", "K0") == "y" * size


def test_failed_create_does_not_delete_a_different_secret_that_took_the_name(store, core):
    store.create("One", "", {"A_KEY": "1"}, [])
    real_create = core.create_namespaced_secret

    def create_then_swapped(namespace, body):
        created = real_create(namespace, body)
        del core.secrets["two"]
        core.add_secret("two", A_KEY="someone-elses")       # a different Secret, same name
        core.conflicts = 99                                  # and the index write fails
        return created

    core.create_namespaced_secret = create_then_swapped
    with pytest.raises(CredentialError):
        store.create("Two", "", {"A_KEY": "1"}, [])
    assert core.value("two", "A_KEY") == "someone-elses"


def test_delete_without_a_form_id_still_leaves_a_newer_credential_alone(store, core):
    store.create("Thing", "", {"A_KEY": "first"}, [])
    real_delete = core.delete_namespaced_secret

    def delete_then_recreated(name, namespace, body=None):
        real_delete(name, namespace, body)
        # Before this delete reaches the index, another request removes the
        # entry and the operator makes a new credential with the same name.
        other = CredentialStore(core=core, namespace="sus-workloads")
        other._change_index(lambda idx: idx.pop("thing", None))
        core.delete_namespaced_secret = real_delete
        other.create("Thing", "", {"A_KEY": "second"}, ["a/new"])

    core.delete_namespaced_secret = delete_then_recreated
    store._delete("thing")                 # no expected_id, as from an old page
    assert core.value("thing", "A_KEY") == "second"
    assert store.get("thing")["apps"] == ["a/new"]


def test_two_saves_of_one_credential_do_not_interleave(store, core):
    import threading
    import time

    store.create("Thing", "", {"A_KEY": "1"}, [])
    inside = {"now": 0, "max": 0}
    real_read = core.read_namespaced_secret

    def slow_read(name, namespace):
        inside["now"] += 1
        inside["max"] = max(inside["max"], inside["now"])
        time.sleep(0.05)
        inside["now"] -= 1
        return real_read(name, namespace)

    core.read_namespaced_secret = slow_read
    threads = [
        threading.Thread(target=store.update, args=("thing", "Thing", "", {"A_KEY": str(i)}, [], [f"a/app{i}"]))
        for i in range(4)
    ]
    [t.start() for t in threads]; [t.join(10) for t in threads]
    assert inside["max"] == 1
    # Whichever save was last, its values and its app list ended up together.
    winner = core.value("thing", "A_KEY")
    assert store.get("thing")["apps"] == [f"a/app{winner}"]


def test_a_name_always_maps_to_the_same_lock():
    from app.credentials import _name_lock

    assert _name_lock("thing") is _name_lock("thing")
    for i in range(10000):          # many other names never change that
        _name_lock(f"other-{i}")
    assert _name_lock("thing") is _name_lock("thing")
