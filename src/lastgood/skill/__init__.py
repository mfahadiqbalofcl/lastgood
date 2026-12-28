"""Install the instructions that let AI coding agents use lastgood on their own.

Most agents read .agents/skills. The rest read .claude/skills.
"""

from __future__ import annotations

from pathlib import Path

NAME = "fix-python-import-error"
FOLDERS = (".claude", ".agents")
_MARK = "source: lastgood"  # only files with this line are ever replaced or removed


def text() -> str:
    return Path(__file__).with_name("SKILL.md").read_text("utf-8")


def targets(root: Path) -> list[Path]:
    return [root / folder / "skills" / NAME / "SKILL.md" for folder in FOLDERS]


def install(root: Path) -> list[tuple[Path, str]]:
    """Write the skill below *root*. Returns what happened to each file."""
    results = []
    for path in targets(root):
        if problem := _problem(path, root):
            results.append((path, problem))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text(), "utf-8")
        results.append((path, "written"))
    return results


def remove(root: Path) -> list[tuple[Path, str]]:
    results = []
    for path in targets(root):
        if not path.exists():
            results.append((path, "not there"))
        elif problem := _problem(path, root):
            results.append((path, problem))
        else:
            path.unlink()
            if not any(path.parent.iterdir()):
                path.parent.rmdir()
            results.append((path, "removed"))
    return results


def _problem(path: Path, root: Path) -> str | None:
    # A cloned repository can contain a link to another file, here or somewhere else.
    below = [p for p in (path, *path.parents) if p != root and p.is_relative_to(root)]
    if any(p.is_symlink() for p in below):
        return "left alone: it is a link, or inside a linked folder"
    if path.exists() and _MARK not in path.read_text("utf-8", "replace"):
        return "left alone: lastgood did not write this file"
    return None
