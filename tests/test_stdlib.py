"""Check the standard library tables against the real interpreters on this machine."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from lastgood import stdlib

WINDOWS_OR_LINUX_ONLY = {"msilib", "ossaudiodev", "nis", "spwd", "crypt"}
PROBE = """
import importlib, json, sys, warnings
warnings.simplefilter("ignore")
out = []
for module, name in json.load(sys.stdin):
    try:
        found = importlib.import_module(module)
        out.append(name is None or hasattr(found, name))
    except ImportError:
        out.append(False)
print(json.dumps(out))
"""


def _python(version: str) -> str | None:
    if version == f"{sys.version_info[0]}.{sys.version_info[1]}":
        return sys.executable
    return shutil.which(f"python{version}")


def _rows() -> list[tuple[str, str | None, str, bool]]:
    names = [
        (module, name, version, added)
        for table, added in ((stdlib.REMOVED_NAMES, False), (stdlib.ADDED_NAMES, True))
        for (module, name), (version, _) in table.items()
    ]
    modules = [
        (module, None, version, added)
        for table, added in ((stdlib.REMOVED_MODULES, False), (stdlib.ADDED_MODULES, True))
        for module, (version, _) in table.items()
        if module not in WINDOWS_OR_LINUX_ONLY
    ]
    return names + modules


@pytest.mark.parametrize("version", ["3.10", "3.11", "3.12", "3.13", "3.14", "3.15"])
def test_tables_match_the_interpreter(version: str) -> None:
    python = _python(version)
    if not python:
        pytest.skip(f"Python {version} is not on PATH")
    rows = _rows()
    done = subprocess.run(
        [python, "-I", "-S", "-c", PROBE],
        input=json.dumps([(module, name) for module, name, _, _ in rows]),
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    minor = int(version.split(".")[1])
    wrong = [
        f"{module}.{name} listed as {'added' if added else 'removed'} in {since}, found={found}"
        for (module, name, since, added), found in zip(rows, json.loads(done.stdout), strict=True)
        if found != ((minor >= int(since.split(".")[1])) == added)
    ]
    assert not wrong
