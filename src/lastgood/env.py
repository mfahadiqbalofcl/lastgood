"""Read an installed environment from disk without running anything in it."""

from __future__ import annotations

import contextlib
import csv
import functools
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from importlib.metadata import Distribution
from pathlib import Path, PureWindowsPath

from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from lastgood.symbols import EXTENSION_SUFFIXES

_SITE = re.compile(r"^(?P<site>.*?[\\/](?:site|dist)-packages)(?:[\\/]|$)")
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
FILE_LIMIT = 20 * 1024 * 1024
_PYTHON_DIR = re.compile(r"python(\d+\.\d+)")

# Import names whose package has a different name. Used only when the package is
# not installed, so its own metadata cannot be asked.
ALIASES = {
    "_pytest": "pytest",
    "PIL": "pillow",
    "attr": "attrs",
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "dateutil": "python-dateutil",
    "dotenv": "python-dotenv",
    "git": "gitpython",
    "google.protobuf": "protobuf",
    "jose": "python-jose",
    "jwt": "pyjwt",
    "magic": "python-magic",
    "opentelemetry": "opentelemetry-api",
    "opentelemetry.sdk": "opentelemetry-sdk",
    "pdfminer": "pdfminer.six",
    "pkg_resources": "setuptools",
    "serial": "pyserial",
    "skimage": "scikit-image",
    "sklearn": "scikit-learn",
    "yaml": "pyyaml",
    "zmq": "pyzmq",
}

# Many separate packages share these first names: google.adk comes from google-adk.
SHARED_NAMES = {
    "azure",
    "azure.ai",
    "azure.mgmt",
    "azure.monitor",
    "azure.storage",
    "backports",
    "google",
    "google.ads",
    "google.ai",
    "google.analytics",
    "google.api",
    "google.cloud",
    "jaraco",
    "nvidia",
    "sphinxcontrib",
    "zope",
}


@dataclass(frozen=True)
class Installed:
    name: str
    version: str
    requires: tuple[str, ...]
    files: frozenset[str]
    from_index: bool  # False for editable, local path and version control installs
    root: Path


class LocalArchive:
    """The files of an installed distribution, with the same interface as a release."""

    def __init__(self, site: Path, files: frozenset[str]) -> None:
        self._site, self._files = site, files

    def names(self) -> frozenset[str]:
        return self._files

    def read(self, name: str) -> bytes | None:
        path = self._site / name
        try:
            # Installers may link to their cache. A link to a file with another name, such as
            # a file with passwords, did not come from an installer.
            if not is_plain_file(path) or path.resolve().name != path.name:
                return None
            return path.read_bytes()
        except OSError:
            return None

    def sources(self, top: str) -> Iterator[tuple[str, bytes]] | None:
        return (
            (name, data)
            for name in sorted(self._files)
            if name.startswith(top) and name.endswith(".py") and (data := self.read(name))
        )


def _is_network_path(path: str) -> bool:
    # Windows accepts any mix of slashes, and \\?\ and \??\ in front of a server name.
    return path.replace("/", "\\").startswith(("\\\\", "\\??\\"))


def _recorded_files(dist: Distribution, folder: Path) -> Iterator[str]:
    """Files of a distribution, relative to site-packages.

    Distribution.files is not used: it looks at every path on the disk, also at "/etc/x"
    or a network path that a hostile project put in the record of its environment.
    """
    record, installed = dist.read_text("RECORD"), dist.read_text("installed-files.txt")
    if record:
        listed = [row[0] for row in csv.reader(record.splitlines()) if row]
    elif installed:
        listed = [posixpath.normpath(f"{folder.name}/{f}") for f in installed.splitlines()]
    else:
        listed = (dist.read_text("SOURCES.txt") or "").splitlines()
    for name in listed:
        path = PureWindowsPath(name)  # also understands forward slashes
        if not name or path.anchor or ".." in path.parts:
            continue
        # SOURCES.txt also lists files that were never installed, such as setup.py.
        if record or installed or (folder.parent / path).exists():
            yield path.as_posix()


def _is_folder(path: Path) -> bool:
    try:
        return path.is_dir()
    except (OSError, ValueError):  # paths from a log can be too long or contain anything
        return False


def is_plain_file(path: Path) -> bool:
    """False for devices, pipes and huge files, which could block or fill the memory."""
    try:
        status = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(status.st_mode) and status.st_size <= FILE_LIMIT


def split_site(path: str) -> tuple[str, str] | None:
    """Split a traceback path into (site-packages directory, path below it)."""
    match = _SITE.match(path)
    if not match:
        return None
    site = match["site"]
    return site, path[len(site) + 1 :].replace("\\", "/")


class Environment:
    def __init__(self, sites: list[Path], python: str | None) -> None:
        self.sites = sites
        self.python = python

    @classmethod
    def locate(cls, paths: tuple[str, ...], python: str | None = None) -> Environment | None:
        """Find the environment that failed: from its traceback, else the active one."""
        if python:
            return cls._ask(python)
        # Opening a network path from a log would make Windows log in to that server.
        nearby = [p for p in paths if not _is_network_path(p)]
        found = [Path(split[0]) for p in nearby if (split := split_site(p))]
        existing = [site for site in dict.fromkeys(found) if _is_folder(site)]
        if existing:
            return cls(existing, _python_version(existing[0]))
        if found:
            # The error comes from another machine. Its Python version is still useful.
            match = _PYTHON_DIR.search(str(found[0]))
            return cls([], match[1] if match else None)
        if virtual := os.environ.get("VIRTUAL_ENV"):
            roots = [Path(virtual)]
        else:
            roots = [Path.cwd() / ".venv", Path.cwd() / "venv"]
        for root in roots:
            # Read, not run: a downloaded project can contain a .venv with any program in it.
            sites = [*root.glob("lib/python3*/site-packages"), *root.glob("Lib/site-packages")]
            if (root / "pyvenv.cfg").is_file() and sites:
                return cls(sites[:1], _python_version(sites[0]))
        active = _python_on_path()
        return cls._ask(active) if active else None

    @classmethod
    def _ask(cls, python: str) -> Environment:
        code = "import sys,json;print(json.dumps([sys.path,sys.version.split()[0]]))"
        try:
            # -I ignores PYTHON* variables, the user site and the current directory.
            done = subprocess.run(  # noqa: S603
                [python, "-I", "-c", code], capture_output=True, text=True, timeout=20, check=True
            )
            path, version = json.loads(done.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            raise EnvironmentProblem(f"could not read the Python at {python}: {error}") from error
        sites = [Path(p) for p in path if p.endswith(("site-packages", "dist-packages"))]
        return cls([s for s in sites if s.is_dir()], version.rstrip("+"))

    @cached_property
    def installed(self) -> dict[str, Installed]:
        result: dict[str, Installed] = {}
        folders = [
            folder
            for site in self.sites
            for pattern in ("*.dist-info", "*.egg-info")
            for folder in sorted(site.glob(pattern))
        ]
        for folder in folders:
            # One damaged package must not hide all the others. The errors differ by version.
            with contextlib.suppress(Exception):
                if not all(is_plain_file(f) for f in folder.iterdir() if not f.is_dir()):
                    continue
                dist = Distribution.at(folder)
                item = Installed(
                    name=dist.metadata.get("Name", ""),
                    version=str(
                        Version(dist.metadata.get("Version", ""))
                    ),  # this text ends up in commands
                    requires=tuple(dist.requires or ()),
                    files=frozenset(_recorded_files(dist, folder)),
                    from_index=not dist.read_text("direct_url.json"),
                    root=Path(str(dist.locate_file(""))),
                )
                if _NAME.fullmatch(item.name):
                    result.setdefault(canonicalize_name(item.name), item)
        return result

    def owners(self, module: str) -> list[Installed]:
        """Installed packages that provide *module*, or its closest existing parent.

        A parent proves nothing when many packages share it: google-auth does not own google.genai.
        """
        parts = module.split(".")
        shared = parts[0] in SHARED_NAMES
        smallest = own_part(module).count(".") + 1
        while parts:
            base = "/".join(parts)
            if len(parts) < smallest:
                break
            exact = (f"{base}.py", f"{base}/__init__.py")
            items = self.installed.values()
            found = [i for i in items if any(e in i.files for e in exact)] or [
                i
                for i in items
                if any(
                    f.startswith(f"{base}/")
                    or (f.startswith(f"{base}.") and f.endswith(EXTENSION_SUFFIXES))
                    for f in i.files
                )
            ]
            if found:
                return found
            if shared and _known_name(".".join(parts)):
                break
            parts.pop()
        return []

    def owner_of_file(self, relative: str) -> Installed | None:
        return next((i for i in self.installed.values() if relative in i.files), None)

    def archive(self, item: Installed) -> LocalArchive | None:
        return LocalArchive(item.root, item.files) if item.files else None

    def conflicts(self, package: str, version: str) -> list[str]:
        """Installed packages whose requirements reject *package* at *version*."""
        key = canonicalize_name(package)
        out = []
        for item in self.installed.values():
            for text in item.requires:
                requirement = parse_requirement(text, self.python)
                if requirement is None or canonicalize_name(requirement.name) != key:
                    continue
                if not requirement.specifier.contains(version, prereleases=True):
                    out.append(f"{item.name} {item.version} needs {key}{requirement.specifier}")
        return sorted(set(out))


@functools.cache
def learned_names() -> dict[str, str]:
    """Import name to package, read from the most used packages by tools/refresh.py."""
    path = Path(__file__).with_name("import_names.json")
    names: dict[str, str] = json.loads(path.read_text("utf-8"))
    return names


def _known_name(module: str) -> str | None:
    return ALIASES.get(module) or learned_names().get(module)


def alias(module: str) -> str | None:
    """The known package name for a module, using its most specific parent."""
    parts = module.split(".")
    while parts:
        if found := _known_name(".".join(parts)):
            return canonicalize_name(found)
        parts.pop()
    return None


def own_part(module: str) -> str:
    """The part of the name that belongs to one package: google.cloud.storage, or requests."""
    parts = module.split(".")
    size = 1
    while size < len(parts) and ".".join(parts[:size]) in SHARED_NAMES:
        size += 1
    return ".".join(parts[:size])


def provided_module(module: str, name: str | None) -> str:
    """What a package has to bring: google.genai for "from google import genai"."""
    return f"{module}.{name}" if name and module in SHARED_NAMES else module


class EnvironmentProblem(Exception):
    """The Python the user pointed at cannot be read."""


def parse_requirement(text: str, python: str | None) -> Requirement | None:
    """Parse a requirement, or None when it is invalid, optional or for another platform."""
    try:
        requirement = Requirement(text)
    except InvalidRequirement:
        return None
    if requirement.marker:
        env: dict[str, str] = {**default_environment(), "extra": ""}  # type: ignore[dict-item]
        if python:
            env["python_version"] = ".".join(python.split(".")[:2])
            env["python_full_version"] = python
        if not requirement.marker.evaluate(env):
            return None
    return requirement


def _python_version(site: Path) -> str | None:
    for parent in list(site.parents)[:4]:
        config = parent / "pyvenv.cfg"
        if is_plain_file(config):
            text = config.read_text("utf-8", "replace")
            match = re.search(r"^version(?:_info)?\s*=\s*(\d+\.\d+(?:\.\d+)?)", text, re.M)
            if match:
                return match[1]
    match = _PYTHON_DIR.search(str(site)) or re.search(r"Python(\d)(\d+)", str(site))
    if not match:
        return None
    return match[1] if match.lastindex == 1 else f"{match[1]}.{match[2]}"


def _python_on_path() -> str | None:
    """The user's Python, skipping the private one that uvx or pipx runs us in."""
    names = ("python.exe",) if os.name == "nt" else ("python", "python3")
    own = Path(sys.prefix) / ("Scripts" if os.name == "nt" else "bin")
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        # A relative entry could pick up a program from the current folder.
        if not Path(entry).is_absolute() or Path(entry) == own:
            continue
        for name in names:
            if (Path(entry) / name).is_file():
                return str(Path(entry) / name)
    return None
