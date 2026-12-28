"""Python's own history, read from the copy of typeshed inside mypy."""

from __future__ import annotations

import pytest
from conftest import FakeIndex

from lastgood.index import Client
from lastgood.pyhistory import Change, PythonHistory

ROOT = "mypy/typeshed/stdlib/"
STUBS = {
    "VERSIONS": "# comment\nglob: 3.0-\nold: 3.0-3.14\nnew: 3.15-  # added late\n"
    "pkg: 3.0-\npkg.sub: 3.16-\nplat: 3.0-\nstar: 3.0-\n",
    "glob.pyi": "import sys\ndef glob(): ...\n"
    "if sys.version_info < (3, 15):\n    def glob0(): ...\n"
    "if sys.version_info >= (3, 13):\n    def translate(): ...\n"
    "if sys.version_info >= (3, 11) and sys.version_info < (3, 14):\n    brief: int\n",
    "old.pyi": "def f(): ...\n",
    "new.pyi": "def f(): ...\n",
    "pkg/__init__.pyi": "",
    "pkg/sub.pyi": "",
    "plat.pyi": "import sys\nif sys.platform == 'win32':\n    def winonly(): ...\n"
    "elif sys.version_info >= (3, 12):\n    def posixonly(): ...\n",
    "star.pyi": "from glob import *\n",
}


@pytest.fixture
def history(index: FakeIndex, client: Client) -> PythonHistory:
    index.add("mypy", "9.0", {ROOT + name: text for name, text in STUBS.items()})
    return PythonHistory(client)


@pytest.mark.parametrize(
    ("module", "name", "expected"),
    [
        ("glob", "glob", None),
        ("glob", "glob0", Change(removed="3.15")),
        ("glob", "translate", Change(added="3.13")),
        ("glob", "brief", Change(added="3.11", removed="3.14")),
        ("glob", "invented", Change()),
        ("glob", "magic_check", None),  # in Python, but not in the record
        ("old", None, Change(removed="3.15")),
        ("old", "f", Change(removed="3.15")),
        ("new", None, Change(added="3.15")),
        ("new", "f", Change(added="3.15")),
        ("pkg", "sub", Change(added="3.16")),
        ("pkg.nothing", None, Change()),
        ("plat", "winonly", None),
        ("plat", "posixonly", Change(added="3.12")),
        ("star", "glob0", Change(removed="3.15")),
        ("requests", "get", None),
    ],
)
def test_changes(
    history: PythonHistory, module: str, name: str | None, expected: Change | None
) -> None:
    assert history.find(module, name) == expected


def test_answers_are_remembered(history: PythonHistory, index: FakeIndex, client: Client) -> None:
    assert history.find("glob", "glob0") == Change(removed="3.15")
    index.requests.clear()
    assert PythonHistory(client).find("glob", "glob0") == Change(removed="3.15")
    assert PythonHistory(client).find("glob", "glob0") == Change(removed="3.15")
    assert not index.requests


def test_index_without_the_record(client: Client) -> None:
    history = PythonHistory(client)
    assert history.find("glob", "glob0") is None
    assert not history.has_module("glob")
