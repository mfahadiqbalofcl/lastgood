from __future__ import annotations

from pathlib import Path

import pytest

from lastgood import declared
from lastgood.declared import declared_packages


def read(tmp_path: Path, name: str, text: str) -> dict[str, str]:
    (tmp_path / name).write_text(text)
    return {k: str(v) for k, v in declared_packages([tmp_path / name]).items()}


def test_pyproject(tmp_path: Path) -> None:
    text = """
[project]
dependencies = ["Light_RAG-hku<1.5", "not valid !!", 3]
optional-dependencies = { x = ["b[y]>=2; python_version > '3.9'"] }
[dependency-groups]
dev = ["c", { include-group = "x" }]
[tool.poetry.dependencies]
d = "^1"
[tool.poetry.group.dev.dependencies]
e = { version = "*" }
"""
    found = read(tmp_path, "pyproject.toml", text)
    assert found == {"light-rag-hku": "<1.5", "b": ">=2", "c": "", "d": "", "e": ""}


def test_requirements(tmp_path: Path) -> None:
    text = "# list\n-r other.txt\n./local\na==1  # why\nb==2 --hash=sha256:00 \\\na==2\n\n"
    assert read(tmp_path, "requirements.txt", text) == {"a": "", "b": "==2"}


@pytest.mark.parametrize(
    "text", ["[", "project = 1", "[project]\ndependencies = 'x'", "a = " + "[" * 100_000]
)
def test_damaged_files_are_ignored(tmp_path: Path, text: str) -> None:
    assert read(tmp_path, "pyproject.toml", text) == {}


def test_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(declared, "MAX_DECLARED", 3)
    assert len(read(tmp_path, "requirements.txt", "\n".join(f"p{n}" for n in range(9)))) == 3
    monkeypatch.setattr(declared, "SIZE_LIMIT", 3)
    assert read(tmp_path, "requirements.txt", "long-name") == {}
