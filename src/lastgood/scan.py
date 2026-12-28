"""Check every import in a project without running it."""

from __future__ import annotations

import ast
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from lastgood import stdlib, symbols
from lastgood.declared import declared_packages
from lastgood.diagnose import Diagnosis, Progress, Report
from lastgood.env import Environment, is_plain_file, own_part, provided_module
from lastgood.errors import Failure, is_reasonable
from lastgood.index import Client, IndexProblem
from lastgood.pyhistory import PythonHistory
from lastgood.symbols import Presence

MAX_FILES = 5000
MAX_EXPLAINED = 10
MAX_PACKAGES = 300
WORKERS = 6
SEARCHES = 4
_SKIPPED_FOLDERS = {"node_modules", "site-packages", "__pycache__", "build", "dist"}
_PROJECT_FILES = ("pyproject.toml", "setup.py", "setup.cfg", ".git")


@dataclass
class Problem:
    symbol: str
    places: list[str]
    summary: str
    report: Report | None = None  # None when Python itself is the cause


@dataclass
class Result:
    files: int = 0
    names: int = 0
    unclear: int = 0  # built at run time, or the index did not answer
    unknown: list[str] = field(default_factory=list)  # nothing shows which package it is
    skipped: int = 0  # packages over the limit
    stopped: bool = False  # there were more files than the limit
    problems: list[Problem] = field(default_factory=list)


def scan(
    paths: list[Path], env: Environment | None, client: Client, latest: bool, progress: Progress
) -> Result:
    result = Result()
    uses: dict[tuple[str, str | None], list[str]] = {}
    local: set[str] = set()
    for path in paths:
        local |= _local_names(_project_root(path))
        for file in _python_files(path):
            if result.files >= MAX_FILES:
                result.stopped = True
                break
            result.files += 1
            for module, name, line in _imports(file):
                if not is_reasonable(module):
                    continue
                uses.setdefault((module, name), []).append(f"{file}:{line}")
    wanted = [key for key in uses if key[0].partition(".")[0] not in local]
    result.names = len(wanted)

    declared = declared_packages(_dependency_files({_project_root(path) for path in paths}))
    checker = _Checker(env, client, latest, declared)
    groups: dict[str, list[tuple[str, str | None]]] = {}
    for key in wanted:
        groups.setdefault(own_part(provided_module(*key)), []).append(key)
    # Every group can cost a request, and a file can name any number of packages.
    result.skipped = max(0, len(groups) - MAX_PACKAGES)
    todo = list(groups.items())[:MAX_PACKAGES]
    verdicts: list[tuple[tuple[str, str | None], Presence | str | None]] = []
    with ThreadPoolExecutor(WORKERS) as pool:
        answers = pool.map(checker.verdicts, [keys for _, keys in todo])
        for (package, keys), found in zip(todo, answers, strict=True):
            progress(f"Checked {package}")
            verdicts += zip(keys, found, strict=True)
    unknown = set()
    for (module, name), verdict in verdicts:
        symbol = f"{module}.{name}" if name else module
        if isinstance(verdict, str):
            result.problems.append(Problem(symbol, uses[module, name], verdict))
        elif verdict is Presence.ABSENT:
            result.problems.append(Problem(symbol, uses[module, name], f"{symbol} is missing"))
        elif verdict is Presence.UNKNOWN:
            result.unclear += 1
        elif verdict is None:
            unknown.add(module.partition(".")[0])
    result.unknown = sorted(unknown)
    checker.explain(result.problems, progress)
    return result


class _Checker:
    def __init__(
        self,
        env: Environment | None,
        client: Client,
        latest: bool,
        declared: dict[str, SpecifierSet],
    ) -> None:
        self._env, self._client, self._latest, self._declared = env, client, latest, declared
        self._history = PythonHistory(client)
        self._guesses = 0

    def verdicts(self, keys: list[tuple[str, str | None]]) -> list[Presence | str | None]:
        """Answers for all names of one package."""
        with self._client.keeping():
            found = [self.verdict(key) for key in keys]
            # "import x" alone proves nothing, because every package called x has a module x.
            telling = [(k, f) for k, f in zip(keys, found, strict=True) if k[1] or "." in k[0]]
            if (
                telling
                and all(f is Presence.ABSENT for _, f in telling)
                and not self._right_package([k for k, _ in telling])
            ):
                return [None] * len(keys)
            return found

    def _right_package(self, keys: list[tuple[str, str | None]]) -> bool:
        """A guessed package without any of the names: did it ever have them?"""
        diagnosis = self._diagnosis(*keys[0])
        if not diagnosis.is_guess():
            return True
        top = keys[0][0].partition(".")[0]
        inner = {module for module, _ in keys if module != top}
        if any(self.verdict((module, None)) is Presence.PRESENT for module in inner):
            return True
        self._guesses += 1
        if self._guesses > MAX_EXPLAINED:
            return False
        try:
            return diagnosis.run().status != "never-existed"
        except IndexProblem:
            return False

    def verdict(self, key: tuple[str, str | None]) -> Presence | str | None:
        """A text explains a problem with Python itself. None: the package is not known."""
        module, name = key
        owners = self._env.owners(provided_module(module, name)) if self._env else []
        if not owners and (stdlib.is_stdlib(module) or self._history.has_module(module)):
            return self._python(module, name)
        if self._env and owners and not self._latest:
            found = Presence.ABSENT
            for item in owners:
                archive = self._env.archive(item)
                answer = symbols.lookup(archive, module, name) if archive else Presence.UNKNOWN
                if answer in (Presence.PRESENT, Presence.LIKELY):
                    return answer
                found = answer if answer is Presence.UNKNOWN else found
            return found
        try:
            return self._diagnosis(module, name).newest()
        except IndexProblem:
            return Presence.UNKNOWN

    def _python(self, module: str, name: str | None) -> Presence | str:
        symbol = f"{module}.{name}" if name else module
        removed = stdlib.removal(module, name)
        added = None if removed else stdlib.addition(module, name)
        if not removed and not added and (change := self._history.find(module, name)):
            if not change.added and not change.removed:
                return f"{symbol} is not in any Python from 3.9 on"
            removed = (change.removed, "") if change.removed else None
            added = (change.added, "") if change.added else None
        python = self._env.python if self._env else None
        if removed and (self._latest or (python and Version(python) >= Version(removed[0]))):
            return f"Python {removed[0]} removed {symbol}"
        if added and python and not self._latest and Version(python) < Version(added[0]):
            return f"{symbol} needs Python {added[0]} or newer, this is {python}"
        return Presence.PRESENT

    def _diagnosis(self, module: str, name: str | None) -> Diagnosis:
        failure = Failure("name" if name else "module", module, name, asked=True)
        return Diagnosis(
            failure,
            self._env,
            self._client,
            ignore_installed=self._latest,
            declared=self._declared,
        )

    def explain(self, problems: list[Problem], progress: Progress) -> None:
        """Search the history of each missing name, for the first few of them."""
        missing = [p for p in problems if p.summary.endswith(" is missing")]

        def search(problem: Problem) -> Report | None:
            module, _, name = problem.symbol.rpartition(".")
            try:
                return self._diagnosis(module, name).run()
            except IndexProblem:
                return None

        with ThreadPoolExecutor(SEARCHES) as pool:
            chosen = missing[:MAX_EXPLAINED]
            for problem, report in zip(chosen, pool.map(search, chosen), strict=True):
                progress(f"Searched for {problem.symbol}")
                problem.report = report


def _project_root(path: Path) -> Path:
    start = path.resolve() if path.is_dir() else path.resolve().parent
    for folder in [start, *start.parents][:6]:
        if any((folder / name).exists() for name in _PROJECT_FILES):
            return folder
    return start


def _walk(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """os.walk without environments, build output and links."""
    for folder, folders, files in os.walk(root):
        here = Path(folder)
        folders[:] = sorted(
            f
            for f in folders
            if not f.startswith(".")
            and f not in _SKIPPED_FOLDERS
            and not (here / f / "pyvenv.cfg").exists()
        )
        yield here, folders, sorted(f for f in files if f.endswith(".py"))


def _python_files(path: Path) -> Iterator[Path]:
    if not path.is_dir():
        yield path
        return
    for folder, _, files in _walk(path):
        yield from (folder / f for f in files if not (folder / f).is_symlink())


def _dependency_files(roots: set[Path]) -> Iterator[Path]:
    for root in sorted(roots):
        for count, (folder, _, _) in enumerate(_walk(root)):
            if count > MAX_FILES:
                break
            yield folder / "pyproject.toml"
            for pattern in ("*requirements*.txt", "requirements/*.txt"):
                yield from sorted(folder.glob(pattern))


def _local_names(root: Path) -> set[str]:
    """First names that belong to the project itself."""
    names = set()
    for count, (folder, _, files) in enumerate(_walk(root)):
        if files:
            names |= {Path(f).stem for f in files}
            names |= set(folder.relative_to(root).parts)
        if count > MAX_FILES:
            break
    return names


def _imports(file: Path) -> Iterator[tuple[str, str | None, int]]:
    try:
        source = file.read_bytes() if is_plain_file(file) else b""
    except OSError:
        return
    tree = symbols.parse_module(source)
    if tree is None:
        return
    # Inside try or if, the code already copes with a missing name.
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.If) or type(node).__name__ in ("Try", "TryStar"):
            continue
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                yield node.module, None if alias.name == "*" else alias.name, node.lineno
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, None, node.lineno
        stack.extend(ast.iter_child_nodes(node))
