"""Skills manager for reading, writing, and validating guidance skill files."""

from __future__ import annotations

import os
import re
from pathlib import Path


# Skill names come from a form field or URL segment and become file names, so
# they must be plain: no path separators, no "..", no leading dot.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class SkillsManager:
    """Manage guidance skill Markdown files in a directory."""

    def __init__(self, skills_dir: str) -> None:
        self.skills_dir = Path(skills_dir)

    def _path_for(self, name: str) -> Path | None:
        """The file for skill *name*, or None if the name could reach
        outside the skills directory.

        *name* is the file's stem, exactly as ``list_skills`` reports it. It
        is never trimmed: reading "x.md" as "x" would make the listed entry
        for a file called ``x.md.md`` act on ``x.md`` instead.
        """
        if not _NAME_RE.fullmatch(name):
            return None
        return self.skills_dir / f"{name}.md"

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list_skills(self) -> list[dict]:
        """List all skill files with name, description, and path."""
        skills: list[dict] = []
        if not self.skills_dir.is_dir():
            return skills

        for path in sorted(self.skills_dir.glob("*.md")):
            name = path.stem
            description = ""
            try:
                text = path.read_text(encoding="utf-8")
                # Description is the first non-empty line after the title line.
                lines = text.splitlines()
                past_title = False
                for line in lines:
                    stripped = line.strip()
                    if not past_title:
                        if stripped.startswith("# "):
                            past_title = True
                        continue
                    if stripped and not stripped.startswith("---"):
                        # Strip leading blockquote marker if present.
                        description = stripped.lstrip("> ").rstrip()
                        break
            except OSError:
                pass

            skills.append({
                "name": name,
                "description": description,
                "path": str(path),
            })
        return skills

    def get_skill(self, name: str) -> dict | None:
        """Read a single skill file. Returns name, content, path or None."""
        path = self._path_for(name)
        if path is None or not path.is_file():
            return None
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            return None
        return {
            "name": name,
            "content": content,
            "path": str(path),
        }

    # ------------------------------------------------------------------
    # Mutations
    # ------------------------------------------------------------------

    def save_skill(self, name: str, content: str) -> None:
        """Write or overwrite a skill file.

        Raises ``ValueError`` for a name that isn't a plain skill name.
        """
        path = self._path_for(name)
        if path is None:
            raise ValueError(
                "Skill names may only contain letters, numbers, hyphens and underscores."
            )
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def delete_skill(self, name: str) -> bool:
        """Delete a skill file. Returns False if file missing or protected."""
        path = self._path_for(name)
        if path is None or not path.is_file():
            return False
        if path.stem.upper() == "AUTHORING":
            return False
        path.unlink()
        return True

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_skill(self, content: str) -> dict:
        """Basic validation of skill Markdown content."""
        errors: list[str] = []

        if not content or not content.strip():
            errors.append("Skill content must not be empty.")
            return {"valid": False, "errors": errors}

        if not re.search(r"^#\s+\S", content, re.MULTILINE):
            errors.append("Skill must contain a level-1 heading (# Title).")

        if errors:
            return {"valid": False, "errors": errors}
        return {"valid": True}
