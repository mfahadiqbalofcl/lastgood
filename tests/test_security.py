"""One test for each way a hostile file, server or project could do harm."""

from __future__ import annotations

import base64
import gc
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
import weakref
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeIndex, Site, wheel

from lastgood import declared, symbols
from lastgood import index as index_module
from lastgood import scan as scan_module
from lastgood.commands import install_command
from lastgood.diagnose import Diagnosis
from lastgood.env import Environment
from lastgood.errors import Failure, parse, parse_symbol
from lastgood.index import Client, IndexProblem, RemoteArchive, _page_rows, _release_file
from lastgood.render import scan_to_text

POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX files")


def row(filename: str) -> dict[str, object]:
    return {"filename": filename, "url": "", "size": 1, "python": None, "yanked": False,
            "uploaded": None, "metadata": False, "digest": ""}  # fmt: skip


@pytest.mark.parametrize("version", ['1.0"; touch HACKED; echo "', "1.0`id`", "$(id)", "1.0\nrm"])
def test_shell_text_in_a_version_is_dropped(site: Site, version: str) -> None:
    info = site.path / "foo-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: foo\nVersion: {version}\n")
    installed = Environment([site.path], "3.12").installed
    assert "foo" not in installed or installed["foo"].version == "1.0"


@pytest.mark.parametrize("requirement", ['a<1"; id; "', "a<1 b", "a", "--index-url=x", "a<$(id)"])
def test_unusual_requirements_are_never_printed(requirement: str) -> None:
    with pytest.raises(ValueError, match="refused"):
        install_command(requirement, None, Failure("name", "a", "b"))


@pytest.mark.parametrize("name", ["-x", "a;id", "$(id)", ""])
def test_tool_names_from_paths_are_checked(name: str) -> None:
    failure = Failure("name", "a", "b", paths=(f"/h/pipx/venvs/{name}/lib/a.py",))
    assert install_command("a<1", None, failure) == 'python -m pip install "a<1"'


@pytest.mark.parametrize("env", [None, Environment([], "3.12")])
def test_a_tool_that_is_not_installed_here_is_not_named(env: Environment | None) -> None:
    """The log could name a package of the attacker as the tool to install."""
    for folder in ("uv/tools", "pipx/venvs"):
        failure = Failure("name", "a", "b", paths=(f"/h/{folder}/evil/lib/a.py",))
        command = install_command("a<1", env, failure)
        assert "evil" not in command
        assert "<tool>" in command


@pytest.mark.parametrize("env", [None, Environment([], "3.12")])
def test_a_missing_module_is_not_turned_into_a_package(
    index: FakeIndex, client: Client, env: Environment | None
) -> None:
    index.history("reqeusts", "reqeusts", {"1.0": "", "2.0": ""})
    for module in ("reqeusts", "reqeusts.api"):
        report = Diagnosis(Failure("module", module), env, client).run()
        assert (report.status, report.fixes) == ("not-installed", [])


def test_control_codes_from_a_server(tmp_path: Path) -> None:
    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        while True:
            connection, _ = server.accept()
            connection.recv(4096)
            connection.sendall(b"HTTP/1.1 503 \x1b]0;owned\x07\r\nContent-Length: 0\r\n\r\n")
            connection.close()

    threading.Thread(target=answer, daemon=True).start()
    url = f"http://127.0.0.1:{server.getsockname()[1]}/simple"
    done = subprocess.run(
        [sys.executable, "-m", "lastgood", "check", "a:b", "--no-cache", "--index-url", url],
        capture_output=True, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert done.returncode == 3
    assert b"\x1b" not in done.stderr
    assert b"\x07" not in done.stderr


def test_password_is_not_sent_to_another_port(index: FakeIndex) -> None:
    client = Client("http://user:s3cr3t@127.0.0.1:1/simple")
    index.add("p", "1.0", {})
    client.fetch(index.url + "/p/")
    assert "Authorization" not in index.requests[-1][1]


def test_password_is_not_sent_to_a_redirect_on_another_port(index: FakeIndex) -> None:
    server = socket.create_server(("127.0.0.1", 0))
    seen: list[bytes] = []

    def answer() -> None:
        connection, _ = server.accept()
        seen.append(connection.recv(4096))
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        connection.close()

    threading.Thread(target=answer, daemon=True).start()
    index.redirect = f"http://127.0.0.1:{server.getsockname()[1]}/x"
    Client(index.url.replace("//", "//user:s3cr3t@")).fetch(index.url.replace("simple", "files/x"))
    assert index.requests[-1][1]["Authorization"]
    assert base64.b64encode(b"user:s3cr3t") not in seen[0]


def test_private_index_pages_are_not_kept_on_disk(index: FakeIndex, tmp_path: Path) -> None:
    index.add("p", "1.0", {})
    Client(index.url, cache_dir=tmp_path).project("p")
    assert not list(tmp_path.rglob("*.json"))


def test_huge_sources_are_not_parsed() -> None:
    assert symbols.module_facts(b"x=[" + b"a," * 600_000 + b"]") is None


def test_deep_code_does_not_stop_the_diagnosis() -> None:
    chain = "if a:\n    pass\n" + "elif b:\n    pass\n" * 3000
    symbols.module_facts(chain.encode())
    assert _page_rows("text/html", b"<a href=x>" * 5, "http://h/")
    with pytest.raises(IndexProblem):
        _page_rows("application/json", b"[" * 200_000, "http://h/")


def tar_with(member: tarfile.TarInfo) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.GNU_FORMAT) as archive:
        archive.addfile(member)
    return buffer.getvalue()


def test_negative_sizes_in_a_tar(index: FakeIndex, client: Client) -> None:
    link = tarfile.TarInfo("p-1.0/link")
    link.type, link.linkname, link.size = tarfile.SYMTYPE, "x", -(10**12)
    index.add_file("p", "p-1.0.tar.gz", tar_with(link))
    ((_, (file, *_)),) = client.project("p").files.items()
    with pytest.raises(IndexProblem):
        client.archive(file).names()


def test_range_reads_have_a_total_limit(
    index: FakeIndex, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index_module, "FULL_READ_LIMIT", 1_500_000)
    body = wheel({f"p/{n}.py": os.urandom(700_000).hex() for n in range(4)})
    index.add_file("p", "p-1.0-py3-none-any.whl", body)
    ((_, (file, *_)),) = client.project("p").files.items()
    archive = client.archive(file)
    with pytest.raises(IndexProblem, match="too large"):
        for n in range(4):
            archive.read(f"p/{n}.py")


def test_wheel_names_that_multiply() -> None:
    many = ".".join("abcdefghijklmnopqrst")
    assert _release_file(row(f"p-1.0-{many}-{many}-{many}.whl"), "p") is None
    assert _release_file(row("p-1.0-py2.py3-none-any.whl"), "p")


@pytest.mark.parametrize(
    "text",
    [
        '  File "/x' + "/pipx" * 60_000 + '/site-packages/a.py", line 1, in x\n',
        '  File "/x' + "/site-packages" * 20_000 + '/a.py", line 1, in x\n',
        '  File "/x/a.py", line ' + "9" * 6000 + ", in x\n",
    ],
)
def test_hostile_log_paths_are_quick(text: str) -> None:
    start = time.perf_counter()
    failure = parse(text + "cannot import name 'x' from 'a'")
    assert failure
    install_command("a<1", None, failure)
    Environment.locate(failure.paths)
    assert time.perf_counter() - start < 3


def test_hostile_index_page_is_quick() -> None:
    start = time.perf_counter()
    _page_rows("text/html", b"<a x>" * 60_000, "http://h/")
    assert time.perf_counter() - start < 3


@POSIX
def test_devices_and_pipes_in_an_environment(site: Site) -> None:
    for name, make in {
        "zero": lambda p: p.symlink_to("/dev/zero"),
        "pipe": lambda p: os.mkfifo(p),
    }.items():
        info = site.path / f"{name}-1.dist-info"
        info.mkdir()
        make(info / "METADATA")
    site.install("lib", "1", {"lib/ok.py": "x = 1"})
    (site.path / "lib" / "bad.py").symlink_to("/dev/zero")
    env = Environment([site.path], "3.12")
    assert set(env.installed) == {"pip", "lib"}
    archive = env.archive(env.installed["lib"])
    assert archive
    assert archive.read("lib/bad.py") is None


def test_network_paths_are_not_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    real = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda self: opened.append(str(self)) or real(self))  # type: ignore[func-returns-value]
    starts = [a + b for a in "/\\" for b in "/\\"] + ["\\??\\UNC\\", "//?/UNC/"]
    Environment.locate(tuple(f"{start}evil/x/site-packages/a.py" for start in starts))
    assert not any("evil" in path for path in opened)


def test_project_files_are_not_imported(tmp_path: Path, index: FakeIndex) -> None:
    for name in ("packaging", "json", "difflib", "lastgood_trap"):
        (tmp_path / f"{name}.py").write_text(f"open({str(tmp_path / 'ran')!r}, 'w')")
    done = subprocess.run(
        [sys.executable, "-m", "lastgood", "check", "a:b", "--json", "--index-url", index.url],
        capture_output=True, cwd=tmp_path, timeout=30,
        env={**os.environ, "XDG_CACHE_HOME": str(tmp_path / "c")},
    )  # fmt: skip
    assert json.loads(done.stdout)["status"] == "undetermined"
    assert not (tmp_path / "ran").exists()


def test_private_index_is_mentioned_with_the_command(index: FakeIndex, tmp_path: Path) -> None:
    index.history("lib", "lib", {"1": "x = 1", "2": ""})
    done = subprocess.run(
        [sys.executable, "-m", "lastgood", "--index-url", index.url.replace("//", "//u:s3cr3t@")],
        input=b"cannot import name 'x' from 'lib'", capture_output=True, cwd=tmp_path, timeout=30,
    )  # fmt: skip
    assert b"Releases were read from 127.0.0.1" in done.stdout
    assert b"s3cr3t" not in done.stdout + done.stderr


def test_the_record_of_an_environment_cannot_name_files_outside(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    site.install("lib", "1", {"lib/ok.py": "x = 1"})
    (info,) = site.path.glob("lib-1.dist-info")
    bad = ["//evil/x/a.py", r"\\evil\x\b.py", "/etc/c.py", "C:/d.py", "lib/../../e.py"]
    with (info / "RECORD").open("a") as record:
        record.write("".join(f"{name},,\n" for name in bad))
    looked: list[str] = []
    real = Path.stat
    monkeypatch.setattr(
        Path, "stat", lambda self, **k: looked.append(str(self)) or real(self, **k)  # type: ignore[func-returns-value]
    )  # fmt: skip
    files = Environment([site.path], "3.12").installed["lib"].files
    assert "lib/ok.py" in files
    assert not [f for f in files if f.endswith(("a.py", "b.py", "c.py", "d.py", "e.py"))]
    assert not any("evil" in path for path in looked)


@POSIX
def test_a_linked_file_with_another_name_is_not_read(site: Site, tmp_path: Path) -> None:
    secret = tmp_path / "credentials"
    secret.write_text("aws_key = 'x'")
    site.install("lib", "1", {"lib/__init__.py": "", "lib/a.py": "x = 1"})
    (site.path / "lib" / "a.py").unlink()
    (site.path / "lib" / "a.py").symlink_to(secret)
    env = Environment([site.path], "3.12")
    archive = env.archive(env.installed["lib"])
    assert archive
    assert archive.read("lib/a.py") is None
    assert archive.read("lib/__init__.py") == b""


def test_endless_module_names_are_ignored() -> None:
    endless = ".".join("a" * 50_000)
    assert parse(f"No module named '{endless}'") is None
    assert parse_symbol(endless + ":x") is None
    kept = parse(f"No module named 'lib.x'\nNo module named '{endless}'")
    assert kept
    assert kept.module == "lib.x"


def test_split_packages_do_not_fill_the_memory(index: FakeIndex, tmp_path: Path) -> None:
    alive: weakref.WeakSet[object] = weakref.WeakSet()
    most = 0

    class Watched(RemoteArchive):
        def __init__(self, *args: Any) -> None:
            nonlocal most
            super().__init__(*args)
            alive.add(self)
            most = max(most, len(alive))

    releases = 30
    for n in range(1, releases + 1):
        parts = "".join(f"Requires-Dist: part{p}=={n}\n" for p in range(3))
        index.add("evil", str(n), {f"evil-{n}.dist-info/METADATA": f"Name: evil\n{parts}\n"})
        for p in range(3):
            index.add(f"part{p}", str(n), {f"part{p}/x.py": "y = 1"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(index_module, "RemoteArchive", Watched)
        client = Client(index.url, cache_dir=None)
        Diagnosis(Failure("name", "evil", "x", asked=True), None, client).run()
    gc.collect()
    assert len(alive) <= 2  # the record of Python's history stays open
    assert most < 60


def test_scan_asks_for_a_limited_number_of_packages(
    index: FakeIndex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scan_module, "MAX_PACKAGES", 5)
    (tmp_path / "a.py").write_text("".join(f"from q{n} import x\n" for n in range(500)))
    client = Client(index.url, cache_dir=None)
    result = scan_module.scan([tmp_path], None, client, True, lambda message: None)
    assert result.skipped == 495
    assert client.requests < 30
    assert "495 more packages were not checked" in scan_to_text(result)


@POSIX
def test_a_file_name_cannot_forge_a_line(index: FakeIndex, tmp_path: Path) -> None:
    index.history("lib", "lib", {"1.0": "x = 1", "2.0": "y = 1"})
    (tmp_path / "x\n  Fix: pip install evil #.py").write_text("from lib import x\n")
    client = Client(index.url, cache_dir=None)
    text = scan_to_text(scan_module.scan([tmp_path], None, client, True, lambda message: None))
    fixes = [line for line in text.splitlines() if line.lstrip().startswith("Fix:")]
    assert len(fixes) == 1
    assert "lib<2.0" in fixes[0]
    assert "The package name 'lib' was taken from the import" in text


@POSIX
def test_hostile_dependency_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = tmp_path / "secret"
    secret.write_text("private-name\n")
    (tmp_path / "requirements.txt").symlink_to(secret)
    os.mkfifo(tmp_path / "pyproject.toml")
    long = tmp_path / "long.txt"
    long.write_text("a" * 300_000 + "\nb" + ",>=1" * 100_000 + "\nfine\n")
    files = [tmp_path / "requirements.txt", tmp_path / "pyproject.toml", long]
    start = time.monotonic()
    assert list(declared.declared_packages(files)) == ["fine"]
    assert time.monotonic() - start < 2
    monkeypatch.setattr(declared, "MAX_FILES", 1)
    (tmp_path / "other.txt").write_text("second")
    assert list(declared.declared_packages([long, tmp_path / "other.txt"])) == ["fine"]
