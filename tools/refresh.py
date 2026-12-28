"""Learn which package provides which import name, by reading the most used packages.

Writes src/lastgood/import_names.json. A monthly GitHub workflow runs this and proposes
the difference as a pull request, so nobody keeps the list by hand:
    python tools/refresh.py [number of packages]
"""

from __future__ import annotations

import concurrent.futures as futures
import json
import sys
from collections.abc import Callable
from pathlib import Path

from packaging.utils import canonicalize_name

from lastgood.env import SHARED_NAMES
from lastgood.index import Client, IndexProblem, default_cache_dir
from lastgood.pyhistory import PythonHistory
from lastgood.symbols import EXTENSION_SUFFIXES

POPULAR = "https://hugovk.github.io/top-pypi-packages/top-pypi-packages.min.json"
TARGET = Path(__file__).parents[1] / "src" / "lastgood" / "import_names.json"
WORKERS = 12
DEPTH = 3
SOURCE_LIMIT = 3 * 1024 * 1024
CROWD = 4  # more packages than this sharing one name make it useless
# Folders that many packages ship by accident. They say nothing about the package.
ACCIDENTS = set(
    "app apps assets benchmark benchmarks bin build cli common conf config core data demo demos "
    "dist doc docs documentation etc example examples exceptions helpers include lib main "
    "mcp_server newsfragments notebooks samples "
    "resources script scripts server setup share src static templates test testing tests tool "
    "tools typings util utils version vendor workflows".split()
)


def provided(files: frozenset[str]) -> set[str]:
    """Import names in a wheel. Folders without __init__.py are shared, so look inside."""
    code = {f for f in files if f.endswith((".py", *EXTENSION_SUFFIXES))}
    found = set()
    for path in code:
        parts = path.split("/")
        for depth in range(1, min(len(parts), DEPTH) + 1):
            folder = "/".join(parts[:depth])
            is_file = depth == len(parts)
            if is_file or f"{folder}/__init__.py" in code:
                name = ".".join([*parts[: depth - 1], parts[depth - 1].partition(".")[0]])
                if all(p.isidentifier() for p in name.split(".")):
                    found.add(name)
                break
    return {
        n
        for n in found
        if n.partition(".")[0].lower() not in ACCIDENTS
        and not n.partition(".")[0].endswith("tests")
        and not any(part.startswith("_") for part in n.split("."))
    }


def read(client: Client, package: str) -> set[str] | None:
    try:
        project = client.project(package)
        versions = project.versions(None)
        file = project.best_file(versions[-1], None) if versions else None
        if file is None or not (file.is_wheel or 0 < (file.size or 0) < SOURCE_LIMIT):
            return None
        names = provided(client.archive(file).names())
        # A source archive also has setup files and tools, so trust one name only.
        return names if file.is_wheel else {n for n in names if canonicalize_name(n) == package}
    except IndexProblem:
        return None


def choose(
    packages: list[str], contents: list[set[str] | None], is_python: Callable[[str], bool]
) -> dict[str, str]:
    """Give every import name to the most used package that really has it.

    *packages* is ordered by popularity. A name that says nothing is left out.
    """
    read_ok = {p: names is not None for p, names in zip(packages, contents, strict=True)}
    owners: dict[str, list[str]] = {}
    for package, names in zip(packages, contents, strict=True):
        for name in names or ():
            owners.setdefault(name, []).append(package)
    chosen = {p.replace("-", "_"): p for p, ok in read_ok.items() if not ok}
    for name, candidates in owners.items():
        package, same = candidates[0], canonicalize_name(name)
        if same in candidates:
            package = same
        elif read_ok.get(same) is False:
            package = same  # pyspark has no wheel to read, and databricks-connect has a copy
        elif same in read_ok and package.startswith(f"{same}-"):
            package = same  # the files of fastmcp are in fastmcp-slim, which it requires
        elif len(candidates) > CROWD or name in SHARED_NAMES:
            continue  # databricks belongs to a family of packages
        if not is_python(name):
            chosen[name] = package
    return chosen


def main() -> int:
    amount = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    client = Client(cache_dir=default_cache_dir())
    rows = json.loads(client.fetch(POPULAR)[2])["rows"][:amount]
    packages = list(dict.fromkeys(canonicalize_name(row["project"]) for row in rows))
    contents = []
    with futures.ThreadPoolExecutor(WORKERS) as pool:
        for number, names in enumerate(pool.map(lambda p: read(client, p), packages), 1):
            contents.append(names)
            if number % 100 == 0:
                print(f"{number} read", file=sys.stderr, flush=True)
    unread = contents.count(None)
    if unread > len(packages) // 5:
        print(f"{unread} packages could not be read; the list was left alone.", file=sys.stderr)
        return 1
    learned = choose(packages, contents, PythonHistory(client).has_module)
    TARGET.write_text(json.dumps(learned, indent=0, sort_keys=True) + "\n", "utf-8")
    print(f"{len(learned)} names from {len(packages) - unread} packages", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
