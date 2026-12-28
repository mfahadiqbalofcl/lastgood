"""Read which packages a project says it needs."""

from __future__ import annotations

import itertools
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from lastgood.env import is_plain_file

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

SIZE_LIMIT = 1_000_000
LINE_LIMIT = 2000
MAX_FILES = 200
MAX_DECLARED = 2000


def declared_packages(files: Iterable[Path]) -> dict[str, SpecifierSet]:
    """Package to allowed versions, from pyproject.toml and requirements files.

    A package that is declared twice with different limits is allowed every version, because
    nothing says which limit counts.
    """
    found: dict[str, SpecifierSet] = {}
    for file in itertools.islice((f for f in files if f.is_file()), MAX_FILES):
        try:
            # A link in a stranger's project can point to a private file.
            if file.is_symlink() or not is_plain_file(file) or file.stat().st_size > SIZE_LIMIT:
                continue
            text = file.read_text("utf-8", "replace")
        except OSError:
            continue
        for line in _from_pyproject(text) if file.suffix == ".toml" else text.splitlines():
            if len(line) > LINE_LIMIT:
                continue
            try:
                requirement = Requirement(line.partition(" #")[0].partition(" --")[0].strip(" \\"))
            except InvalidRequirement:
                continue  # an option, a comment or a path
            name = canonicalize_name(requirement.name)
            limits = requirement.specifier
            if name in found and found[name] != limits:
                limits = SpecifierSet()
            found[name] = limits
            if len(found) >= MAX_DECLARED:
                return found
    return found


def _from_pyproject(text: str) -> Iterator[str]:
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError):
        return
    project = _table(data, "project")
    poetry = _table(_table(data, "tool"), "poetry")
    lists = [
        project.get("dependencies"),
        *_table(project, "optional-dependencies").values(),
        *_table(data, "dependency-groups").values(),
    ]
    for entries in lists:
        if isinstance(entries, list):
            yield from (entry for entry in entries if isinstance(entry, str))
    # Poetry has its own way to write versions, so only the names are used.
    groups = [g for g in _table(poetry, "group").values() if isinstance(g, dict)]
    for table in [poetry, *groups]:
        yield from _table(table, "dependencies")


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}
