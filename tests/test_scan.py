from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeIndex, Site

from lastgood import scan as scan_module
from lastgood.env import Environment
from lastgood.index import Client
from lastgood.render import scan_to_text
from lastgood.scan import Result, scan


@pytest.fixture
def project(tmp_path: Path, index: FakeIndex, site: Site) -> Path:
    index.history("lib", "lib.a", {"1.0": "old = 1\nkeep = 1", "2.0": "keep = 1"})
    index.history("fresh", "fresh.m", {"1.0": "real = 1"})
    site.install("lib", "1.0", {"lib/a.py": "old = 1\nkeep = 1"})
    root = tmp_path / "project"
    (root / "pkg").mkdir(parents=True)
    (root / "pyproject.toml").write_text("")
    (root / "pkg" / "helpers.py").write_text("x = 1\n")
    return root


def run(project: Path, site: Site, client: Client, code: str, latest: bool = False) -> Result:
    (project / "app.py").write_text(code)
    env = Environment([site.path], "3.12.4")
    return scan([project], env, client, latest, lambda message: None)


def test_finds_a_name_that_never_existed(project: Path, site: Site, client: Client) -> None:
    result = run(project, site, client, "from lib.a import keep\nfrom lib.a import invented\n")
    assert [p.symbol for p in result.problems] == ["lib.a.invented"]
    assert result.problems[0].places == [f"{project / 'app.py'}:2"]
    assert result.problems[0].report
    assert result.problems[0].report.status == "never-existed"


def test_latest_shows_what_an_upgrade_breaks(project: Path, site: Site, client: Client) -> None:
    code = "from lib.a import old, keep\n"
    assert not run(project, site, client, code).problems
    result = run(project, site, client, code, latest=True)
    assert [p.symbol for p in result.problems] == ["lib.a.old"]
    report = result.problems[0].report
    assert report
    assert (report.status, report.first_bad) == ("removed", "2.0")


def test_package_that_is_not_installed(project: Path, site: Site, client: Client) -> None:
    result = run(project, site, client, "from fresh.m import real, fake\n")
    assert [p.symbol for p in result.problems] == ["fresh.m.fake"]


def test_code_that_copes_is_left_alone(project: Path, site: Site, client: Client) -> None:
    code = (
        "try:\n    from lib.a import gone\nexcept ImportError:\n    gone = None\n"
        "import typing\nif typing.TYPE_CHECKING:\n    from lib.a import gone2\n"
    )
    assert not run(project, site, client, code).problems


def test_own_modules_are_not_looked_up(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.history("pkg", "pkg.other", {"1.0": ""})
    result = run(project, site, client, "from pkg.helpers import nothing\nimport helpers\n")
    assert not result.problems
    assert not [path for path, _ in index.requests if "/pkg/" in path]


def test_unrelated_package_with_the_same_name(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.add("tasks", "1.0", {"something_else.py": ""})
    result = run(project, site, client, "from tasks.common import Task\nimport nowhere_at_all\n")
    assert not result.problems
    assert result.unknown == ["nowhere_at_all", "tasks"]


def test_python_versions(project: Path, site: Site, client: Client) -> None:
    code = "import distutils\nfrom warnings import deprecated\nfrom typing import Self\n"
    assert sorted(p.summary for p in run(project, site, client, code).problems) == [
        "Python 3.12 removed distutils",
        "warnings.deprecated needs Python 3.13 or newer, this is 3.12.4",
    ]


def test_strange_files(project: Path, site: Site, client: Client) -> None:
    (project / "broken.py").write_text("def (:\n")
    (project / "binary.py").write_bytes(b"\x00\xff\xfe")
    (project / "link.py").symlink_to("/dev/zero")
    (project / "venv").mkdir()
    (project / "venv" / "pyvenv.cfg").write_text("")
    (project / "venv" / "x.py").write_text("from lib.a import invented\n")
    result = run(project, site, client, "from lib.a import *\n")
    assert not result.problems
    assert result.files == 4


def test_an_unrelated_package_with_the_same_name(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.history("rag", "rag", {"1.0": "other = 1"})
    code = "from rag.core import Engine\nfrom rag import Query\n"
    result = run(project, site, client, code)
    assert (result.problems, result.unknown) == ([], ["rag"])

    index.history("rag-hku", "rag.core", {"1.0": "Engine = 1", "2.0": "new = 1"})
    code = "from rag.core import Engine, wrong\n"
    (project / "requirements.txt").write_text("rag-hku<2\n")
    result = run(project, site, client, code)
    assert [p.symbol for p in result.problems] == ["rag.core.wrong"]
    result = run(project, site, client, code, latest=True)
    assert [p.symbol for p in result.problems] == ["rag.core.Engine", "rag.core.wrong"]
    report = result.problems[0].report
    assert report
    assert (report.package, report.first_bad) == ("rag-hku", "2.0")
    assert not any("was taken from the import" in note for note in report.notes)


def test_a_guessed_package_that_once_had_the_name(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.history("rag", "rag", {"1.0": "Query = 1", "2.0": "other = 1"})
    result = run(project, site, client, "from rag import Query\n")
    assert [p.symbol for p in result.problems] == ["rag.Query"]


def test_shared_first_name(project: Path, site: Site, client: Client, index: FakeIndex) -> None:
    index.add("google-genai", "1.0", {"google/genai/__init__.py": "Client = 1"})
    site.install("google-auth", "2", {"google/auth/__init__.py": ""})
    code = "from google import genai\nfrom google.genai import Client, wrong\n"
    result = run(project, site, client, code)
    assert [p.symbol for p in result.problems] == ["google.genai.wrong"]
    assert result.problems[0].report
    assert result.problems[0].report.package == "google-genai"


def test_it_says_when_there_are_too_many_files(
    project: Path, site: Site, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not run(project, site, client, "").stopped
    monkeypatch.setattr(scan_module, "MAX_FILES", 1)
    assert "Only the first 1 files were read" in scan_to_text(run(project, site, client, ""))


def test_a_declared_package_with_only_a_compiled_file(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.add("scan-python", "1.0", {"scan.cpython-312-darwin.so": "compile"})
    (project / "requirements.txt").write_text("scan-python\n")
    result = run(project, site, client, "import scan\nfrom scan import compile\n")
    assert (result.problems, result.unknown) == ([], [])


def test_a_bare_import_does_not_prove_the_package(
    project: Path, site: Site, client: Client, index: FakeIndex
) -> None:
    index.history("qlib", "qlib", {"1.0": "other = 1"})
    code = "import qlib\nfrom qlib.data import D\n"
    result = run(project, site, client, code)
    assert (result.problems, result.unknown) == ([], ["qlib"])

    index.history("pyqlib", "qlib.data", {"1.0": "D = 1"})
    (project / "requirements.txt").write_text("pyqlib\n")
    result = run(project, site, client, code + "from qlib.data import wrong\n")
    assert [p.symbol for p in result.problems] == ["qlib.data.wrong"]
