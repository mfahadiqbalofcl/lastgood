from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import Site

from lastgood.env import (
    Environment,
    EnvironmentProblem,
    own_part,
    parse_requirement,
    provided_module,
    split_site,
)


def test_environment_from_a_traceback(site: Site) -> None:
    env = Environment.locate((str(site.path / "a.py"),))
    assert env
    assert (env.sites, env.python) == ([site.path], "3.12.4")


def test_another_machine_still_gives_the_python_version() -> None:
    env = Environment.locate(("/gone/lib/python3.11/site-packages/a.py",))
    assert env
    assert (env.sites, env.python) == ([], "3.11")


def test_project_venv_is_read_but_not_run(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trap = site.root / "bin" / "python"
    trap.parent.mkdir()
    trap.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\n")
    trap.chmod(0o755)
    site.root.rename(tmp_path / ".venv")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    env = Environment.locate(())
    assert env
    assert env.python == "3.12.4"
    assert "pip" in env.installed
    assert not (tmp_path / "ran").exists()


def test_chosen_python() -> None:
    env = Environment.locate((), sys.executable)
    assert env
    assert "packaging" in env.installed
    with pytest.raises(EnvironmentProblem):
        Environment.locate((), "/no/such/python")


def test_owners(site: Site) -> None:
    site.install("ns-a", "1", {"ns/a/__init__.py": ""})
    site.install("ns-b", "1", {"ns/b/__init__.py": "", "comp.cpython-312-darwin.so": ""})
    env = Environment([site.path], "3.12")
    assert [o.name for o in env.owners("ns.a.gone")] == ["ns-a"]
    assert {o.name for o in env.owners("ns")} == {"ns-a", "ns-b"}
    assert [o.name for o in env.owners("comp")] == ["ns-b"]
    assert env.owners("nothing") == []


def test_damaged_metadata_is_skipped(site: Site) -> None:
    (site.path / "broken-1.dist-info").mkdir()
    (site.path / "empty-1.dist-info").mkdir()
    (site.path / "empty-1.dist-info" / "METADATA").write_bytes(b"\xff\xfe\0")
    assert set(Environment([site.path], "3.12").installed) == {"pip"}


def test_requirements() -> None:
    assert parse_requirement("a>=1; extra == 'x'", "3.12") is None
    assert parse_requirement("a>=1; python_version < '3.9'", "3.12") is None
    assert parse_requirement("not valid !!", "3.12") is None
    assert parse_requirement("a>=1; python_version > '3.9'", "3.12")


def test_split_site_on_windows() -> None:
    assert split_site(r"C:\v\Lib\site-packages\a\b.py") == (r"C:\v\Lib\site-packages", "a/b.py")
    assert split_site("/work/a.py") is None


def test_a_shared_first_name_does_not_make_an_owner(site: Site) -> None:
    site.install("google-auth", "2", {"google/auth/__init__.py": ""})
    site.install("google-cloud-core", "2", {"google/cloud/__init__.py": ""})
    env = Environment([site.path], "3.12")
    assert [o.name for o in env.owners("google.auth.gone")] == ["google-auth"]
    assert env.owners("google.api_core.exceptions") == []
    assert env.owners("google.cloud.storage") == []  # known to come from another package
    assert env.owners(provided_module("google", "genai")) == []
    assert env.owners(provided_module("google.cloud", "logging_v2")) == []
    assert provided_module("lib", "genai") == "lib"


def test_the_part_that_belongs_to_one_package() -> None:
    names = ("requests.sessions", "google.genai.types", "google.cloud.storage.blob", "google")
    assert [own_part(n) for n in names] == [
        "requests", "google.genai", "google.cloud.storage", "google",
    ]  # fmt: skip
