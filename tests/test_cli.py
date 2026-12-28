"""Use the command the way people do, and in the ways that usually break one."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import FakeIndex, Site

ERROR = "ImportError: cannot import name 'old' from 'lib' (SITE/lib.py)\n"


class Cli:
    def __init__(self, index: FakeIndex, site: Site, home: Path) -> None:
        self.index, self.site, self.home = index, site, home
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / "cache"),
            "LOCALAPPDATA": str(home / "cache"),
            "PIP_INDEX_URL": index.url,
            "PYTHONWARNINGS": "always",
        }
        if "SYSTEMROOT" in os.environ:  # Windows has no network without it
            self.env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    def __call__(
        self, *args: str, stdin: str | bytes = b"", **env: str
    ) -> subprocess.CompletedProcess[str]:
        data = stdin.encode() if isinstance(stdin, str) else stdin
        done = subprocess.run(
            [sys.executable, "-m", "lastgood", *args],
            input=data.replace(b"SITE", str(self.site.path).encode()),
            capture_output=True, env={**self.env, **env}, cwd=self.home, timeout=60,
        )  # fmt: skip
        out, err = done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")
        assert "Traceback (most recent call last)" not in err.replace("BOOM", "")
        out, err = out.replace("\r\n", "\n"), err.replace("\r\n", "\n")
        return subprocess.CompletedProcess(args, done.returncode, out, err)


@pytest.fixture
def cli(index: FakeIndex, site: Site, tmp_path: Path) -> Cli:
    index.history("lib", "lib", {"1.0": "old = 1\ns = '\\d'", "2.0": "new = 1"})
    site.install("lib", "2.0", {"lib.py": "new = 1"})
    return Cli(index, site, tmp_path)


def test_pipe_and_file(cli: Cli) -> None:
    done = cli(stdin=ERROR)
    assert done.returncode == 0
    assert done.stdout.startswith("lib 2.0 (released 2025-01-02) removed lib.old\n")
    assert '"lib<2.0"' in done.stdout
    assert done.stderr == ""
    (cli.home / "error.log").write_text(ERROR.replace("SITE", str(cli.site.path)))
    assert cli("error.log").stdout == done.stdout
    assert cli("-", stdin=ERROR).stdout == done.stdout


def test_json(cli: Cli) -> None:
    report = json.loads(cli("--json", stdin=ERROR).stdout)
    assert report["schema"] == 1
    assert (report["status"], report["last_good"], report["first_bad"]) == ("removed", "1.0", "2.0")
    assert report["fixes"][0]["command"] == 'python -m pip install "lib<2.0"'


def test_check(cli: Cli) -> None:
    for symbol in ("lib:old", "lib.old"):
        assert "2.0" in cli("check", symbol, "--installed", "2.0").stdout
    assert cli("check", "lib:old", "--installed", "2.0").returncode == 1
    found = cli("check", "lib:new", "--installed", "2.0")
    assert found.returncode == 0
    assert "reinstall" not in found.stdout
    for bad in ("a b", "../x", "a:b:c", "", "a;b"):
        assert cli("check", bad).returncode == 2


def test_run_keeps_output_and_exit_code(cli: Cli) -> None:
    code = "import sys; print('hello'); sys.stderr.write(sys.argv[1]); sys.exit(7)"
    error = ERROR.replace("SITE", str(cli.site.path))
    done = cli("run", sys.executable, "-c", code, error)
    assert (done.returncode, done.stdout) == (7, "hello\n")
    assert '"lib<2.0"' in done.stderr
    fine = cli("run", "--", sys.executable, "-c", "print('ok')")
    assert (fine.returncode, fine.stdout, fine.stderr) == (0, "ok\n", "")
    # The options after the command belong to the command.
    assert cli("run", sys.executable, "--version").stdout.startswith("Python 3")


def test_run_failures(cli: Cli) -> None:
    assert cli("run").returncode == 2
    assert cli("run", "no-such-command-xyz").returncode == 127
    assert cli("run", str(cli.home)).returncode == 126


def ctrl_c_works() -> None:
    """Shells start background jobs with Ctrl-C ignored, and children inherit that."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_ctrl_c_during_a_slow_download(cli: Cli) -> None:
    cli.index.delay = 8
    process = subprocess.Popen(
        [sys.executable, "-m", "lastgood", "check", "lib:old"],
        env=cli.env, stderr=subprocess.PIPE, start_new_session=True, preexec_fn=ctrl_c_works,
    )  # fmt: skip
    while not any("files" in path for path, _ in cli.index.requests):
        time.sleep(0.02)
    start = time.monotonic()
    os.killpg(process.pid, signal.SIGINT)
    _, err = process.communicate(timeout=20)
    assert process.returncode == 130
    assert b"Traceback" not in err
    assert time.monotonic() - start < 4


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_run_signals(cli: Cli) -> None:
    killed = cli("run", sys.executable, "-c", "import os; os.kill(os.getpid(), 9)")
    assert killed.returncode == 137
    process = subprocess.Popen(
        [sys.executable, "-m", "lastgood", "run", sys.executable, "-c",
         "print('up', flush=True); import time; time.sleep(30)"],
        env=cli.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        preexec_fn=ctrl_c_works,
    )  # fmt: skip
    assert process.stdout
    process.stdout.readline()
    time.sleep(0.2)
    os.killpg(process.pid, signal.SIGINT)  # what Ctrl-C does
    _, err = process.communicate(timeout=10)
    assert process.returncode in (1, 130)
    assert b"lastgood/cli.py" not in err


@pytest.mark.parametrize(
    "junk", [b"", b"\0\xff" * 5000, b"hello\n", b"\xff\xfe\xff", os.urandom(200_000)]
)
def test_input_without_an_import_error(cli: Cli, junk: bytes) -> None:
    done = cli(stdin=junk)
    assert done.returncode == 2
    assert "no import error found" in done.stderr


def test_awkward_but_valid_input(cli: Cli) -> None:
    expected = cli(stdin=ERROR).stdout
    text = ERROR.replace("SITE", str(cli.site.path))
    assert cli(stdin=text.encode("utf-16")).stdout == expected  # PowerShell redirects
    assert cli(stdin=text.replace("\n", "\r\n")).stdout == expected
    assert cli(stdin="noise\n" * 2_000_000 + text).stdout == expected  # a 12 MB log
    assert cli(stdin="\x1b[31m" + text).stdout == expected


def test_bad_usage(cli: Cli) -> None:
    assert cli("missing.log").returncode == 2
    assert cli(str(cli.home)).returncode == 2
    assert cli("--nope").returncode == 2
    assert cli("--python", "/no/python", stdin=ERROR).returncode == 2
    assert cli("--installed", "banana", stdin=ERROR).returncode == 2
    assert cli("--package", "../../x", stdin=ERROR).returncode in (1, 2)
    assert cli("--version").stdout.startswith("lastgood ")
    assert "examples" in cli("--help").stdout


def test_index_problems(cli: Cli) -> None:
    for url in ("http://127.0.0.1:9/simple", "file:///etc", "nonsense", "http://[bad"):
        done = cli("--index-url", url, stdin=ERROR)
        assert done.returncode == 3, url
        assert done.stderr.startswith("lastgood: ")
    secret = cli("--index-url", "http://me:s3cr3t@127.0.0.1:9/simple", stdin=ERROR)
    assert "s3cr3t" not in secret.stdout + secret.stderr


def test_read_only_cache(cli: Cli) -> None:
    (cli.home / "cache").write_text("a file, not a folder")
    assert cli(stdin=ERROR).returncode == 0


def test_no_cache_writes_nothing(cli: Cli) -> None:
    assert cli("--no-cache", stdin=ERROR).returncode == 0
    assert not (cli.home / "cache").exists()


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX shell")
def test_reader_that_closes_early(cli: Cli) -> None:
    (cli.home / "e.log").write_text(ERROR.replace("SITE", str(cli.site.path)))
    done = subprocess.run(
        f"'{sys.executable}' -m lastgood e.log | true",
        shell=True, capture_output=True, env=cli.env, cwd=cli.home, timeout=30,
    )  # fmt: skip
    assert done.stderr == b""


def test_ascii_terminal(cli: Cli) -> None:
    text = "ModuleNotFoundError: No module named 'caf\u00e9'"
    done = cli(stdin=text, PYTHONIOENCODING="ascii", LC_ALL="C", PYTHONUTF8="0")
    assert done.returncode == 1


def test_environment_is_left_alone(cli: Cli) -> None:
    before = {p: p.stat().st_mtime_ns for p in cli.site.root.rglob("*")}
    cli(stdin=ERROR)
    assert {p: p.stat().st_mtime_ns for p in cli.site.root.rglob("*")} == before
