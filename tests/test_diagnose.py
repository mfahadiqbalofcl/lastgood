from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeIndex, Site

from lastgood.diagnose import Diagnosis, Report
from lastgood.env import Environment
from lastgood.errors import Failure, parse
from lastgood.index import Client
from lastgood.render import to_text


class World:
    """An index and an environment, with a shortcut to diagnose an error in them."""

    def __init__(self, index: FakeIndex, client: Client, site: Site) -> None:
        self.index, self.client, self.site = index, client, site

    def ask(self, error: str, importer: str | None = None, **options: str) -> Report:
        text = error.replace("SITE", str(self.site.path))
        if importer:
            frame = f'  File "{self.site.path / importer}", line 3, in <module>'
            text = f"Traceback (most recent call last):\n{frame}\n{text}"
        failure = parse(text)
        assert failure
        env = Environment([self.site.path], "3.12.4")
        return Diagnosis(failure, env, self.client, **options).run()


@pytest.fixture
def world(index: FakeIndex, client: Client, site: Site) -> World:
    world = World(index, client, site)
    index.history("lib", "lib.a", {f"1.{n}": "old = 1" for n in range(20)})
    index.history("lib", "lib.a", {f"2.{n}": "new = 1" for n in range(10)})
    site.install("lib", "2.5", {"lib/a.py": "new = 1"})
    return world


OLD = "ImportError: cannot import name 'old' from 'lib.a' (SITE/lib/a.py)"


def commands(report: Report) -> list[str | None]:
    return [fix.command for fix in report.fixes]


def test_removed_name(world: World) -> None:
    report = world.ask(OLD)
    assert (report.status, report.last_good, report.first_bad) == ("removed", "1.19", "2.0")
    assert commands(report) == ['python -m pip install "lib<2.0"']
    assert report.checked < 30


def test_newer_importer_comes_first(world: World) -> None:
    uses, copes = "from lib.a import old", "from lib.a import new"
    world.index.history("app", "app.core", {"1.0": uses, "1.1": uses, "1.2": copes, "1.3": copes})
    world.site.install("app", "1.0", {"app/core.py": uses}, requires=("lib>=2",))
    report = world.ask(OLD, "app/core.py")
    assert (report.importer, report.importer_fixed_in) == ("app", "1.2")
    assert commands(report)[0] == 'python -m pip install "app>=1.2"'
    assert report.fixes[1].conflicts == ["app 1.0 needs lib>=2"]


def test_newest_importer_still_broken(world: World) -> None:
    world.index.history("app", "app.core", {"1.0": "from lib.a import old"})
    world.site.install("app", "1.0", {"app/core.py": ""})
    report = world.ask(OLD, "app/core.py")
    assert [fix.kind for fix in report.fixes] == ["pin"]
    assert any("already the newest" in note for note in report.notes)


def test_importer_that_later_dropped_the_module(world: World) -> None:
    world.index.history("app", "extra", {"1": "from lib.a import old", "2": "", "3": ""})
    world.index.history("app", "app.core", {"4": "", "5": ""})
    world.site.install("app", "1", {"extra.py": ""})
    report = world.ask(OLD, "extra.py")
    assert commands(report)[0] == 'python -m pip install "app>=2,<4"'


def test_name_added_later(world: World) -> None:
    world.index.history("new", "new", {"1.0": "", "1.1": "", "1.2": "x = 1", "1.3": "x = 1"})
    world.site.install("new", "1.0", {"new.py": ""})
    report = world.ask("cannot import name 'x' from 'new' (SITE/new.py)")
    assert (report.status, report.added_in) == ("added-later", "1.2")
    assert commands(report) == ['python -m pip install "new>=1.2"']


def test_name_removed_and_brought_back(world: World) -> None:
    history = {"1": "x = 1", "2": "", "3": "", "4": "x = 1"}
    world.index.history("back", "back", history)
    world.site.install("back", "2", {"back.py": ""})
    report = world.ask("cannot import name 'x' from 'back' (SITE/back.py)")
    assert commands(report) == [
        'python -m pip install "back>=4"',
        'python -m pip install "back<2"',
    ]


def test_moved_name_gives_the_new_import(world: World) -> None:
    for version, home in {"1.0": "util", "2.0": "tools"}.items():
        world.index.add("mv", version, {"mv/util.py": "", f"mv/{home}.py": "class Thing: ..."})
    world.site.install("mv", "2.0", {"mv/util.py": "", "mv/tools.py": "class Thing: ..."})
    report = world.ask("cannot import name 'Thing' from 'mv.util' (SITE/mv/util.py)")
    assert commands(report)[0] == "from mv.tools import Thing"


def test_invented_name_suggests_real_ones(world: World) -> None:
    report = world.ask("cannot import name 'newer' from 'lib.a' (SITE/lib/a.py)")
    assert report.status == "never-existed"
    assert not report.solved
    assert any("Similar names in lib.a: new." in note for note in report.notes)


def test_published_release_has_it(world: World) -> None:
    report = world.ask("cannot import name 'new' from 'lib.a' (SITE/lib/a.py)")
    assert report.status == "present"
    assert commands(report) == ['python -m pip install --force-reinstall --no-deps "lib==2.5"']


def test_missing_module_of_an_installed_package(world: World) -> None:
    world.index.history("lib2", "lib2.old", {"1": ""})
    world.index.history("lib2", "lib2.new", {"2": ""})
    world.site.install("lib2", "2", {"lib2/new.py": ""})
    report = world.ask("ModuleNotFoundError: No module named 'lib2.old'")
    assert (report.status, report.last_good) == ("removed", "1")


def test_unknown_package_is_never_guessed_for_missing_modules(world: World) -> None:
    report = world.ask("ModuleNotFoundError: No module named 'reqeusts'")
    assert report.status == "not-installed"
    assert not report.fixes
    assert not [path for path, _ in world.index.requests if "reqeusts" in path]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("cannot import name 'x' from 'mine' (/work/mine.py)", "local"),
        ("cannot import name 'x' from 'random' (/work/random.py)", "shadowed"),
        ("cannot import name 'x' from partially initialized module 'mine' (/work/mine.py)",
         "circular"),
        ("module 'inspect' has no attribute 'getargspec'", "python-removed"),
        ("No module named 'distutils'", "python-removed"),
        ("cannot import name 'Self' from 'typing' (/usr/lib/python3.10/typing.py)",
         "python-too-old"),
        ("No module named 'tomllib'", "python-too-old"),
        ("module 'signal' has no attribute 'SIGNOPE'", "stdlib"),
    ],
)  # fmt: skip
def test_cases_without_a_guilty_release(world: World, error: str, status: str) -> None:
    report = world.ask(error)
    assert report.status == status
    assert report.notes
    assert {path for path, _ in world.index.requests} <= {"/simple/mypy/"}


def test_python_version_comes_from_the_error_first(world: World) -> None:
    report = world.ask("cannot import name 'Self' from 'typing' (/usr/lib/python3.10/typing.py)")
    assert report.notes[0] == "Use Python 3.11 or newer. The error came from Python 3.10."
    report = world.ask("cannot import name 'Self' from 'typing'")
    assert "Python 3.12.4 has it, so another Python ran this code." in report.notes[0]


def test_old_build_tools_in_an_isolated_build(world: World) -> None:
    old = "import pkgutil\npkgutil.ImpImporter"
    guard = "import pkgutil\nif hasattr(pkgutil, 'ImpImporter'):\n    pkgutil.ImpImporter"
    world.index.history("setuptools", "pkg_resources.x", {"60": old, "66": guard})
    frame = "/tmp/pip-build-env-x/overlay/lib/python3.12/site-packages/pkg_resources/x.py"
    report = world.ask(
        f'  File "{frame}", line 9, in <module>\n'
        "AttributeError: module 'pkgutil' has no attribute 'ImpImporter'"
    )
    assert report.importer_fixed_in == "66"
    assert any("project being built" in note for note in report.notes)
    assert not report.fixes


def test_local_installs_and_private_packages(world: World) -> None:
    world.site.install("edit", "1.0", {"edit.py": ""}, direct_url=True)
    report = world.ask("cannot import name 'x' from 'edit' (SITE/edit.py)")
    assert report.status == "local"
    world.site.install("private", "1.0", {"private.py": ""})
    report = world.ask("cannot import name 'x' from 'private' (SITE/private.py)")
    assert report.status == "undetermined"
    assert report.notes == ["private is not on this package index."]


def test_unknown_version_is_labelled(world: World) -> None:
    world.index.history("guess", "guess", {"1": "x = 1", "2": ""})
    report = world.ask("cannot import name 'x' from 'guess'")
    assert report.assumed
    assert "Assumed    guess 2" in to_text(report)
    assert any("taken from the import" in note for note in report.notes)
    forced = world.ask("cannot import name 'x' from 'guess'", installed="2")
    assert not forced.assumed


def test_shared_first_names_use_the_second_part(world: World) -> None:
    world.index.add("google", "1", {"google.py": ""})
    world.index.history("google-adk", "google.adk.tools", {"1": "x = 1", "2": ""})
    report = world.ask("cannot import name 'x' from 'google.adk.tools'")
    assert (report.package, report.last_good) == ("google-adk", "1")


def test_code_that_moved_to_a_part_of_the_package(world: World) -> None:
    """fastmcp 3.3 became an empty package that installs fastmcp-slim."""
    part = "Metadata-Version: 2.1\nRequires-Dist: big-slim[all]==2.0\n\nRequires-Dist: x==1\n"
    world.index.add("big", "1.0", {"big/__init__.py": "x = 1\ngone = 1"})
    world.index.add("big", "2.0", {"big-2.0.dist-info/METADATA": part})
    world.index.add("big-slim", "2.0", {"big/__init__.py": "x = 1"})
    assert world.ask("cannot import name 'x' from 'big'").status == "present"
    report = world.ask("cannot import name 'gone' from 'big'")
    assert (report.status, report.first_bad) == ("removed", "2.0")


def test_shared_folder_split_over_packages(world: World) -> None:
    needs = "Requires-Dist: net-store>=1\nRequires-Dist: other>=1\n"
    world.index.add("net", "1", {"net/graph.py": "", "net-1.dist-info/METADATA": needs})
    world.index.add("net-store", "3", {"net/store.py": "save = 1"})
    assert world.ask("cannot import name 'save' from 'net.store'").status == "present"
    assert world.ask("cannot import name 'lost' from 'net.store'").status == "never-existed"
    assert "/simple/other/" not in [path for path, _ in world.index.requests]


def test_a_package_that_needs_itself(world: World) -> None:
    for name, other in (("loop", "loop-b"), ("loop-b", "loop")):
        files = {f"{name}-1.dist-info/METADATA": f"Requires-Dist: {other}==1\n"}
        world.index.add(name, "1", files)
    assert world.ask("cannot import name 'x' from 'loop'").status == "never-existed"


def test_unreadable_releases_are_not_called_proof(world: World) -> None:
    for version in ("1", "2", "3"):
        world.index.add_file("bad", f"bad-{version}-py3-none-any.whl", b"junk")
    world.site.install("bad", "3", {"bad.py": ""})
    report = world.ask("cannot import name 'x' from 'bad' (SITE/bad.py)")
    assert report.status == "undetermined"


def test_poetry_uv_and_tool_commands(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    root = world.site.root.parent
    monkeypatch.chdir(root)
    for lock, command in {"poetry.lock": "poetry add", "uv.lock": "uv add"}.items():
        (root / lock).write_text("")
        assert commands(world.ask(OLD)) == [f'{command} "lib<2.0"']


def test_tool_environments(index: FakeIndex, client: Client, tmp_path: Path) -> None:
    index.history("lib", "lib", {"1": "old = 1", "2": ""})
    for folder, command in {
        "pipx/venvs/black": 'pipx inject --force black "lib<2"',
        "uv/tools/black": 'uv tool install --force black --with "lib<2"',
    }.items():
        site = Site(tmp_path / folder)
        site.install("lib", "2", {"lib.py": ""})
        failure = parse(f"cannot import name 'old' from 'lib' ({site.path}/lib.py)")
        assert failure
        env = Environment([site.path], "3.12")
        assert commands(Diagnosis(failure, env, client).run()) == [command]


def test_control_characters_never_reach_the_terminal(world: World) -> None:
    report = world.ask(OLD)
    report.notes.append("\x1b]0;owned\x07 \u202etxt.exe\r")
    text = to_text(report)
    assert not {"\x1b", "\x07", "\u202e", "\r"} & set(text)


def test_submodule_that_nothing_imported(world: World) -> None:
    files = {"sub/__init__.py": "", "sub/part.py": ""}
    world.index.add("sub", "1", files)
    world.site.install("sub", "1", files)
    report = world.ask("AttributeError: module 'sub' has no attribute 'part'")
    assert (report.status, commands(report)) == ("submodule", ["import sub.part"])


def test_submodule_when_the_version_is_not_known(index: FakeIndex, client: Client) -> None:
    """A newer version is no help: no release loads the module by itself."""
    index.add("sub", "1", {"sub/__init__.py": ""})
    index.add("sub", "2", {"sub/__init__.py": "", "sub/part.py": ""})
    failure = parse("AttributeError: module 'sub' has no attribute 'part'")
    assert failure
    report = Diagnosis(failure, None, client).run()
    assert (report.status, commands(report)) == ("submodule", ["import sub.part"])


def test_a_question_that_cannot_be_answered(index: FakeIndex, client: Client) -> None:
    """Without a crash, "cannot tell" must not become "was removed"."""
    copied = "from .ctx import c\nglobals().update((n, getattr(c, n)) for n in c.__all__)\n"
    context = "class C:\n    def cpu_count(self): ...\n"
    index.add("lib", "1.0", {"lib/__init__.py": "cpu_count = 1"})
    index.add("lib", "2.0", {"lib/__init__.py": copied, "lib/ctx.py": context})
    report = Diagnosis(Failure("name", "lib", "cpu_count", asked=True), None, client).run()
    assert (report.status, report.fixes) == ("undetermined", [])
    crash = Diagnosis(Failure("name", "lib", "cpu_count"), None, client).run()
    assert (crash.status, crash.last_good) == ("removed", "1.0")
