"""Skill names become file names, so they must not be able to leave the skills directory."""

import app.routes.skills as skills_routes
import pytest
from app.main import app
from app.skills import SkillsManager
from fastapi.testclient import TestClient

_BODY = "# Title\n\nDescription line.\n\n## Section\n\nSome guidance content for the skill.\n"


@pytest.fixture
def manager(tmp_path, monkeypatch):
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "example.md").write_text(_BODY)
    (tmp_path / "outside.md").write_text("OUTSIDE")
    mgr = SkillsManager(str(skills))
    monkeypatch.setattr(skills_routes, "_manager", mgr)
    return mgr


@pytest.mark.parametrize("name", [
    "../outside", "../outside.md", "..", "a/b", "/etc/passwd", ".hidden", "", "a b", "x\x00y",
    "trailing-newline\n",
])
def test_manager_rejects_unsafe_names(manager, tmp_path, name):
    assert manager.get_skill(name) is None
    assert manager.delete_skill(name) is False
    with pytest.raises(ValueError):
        manager.save_skill(name, "PWNED")
    assert (tmp_path / "outside.md").read_text() == "OUTSIDE"


def test_manager_accepts_plain_names(manager):
    manager.save_skill("my-skill_2.md", _BODY)
    manager.save_skill("AUTHORING", _BODY)
    assert manager.get_skill("my-skill_2")["content"] == _BODY
    assert manager.get_skill("example") is not None
    assert manager.delete_skill("my-skill_2") is True


def test_create_route_rejects_traversal(manager, tmp_path):
    r = TestClient(app).post("/skills", data={"name": "../../pwned", "content": _BODY},
                             follow_redirects=False)
    assert r.status_code == 400
    assert not (tmp_path.parent / "pwned.md").exists()
    assert not (tmp_path / "pwned.md").exists()
    assert sorted(p.name for p in (tmp_path / "skills").iterdir()) == ["example.md"]


def test_create_route_still_creates_a_skill(manager, tmp_path):
    r = TestClient(app).post("/skills", data={"name": "New Skill", "content": _BODY},
                             follow_redirects=False)
    assert r.status_code == 303
    assert (tmp_path / "skills" / "new-skill.md").read_text() == _BODY


@pytest.mark.parametrize("name", ["AUTHORING", "AUTHORING.md", "authoring", "Authoring.md"])
def test_authoring_guide_cannot_be_deleted(manager, tmp_path, name):
    guide = tmp_path / "skills" / "AUTHORING.md"
    guide.write_text(_BODY)
    # Case-insensitive filesystems resolve "authoring.md" to the same file.
    assert manager.delete_skill(name) is False
    assert guide.exists()
