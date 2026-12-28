from __future__ import annotations

import re
from pathlib import Path

from lastgood import skill


def outcomes(results: list[tuple[Path, str]]) -> list[str]:
    return [outcome for _, outcome in results]


def test_install_and_remove(tmp_path: Path) -> None:
    assert outcomes(skill.install(tmp_path)) == ["written", "written"]
    assert outcomes(skill.install(tmp_path)) == ["written", "written"]  # an upgrade
    assert all(path.read_text("utf-8") == skill.text() for path in skill.targets(tmp_path))
    assert outcomes(skill.remove(tmp_path)) == ["removed", "removed"]
    assert outcomes(skill.remove(tmp_path)) == ["not there", "not there"]
    assert not any(path.parent.exists() for path in skill.targets(tmp_path))


def test_files_of_the_user_are_kept(tmp_path: Path) -> None:
    mine = skill.targets(tmp_path)[0]
    mine.parent.mkdir(parents=True)
    mine.write_text("my own notes")
    assert outcomes(skill.install(tmp_path))[0].startswith("left alone")
    assert outcomes(skill.remove(tmp_path))[0].startswith("left alone")
    assert mine.read_text() == "my own notes"


def test_links_in_a_project_are_not_followed(tmp_path: Path) -> None:
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    project.mkdir()
    elsewhere.mkdir()
    (project / ".claude").symlink_to(elsewhere)
    assert outcomes(skill.install(project))[0].startswith("left alone")
    assert not list(elsewhere.iterdir())


def test_a_link_to_another_file_of_the_project_is_kept(tmp_path: Path) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("source: lastgood is a nice tool")
    path = skill.targets(tmp_path)[1]
    path.parent.mkdir(parents=True)
    path.symlink_to(notes)
    assert outcomes(skill.install(tmp_path))[1].startswith("left alone")
    assert outcomes(skill.remove(tmp_path))[1].startswith("left alone")
    assert notes.read_text() == "source: lastgood is a nice tool"


def test_skill_follows_the_standard() -> None:
    head = skill.text().split("---")[1]
    name = re.search(r"^name: (.+)$", head, re.M)
    description = re.search(r"^description: (.+)$", head, re.M)
    assert name
    assert name[1] == skill.NAME
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name[1])
    assert description
    assert len(description[1]) <= 1024
    assert len(skill.text().splitlines()) < 500
