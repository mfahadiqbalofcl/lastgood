"""Command line interface."""

from __future__ import annotations

import argparse
import io
import os
import signal
import subprocess
import sys
import threading
import warnings
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import IO, NoReturn

from packaging.version import InvalidVersion, Version

from lastgood import __version__, skill
from lastgood.diagnose import Diagnosis, Report
from lastgood.env import Environment, EnvironmentProblem
from lastgood.errors import Failure, parse, parse_symbol
from lastgood.index import Client, IndexProblem, default_cache_dir, index_url_from_environment
from lastgood.render import printable, scan_to_json, scan_to_text, to_json, to_text
from lastgood.scan import scan

FIXED, NO_FIX, USAGE, NETWORK = 0, 1, 2, 3
INPUT_LIMIT = 4 * 1024 * 1024

DESCRIPTION = "Find the release that broke a Python import, and the version to install instead."
EPILOG = """\
examples:
  python app.py 2>&1 | lastgood          read an error from a pipe
  lastgood error.log                     read an error from a file
  lastgood run python app.py             run a command and explain its import error
  lastgood check scipy.integrate:simps   ask about one name
  lastgood scan .                        check every import in a project
  lastgood scan --latest .               see what an upgrade would break
  lastgood setup                         teach AI coding agents to use lastgood
  lastgood mcp                           serve AI apps over MCP

exit codes: 0 a fix was found, 1 no fix, 2 bad usage, 3 the package index failed.
"lastgood check" returns 0 when the name exists and 1 when it does not.
"lastgood scan" returns 0 when every import exists and 1 when one does not.
"lastgood run" always returns the exit code of the command it ran.
"""


def _parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--json", action="store_true", help="print JSON")
    shared.add_argument("--package", metavar="NAME", help="package that provides the module")
    shared.add_argument("--installed", metavar="VERSION", help="version that was installed")
    shared.add_argument("--python", metavar="PATH", help="Python whose packages to inspect")
    shared.add_argument("--index-url", metavar="URL", help="package index (default: PyPI)")
    shared.add_argument("--no-cache", action="store_true", help="do not read or write the cache")

    parser = argparse.ArgumentParser(
        prog="lastgood",
        description=DESCRIPTION,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[shared],
        allow_abbrev=False,
    )
    parser.add_argument("file", nargs="?", help='file with the error text, or "-" for a pipe')
    parser.add_argument("--version", action="version", version=f"lastgood {__version__}")

    parser.set_defaults(mode="read")
    return parser


def _sub_parser(mode: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"lastgood {mode}", allow_abbrev=False)
    shared = {
        "run": ("json", "package", "installed", "python", "index_url", "no_cache"),
        "check": ("json", "package", "installed", "python", "index_url", "no_cache"),
        "scan": ("json", "python", "index_url", "no_cache"),
    }
    for action in _parser()._actions:
        if action.dest in shared.get(mode, ()):
            parser._add_action(action)
    if mode == "run":
        parser.description = "Run a command. If it fails on an import, explain why."
        parser.add_argument("command", nargs=argparse.REMAINDER, help="command to run")
    elif mode == "check":
        parser.description = "Look up one name, written module:name or module.name."
        parser.add_argument("symbol", help="for example scipy.integrate:simps")
    elif mode == "scan":
        parser.description = "Check every import in Python files. The code is read, not run."
        parser.add_argument("paths", nargs="*", default=["."], help="files or folders")
        parser.add_argument(
            "--latest", action="store_true", help="compare with the newest releases, not yours"
        )
    elif mode == "setup":
        parser.description = "Install a skill, so AI coding agents use lastgood on their own."
        parser.add_argument(
            "--project", action="store_true", help="only for the project in this folder"
        )
        parser.add_argument("--remove", action="store_true", help="remove the skill again")
    else:
        parser.description = "Serve AI apps over the Model Context Protocol (stdio)."
    parser.set_defaults(mode=mode)
    return parser


def _say(message: str) -> None:
    # Servers, logs and file names can put control characters in a message.
    print(printable(f"lastgood: {message}"), file=sys.stderr)


def _fail(message: str) -> NoReturn:
    _say(f"{message}")
    raise SystemExit(USAGE)


Show = Callable[[str], None]


def _tools(
    args: argparse.Namespace, paths: tuple[str, ...] = ()
) -> tuple[Environment | None, Client, Show]:
    """The environment, the index and the progress line that the options ask for."""
    cache = None if args.no_cache else default_cache_dir()
    client = Client(args.index_url or index_url_from_environment(), cache_dir=cache)
    show = sys.stderr.isatty() and not args.json

    def progress(message: str) -> None:
        if show:
            text = printable(message[:70])
            print(f"\r\x1b[2K{text}", end="", file=sys.stderr, flush=True)

    return Environment.locate(paths, args.python), client, progress


def _diagnose(failure: Failure, args: argparse.Namespace) -> Report:
    env, client, progress = _tools(args, failure.paths)
    try:
        return Diagnosis(failure, env, client, args.package, args.installed, progress).run()
    finally:
        progress("")


def _scan(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.paths]
    if missing := [p for p in paths if not p.exists()]:
        _fail(f"{missing[0]} does not exist")
    try:
        env, client, progress = _tools(args)
        try:
            result = scan(paths, env, client, args.latest, progress)
        finally:
            progress("")
    except EnvironmentProblem as error:
        _fail(str(error))
    except IndexProblem as error:
        _say(str(error))
        return NETWORK
    sys.stdout.write(scan_to_json(result) if args.json else scan_to_text(result))
    sys.stdout.flush()
    return NO_FIX if result.problems else FIXED


def _setup(args: argparse.Namespace) -> int:
    root = Path.cwd() if args.project else Path.home()
    try:
        results = skill.remove(root) if args.remove else skill.install(root)
    except OSError as error:
        _fail(f"cannot write the skill: {error.strerror}")
    for path, outcome in results:
        print(printable(f"{path}: {outcome}"))
    if not args.remove:
        print("Restart your agent. It will use lastgood when a Python import fails.")
    return NO_FIX if any(o.startswith("left alone") for _, o in results) else FIXED


def _serve() -> int:
    try:
        from lastgood import mcp_server  # optional: brings many packages of its own
    except ImportError as error:
        _say(f'{error}. This needs Python 3.11 or newer and the "mcp" extra, see the README')
        return USAGE
    mcp_server.main()
    return FIXED


def _print(report: Report, args: argparse.Namespace, stream: IO[str]) -> None:
    if args.json:
        stream.write(to_json(report))
    else:
        color = stream.isatty() and "NO_COLOR" not in os.environ
        stream.write(to_text(report, color))
    stream.flush()


def _run(command: list[str]) -> tuple[int, str]:
    """Run a command, pass its output through and keep the end of it."""
    try:
        process = subprocess.Popen(  # noqa: S603
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except FileNotFoundError:
        _say(f"command not found: {command[0]}")
        return 127, ""
    except OSError as error:
        _say(f"could not run {command[0]}: {error.strerror}")
        return 126, ""

    def copy(source: IO[bytes], target: IO[bytes], tail: deque[bytes]) -> None:
        for line in iter(source.readline, b""):
            tail.append(line)
            try:
                target.write(line)
                target.flush()
            except (OSError, ValueError):
                pass  # the reader of our output went away; keep draining the command

    tails: list[deque[bytes]] = [deque(maxlen=5000), deque(maxlen=5000)]
    pairs = [(process.stdout, sys.stdout.buffer), (process.stderr, sys.stderr.buffer)]
    threads = [
        threading.Thread(target=copy, args=(source, target, tail), daemon=True)
        for (source, target), tail in zip(pairs, tails, strict=True)
    ]
    for thread in threads:
        thread.start()
    # Ctrl-C reaches the command too, because it shares our terminal. Let it decide.
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        code = process.wait()
    finally:
        signal.signal(signal.SIGINT, previous)
    for thread in threads:
        thread.join(timeout=5)
    # Python prints tracebacks to stderr, pytest to stdout. The later text wins.
    text = b"".join(tails[0]) + b"\n" + b"".join(tails[1])
    return (128 - code if code < 0 else code), text.decode("utf-8", "replace")


def _read_input(args: argparse.Namespace) -> str:
    if args.file and args.file != "-":
        path = Path(args.file)
        try:
            with path.open("rb") as file:
                size = path.stat().st_size
                file.seek(max(0, size - INPUT_LIMIT))
                data = file.read(INPUT_LIMIT)
        except OSError as error:
            _fail(f"cannot read {args.file}: {error.strerror}")
    else:
        if sys.stdin.isatty():
            _parser().print_help(sys.stderr)
            raise SystemExit(USAGE)
        tail: deque[bytes] = deque(maxlen=INPUT_LIMIT // 65536)
        while chunk := sys.stdin.buffer.read(65536):
            tail.append(chunk)
        data = b"".join(tail)
    encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"  # PowerShell >
    return data.decode(encoding, "replace")


def _main(argv: list[str]) -> int:
    if argv[:1] == ["scan"]:
        return _scan(_sub_parser("scan").parse_args(argv[1:]))
    if argv[:1] == ["setup"]:
        return _setup(_sub_parser("setup").parse_args(argv[1:]))
    if argv[:1] == ["mcp"]:
        _sub_parser("mcp").parse_args(argv[1:])
        return _serve()
    if argv[:1] in (["run"], ["check"]):
        args = _sub_parser(argv[0]).parse_args(argv[1:])
    else:
        args = _parser().parse_args(argv)

    if args.installed:
        try:
            Version(args.installed)
        except InvalidVersion:
            _fail(f"{args.installed!r} is not a version number")

    code = None
    output: IO[str] = sys.stdout
    failure: Failure | None
    if args.mode == "check":
        failure = parse_symbol(args.symbol)
        if failure is None:
            _fail(f"{args.symbol!r} is not a name. Write module:name, like scipy.integrate:simps")
    elif args.mode == "run":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            _fail("nothing to run. Example: lastgood run python app.py")
        code, text = _run(command)
        failure = parse(text) if code else None
        if failure is None:
            return code
        output = sys.stderr  # keep the command's own output clean for pipes
        print(file=output)
    else:
        failure = parse(_read_input(args))
        if failure is None:
            _say("no import error found in the input.")
            return USAGE

    assert failure is not None  # noqa: S101
    try:
        report = _diagnose(failure, args)
    except EnvironmentProblem as error:
        _say(f"{error}")
        return USAGE if code is None else code
    except IndexProblem as error:
        _say(f"{error}")
        return NETWORK if code is None else code
    except Exception as error:
        if code is None:
            raise
        # A bug here must not hide the exit code of the user's command.
        _say(f"internal error: {error!r}")
        return code
    _print(report, args, output)
    if code is not None:
        return code
    if failure.asked:
        return FIXED if report.status in ("present", "submodule") else NO_FIX
    return FIXED if report.solved else NO_FIX


def main(argv: list[str] | None = None) -> int:
    # Parsing old packages triggers warnings about their code, not about the user's.
    warnings.simplefilter("ignore")
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")  # old terminals cannot show every character
    try:
        return _main(sys.argv[1:] if argv is None else argv)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        sys.stderr.flush()
        os._exit(130)  # a normal exit would wait for downloads that are still running
    except BrokenPipeError:
        # The reader closed early, as in "lastgood ... | head -1".
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return FIXED
