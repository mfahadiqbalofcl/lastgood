"""When did Python itself gain or lose a name?

The answer comes from typeshed, the community record of the standard library that type
checkers use. Every mypy release contains a copy, so new Python versions are known here
without a new release of lastgood. The files are read as text, like every other package.
"""

from __future__ import annotations

import ast
import re
import sysconfig
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from lastgood import symbols
from lastgood.env import LocalArchive, is_plain_file
from lastgood.index import Client, IndexProblem, RemoteArchive
from lastgood.symbols import Presence

PROVIDER = "mypy"
_ROOT = "mypy/typeshed/stdlib/"
_FRESH = 24 * 3600
_RANGE = re.compile(r"(?P<module>[\w.]+):\s*3\.(?P<first>\d{1,3})\s*-\s*(?:3\.(?P<last>\d{1,3}))?")
_OLDEST = 9  # typeshed forgets what changed before the oldest Python it supports


@dataclass(frozen=True)
class Change:
    """Versions such as "3.15". Both None means no known Python has the name."""

    added: str | None = None
    removed: str | None = None


class PythonHistory:
    def __init__(self, client: Client) -> None:
        self._client = client
        self._archive: RemoteArchive | None = None
        self._digest = ""
        self._trees: dict[str, ast.Module | None] = {}
        self._lock = threading.Lock()
        self._ranges: dict[str, tuple[int, int | None]] | None = None

    def has_module(self, module: str) -> bool:
        """Is this a standard library module in any Python 3?"""
        ranges = self._load()
        return module.partition(".")[0] in ranges

    def find(self, module: str, name: str | None) -> Change | None:
        """None when nothing changed, or when the record could not be read."""
        change = self._recorded(module, name)
        # typeshed leaves out some names without documentation.
        return None if change == Change() and _in_this_python(module, name) else change

    def _recorded(self, module: str, name: str | None) -> Change | None:
        ranges = self._load()
        if module.partition(".")[0] not in ranges:
            return None
        key = f"{self._digest}|{module}|{name or ''}"
        known = self._client.cached("python", key)
        if isinstance(known, list) and len(known) == 3:
            return Change(known[1], known[2]) if known[0] else None
        try:
            change = self._compare(ranges, module, name)
        except IndexProblem:
            return None
        row = [change is not None, change and change.added, change and change.removed]
        self._client.store("python", key, row)
        return change

    # -- Reading the record ----------------------------------------------------

    def _load(self) -> dict[str, tuple[int, int | None]]:
        with self._lock:
            return self._load_once()

    def _load_once(self) -> dict[str, tuple[int, int | None]]:
        if self._ranges is not None:
            return self._ranges
        self._ranges = {}
        try:
            text = self._client.cached("python", self._client.index_url, _FRESH)
            if not (isinstance(text, list) and len(text) == 2):
                text = [self._newest().file.digest, self._read("VERSIONS").decode()]
                self._client.store("python", self._client.index_url, text)
        except (IndexProblem, UnicodeDecodeError):
            return self._ranges
        self._digest = str(text[0])
        for line in str(text[1]).splitlines():
            if match := _RANGE.match(line):
                last = int(match["last"]) if match["last"] else None
                self._ranges[match["module"]] = (int(match["first"]), last)
        return self._ranges

    def _newest(self) -> RemoteArchive:
        if self._archive is None:
            project = self._client.project(PROVIDER)
            versions = project.versions(None)
            file = project.best_file(versions[-1], None) if versions else None
            if file is None:
                raise IndexProblem(f"{PROVIDER} has no release that can be read")
            self._archive = self._client.archive(file)
        return self._archive

    def _read(self, relative: str) -> bytes:
        return self._newest().read(_ROOT + relative) or b""

    # -- Comparing versions ----------------------------------------------------

    def _compare(
        self, ranges: dict[str, tuple[int, int | None]], module: str, name: str | None
    ) -> Change | None:
        limits = [minor for pair in ranges.values() for minor in pair if minor is not None]
        minors = range(_OLDEST, max(limits) + 1)
        here = [m for m in minors if self._module_exists(ranges, module, m)]
        if name is None:
            here = here if self._path(module) else []
        elif self._path(f"{module}.{name}"):
            here = [m for m in here if self._module_exists(ranges, f"{module}.{name}", m)]
        else:
            here = [m for m in here if name in self._names(module, m, frozenset())]
        if not here:
            return Change()
        added = f"3.{here[0]}" if here[0] > minors[0] else None
        removed = f"3.{here[-1] + 1}" if here[-1] < minors[-1] else None
        return Change(added, removed) if added or removed else None

    @staticmethod
    def _module_exists(ranges: dict[str, tuple[int, int | None]], module: str, minor: int) -> bool:
        parts = module.split(".")
        for size in range(1, len(parts) + 1):
            first, last = ranges.get(".".join(parts[:size]), (0, None))
            if minor < first or (last is not None and minor > last):
                return False
        return True

    def _names(self, module: str, minor: int, seen: frozenset[str]) -> set[str]:
        """Every name the module has on Python 3.*minor*, on any operating system."""
        if module in seen or len(seen) > 10:
            return set()
        tree = self._tree(module)
        if tree is None:
            raise IndexProblem(f"no usable record of {module}")
        found: set[str] = set()
        for node in _active(tree.body, minor):
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                if node.level == 0 and node.module:
                    found |= {
                        n
                        for n in self._names(node.module, minor, seen | {module})
                        if not n.startswith("_")
                    }
            else:
                found |= symbols.names_bound_by(node)
        return found

    def _tree(self, module: str) -> ast.Module | None:
        if module not in self._trees:
            path = self._path(module)
            source = self._newest().read(path) if path else None
            self._trees[module] = symbols.parse_module(source) if source else None
        return self._trees[module]

    def _path(self, module: str) -> str | None:
        base = _ROOT + module.replace(".", "/")
        names = self._newest().names()
        return next((p for p in (f"{base}/__init__.pyi", f"{base}.pyi") if p in names), None)


def _in_this_python(module: str, name: str | None) -> bool:
    """Does the source of the Python that runs lastgood have the name? Nothing is imported."""
    folder = Path(sysconfig.get_path("stdlib"))
    bases = [module.replace(".", "/")] + ([f"{module}.{name}".replace(".", "/")] if name else [])
    files = (f"{base}{ending}" for base in bases for ending in (".py", "/__init__.py"))
    here = LocalArchive(folder, frozenset(f for f in files if is_plain_file(folder / f)))
    return symbols.lookup(here, module, name) is Presence.PRESENT


def _active(body: Iterable[ast.stmt], minor: int) -> Iterable[ast.stmt]:
    """The statements that count for one Python version."""
    for node in body:
        if isinstance(node, ast.If):
            verdict = _holds(node.test, minor)
            if verdict is not False:
                yield from _active(node.body, minor)
            if verdict is not True:
                yield from _active(node.orelse, minor)
        else:
            yield node


def _holds(test: ast.expr, minor: int) -> bool | None:
    """Evaluate a ``sys.version_info`` test. None for anything else, such as the platform."""
    if isinstance(test, ast.BoolOp):
        parts = [_holds(value, minor) for value in test.values]
        decisive = isinstance(test.op, ast.Or)
        if decisive in parts:
            return decisive
        return None if None in parts else not decisive
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _holds(test.operand, minor)
        return None if inner is None else not inner
    if not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.left, ast.Attribute)
        and test.left.attr == "version_info"
        and isinstance(test.comparators[0], ast.Tuple)
    ):
        return None
    wanted = tuple(e.value for e in test.comparators[0].elts if isinstance(e, ast.Constant))
    if len(wanted) != 2 or not all(isinstance(part, int) for part in wanted):
        return None
    if isinstance(test.ops[0], ast.GtE):
        return (3, minor) >= wanted
    if isinstance(test.ops[0], ast.Lt):
        return (3, minor) < wanted
    return None
