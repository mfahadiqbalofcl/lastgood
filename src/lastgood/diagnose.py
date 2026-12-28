"""Work out why an import failed and which install command fixes it."""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from lastgood import stdlib, symbols
from lastgood.commands import install_command
from lastgood.env import (
    Environment,
    Installed,
    alias,
    own_part,
    parse_requirement,
    provided_module,
    split_site,
)
from lastgood.errors import Failure
from lastgood.index import Client, IndexProblem, NotFound, Project, ReleaseFile, RemoteArchive
from lastgood.pyhistory import PythonHistory
from lastgood.search import Boundary, Prober, nearest
from lastgood.symbols import Presence

ANALYSIS = "12"  # raise when symbols.py changes its answers, so old cache entries are ignored
MAX_CANDIDATES = 4
MAX_PARTS = 6
_STDLIB_DIR = re.compile(r"[\\/]lib[\\/]python3\.\d+[\\/]|[\\/]Python3\d+[\\/]Lib[\\/]", re.I)

_WHATS_NEW = "https://docs.python.org/3/whatsnew/{}.html"

Progress = Callable[[str], None]


@dataclass
class Fix:
    kind: str  # "upgrade-importer", "pin", "upgrade", "install", "reinstall" or "edit"
    reason: str
    command: str | None = None
    conflicts: list[str] = field(default_factory=list)


@dataclass
class Report:
    failure: Failure
    status: str
    package: str | None = None
    installed: str | None = None
    assumed: bool = False  # True when *installed* is the newest release, not a known fact
    last_good: str | None = None
    first_bad: str | None = None
    first_bad_date: str | None = None
    added_in: str | None = None
    importer: str | None = None
    importer_version: str | None = None
    importer_fixed_in: str | None = None
    moved_to: list[str] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    checked: int = 0
    releases: int = 0

    @property
    def solved(self) -> bool:
        return bool(self.fixes)


class Diagnosis:
    def __init__(
        self,
        failure: Failure,
        env: Environment | None,
        client: Client,
        package: str | None = None,
        installed: str | None = None,
        progress: Progress = lambda message: None,
        ignore_installed: bool = False,  # ask about the newest release instead
        declared: Mapping[str, SpecifierSet] | None = None,  # what the project says it needs
    ) -> None:
        self.failure = failure
        self.provided = provided_module(failure.module, failure.name)
        self.env = env
        self.client = client
        self.package = package
        self.forced_version = installed
        self.ignore_installed = ignore_installed
        self.declared = declared or {}
        self.progress = progress
        self.python = env.python if env else None
        self.guessed = False
        self.chosen = False  # by popularity, for a name that says something else
        self.answers: dict[str, str] = {}
        self.history = PythonHistory(client)

    def run(self) -> Report:
        if not self.package:
            report = self._own_code() or self._standard_library()
            if report:
                return report
        candidates = self._candidates()
        if not candidates:
            return self._not_installed()
        if self.ignore_installed:
            candidates = [(name, None) for name, _ in candidates]
        report = self._search(candidates)
        if report.fixes and not self.client.is_default:
            report.notes.append(
                f"Releases were read from {self.client.host}. Install from that index too: the "
                "same name on another index can be a different package."
            )
        return report

    def is_guess(self) -> bool:
        """Is the package name only the name in the import, with nothing to confirm it?"""
        self._candidates()
        return self.guessed

    def newest(self) -> Presence | None:
        """Does the newest release have the name? None when the package is not known."""
        answer = None
        for name, _ in self._candidates()[:MAX_CANDIDATES]:
            try:
                project = self.client.project(name)
            except NotFound:
                continue
            versions = project.versions(self.python)
            if not versions:
                continue
            found = self._check(project, self._newest_allowed(name, versions))
            if found is not Presence.ABSENT:
                return found
            # An unrelated package can have the same name as a folder in the project.
            if not self.guessed or self._provides_top(project, versions[-1]) is Presence.PRESENT:
                answer = found
        return answer

    def _search(self, candidates: list[tuple[str, Installed | None]]) -> Report:
        reports = []
        problems = []
        for name, item in candidates[:MAX_CANDIDATES]:
            try:
                report = self._search_package(name, item)
            except NotFound:
                problems.append(f"{name} is not on this package index.")
                continue
            reports.append(report)
            if report.solved or report.status in ("present", "circular"):
                return report
        if reports:
            return reports[0]
        if self.guessed:
            problems.append("If you know which package provides it, add --package NAME.")
        return Report(self.failure, "undetermined", package=candidates[0][0], notes=problems)

    # -- Cases that no release of a dependency can explain --------------------

    def _own_code(self) -> Report | None:
        failure = self.failure
        path = failure.module_file
        if not path or split_site(path) or path.startswith("<"):
            return None
        in_stdlib = bool(_STDLIB_DIR.search(path))
        if stdlib.is_stdlib(failure.module):
            if in_stdlib:
                return None
            return Report(
                failure,
                "shadowed",
                notes=[
                    f"{path} has the same name as the standard library module "
                    f"{failure.module!r}, so Python imports your file instead.",
                    "Rename that file, then delete any __pycache__ folder next to it.",
                ],
            )
        if failure.circular:
            return self._circular()
        return Report(
            failure,
            "local",
            notes=[
                f"Python loaded it from {path}, which is outside site-packages. That is your own "
                "code or a copy bundled with an application, so there are no releases to compare."
            ],
        )

    def _circular(self) -> Report:
        return Report(
            self.failure,
            "circular",
            notes=[
                f"{self.failure.module} was still loading when {self.failure.name!r} was needed, "
                "so two modules import each other.",
                "Move one of the imports inside the function that uses it, or move the shared "
                "code to a third module.",
            ],
        )

    def _standard_library(self) -> Report | None:
        failure = self.failure
        if self.env and self.env.owners(self.provided):
            return None  # a package from the index, or a backport of a standard module
        # The Python running this may be older or newer than the one that has the module.
        if not stdlib.is_stdlib(failure.module) and (
            alias(self.provided) or not self.history.has_module(failure.module)
        ):
            return None
        removed = stdlib.removal(failure.module, failure.name)
        added = None if removed else stdlib.addition(failure.module, failure.name)
        change = None
        if not removed and not added:
            self.progress("Reading the history of Python")
            change = self.history.find(failure.module, failure.name)
        if change and change.removed:
            removed = change.removed, f"see {_WHATS_NEW.format(change.removed)}"
        elif change and change.added:
            added = change.added, "look for a backport on the package index, or do without it"
        status = "python-removed" if removed else "python-too-old" if added else "stdlib"
        report = Report(failure, status)
        if removed:
            version, advice = removed
            report.first_bad = version
            minor = int(version.partition(".")[2])
            report.notes.append(f"What to do in code: {advice}.")
            report.notes.append(f"Python 3.{minor - 1} is the last version that has it.")
        elif added:
            version, advice = added
            report.added_in = version
            shown = re.search(r"python(3\.\d+)", failure.module_file or "")  # the one that failed
            python = shown[1] if shown else self.python
            origin = "This is" if failure.asked else "The error came from"
            using = f" {origin} Python {python}." if python else ""
            if python and Version(python) >= Version(version):
                using = f" Python {python} has it, so another Python ran this code."
            report.notes.append(f"Use Python {version} or newer.{using}")
            report.notes.append(f"To stay on this Python: {advice}.")
        elif failure.kind == "module":
            report.notes.append(
                f"{failure.module} is part of Python itself. This Python was probably built or "
                "packaged without it."
            )
        else:
            report.notes.append(
                f"{failure.module} is part of Python itself, so the Python version "
                f"and the operating system decide whether {failure.name!r} exists."
            )
            if change:
                report.status = "never-existed"
                report.notes.append(
                    f"No Python from 3.9 on is known to have {failure.name!r} there. Check the "
                    "spelling, and check the docs if an AI assistant wrote the import."
                )
        self._check_importer(report, provider=None)
        return report

    def _not_installed(self) -> Report:
        return Report(
            self.failure,
            "not-installed",
            notes=[
                f"No installed package provides {self._top()!r}.",
                "Package names are not guessed here, because lookalike names are used in attacks. "
                "If you know the package, run again with --package NAME.",
            ],
        )

    # -- Choosing the package --------------------------------------------------

    def _candidates(self) -> list[tuple[str, Installed | None]]:
        module = self.provided
        installed = self.env.installed if self.env else {}
        if self.package:
            key = canonicalize_name(self.package)
            return [(key, installed.get(key))]
        owners = self.env.owners(module) if self.env else []
        if owners:
            return [(canonicalize_name(o.name), o) for o in owners]
        name = canonicalize_name(self._top().replace(".", "-"))
        if known := alias(module):
            self.chosen = known != name and known not in self.declared
            return [(known, installed.get(known))]
        if needed := self._declared_provider(name):
            return [(needed, installed.get(needed))]
        if self.failure.kind == "module" and (
            not self.failure.asked or (self.env and self.env.sites)
        ):
            return []  # nothing shows what this name belongs to, so do not guess
        self.guessed = True
        return [(name, None)]

    def _top(self) -> str:
        return own_part(self.provided)

    def _declared_provider(self, name: str) -> str | None:
        """The package the project itself asks for: lightrag comes from lightrag-hku."""
        words = set(name.split("-"))
        similar = [
            d
            for d in self.declared
            if words <= set(d.split("-")) or d in (f"py{name}", f"{name}py")
        ]
        for package in sorted(similar, key=lambda d: (d != name, d))[:MAX_CANDIDATES]:
            try:
                project = self.client.project(package)
            except IndexProblem:
                continue
            versions = project.versions(self.python)
            if versions and self._provides_top(project, versions[-1]) is Presence.PRESENT:
                return package
        return None

    def _provides_top(self, project: Project, version: Version) -> Presence:
        top = self._top().replace(".", "/")
        return self._has_files(project, version, (f"{top}/", f"{top}."))  # also yara.abi3.so

    def _newest_allowed(self, name: str, versions: list[Version]) -> Version:
        """The newest release, within the limits of the project unless it asks about an upgrade."""
        limits = self.declared.get(name)
        if limits is None or self.ignore_installed:
            return versions[-1]
        allowed = [v for v in versions if limits.contains(v, prereleases=True)]
        return (allowed or versions)[-1]

    # -- Searching releases ------------------------------------------------------

    def _key(self, file: ReleaseFile, *question: str) -> str:
        # The index is part of the key, so one index cannot answer for another.
        return "|".join((ANALYSIS, self.client.index_url, file.digest, *question))

    def _check(self, project: Project, version: Version) -> Presence:
        file = project.best_file(version, self.python)
        if file is None:
            return Presence.UNKNOWN
        key = self._key(file, self.failure.module, self.failure.name or "")
        known = self.answers.get(key) or self.client.cached("answers", key)
        if known in [presence.value for presence in Presence]:
            return Presence(known)
        self.progress(f"Reading {project.name} {version}")
        try:
            archive = self.client.archive(file)
            answer = symbols.lookup(archive, self.failure.module, self.failure.name)
            if answer is Presence.ABSENT and symbols.may_live_elsewhere(
                archive, self.failure.module
            ):
                answer = self._check_parts(project.name, archive)
        except IndexProblem:
            return Presence.UNKNOWN
        self.answers[key] = answer.value
        if answer is not Presence.UNKNOWN:
            self.client.store("answers", key, answer.value)
        return answer

    def _check_parts(self, name: str, archive: RemoteArchive, depth: int = 2) -> Presence:
        """Look in the packages that a release is split into.

        fastmcp 3.3 is empty and installs fastmcp-slim, which has the code. A part is
        pinned to one exact version, or its name starts with the name of the package.
        """
        answer = Presence.ABSENT
        for requirement in self._parts(name, archive):
            part = self.client.project(requirement.name)
            versions = [v for v in part.versions(self.python, True) if v in requirement.specifier]
            stable = [v for v in versions if not v.is_prerelease]
            file = part.best_file((stable or versions)[-1], self.python) if versions else None
            if file is None:
                answer = Presence.UNKNOWN
                continue
            inside = self.client.archive(file)
            found = symbols.lookup(inside, self.failure.module, self.failure.name)
            if found is Presence.ABSENT and depth > 1:
                found = self._check_parts(part.name, inside, depth - 1)
            if found in (Presence.PRESENT, Presence.LIKELY):
                return found
            if found is Presence.UNKNOWN:
                answer = found
        return answer

    def _parts(self, name: str, archive: RemoteArchive) -> list[Requirement]:
        metadata = next((n for n in archive.names() if n.endswith(".dist-info/METADATA")), None)
        text = (archive.read(metadata) or b"").decode("utf-8", "replace") if metadata else ""
        found = []
        for line in text.partition("\n\n")[0].splitlines():
            field_name, _, value = line.partition(":")
            if field_name.lower() != "requires-dist":
                continue
            requirement = parse_requirement(value.strip(), self.python)
            if requirement and (
                canonicalize_name(requirement.name).startswith(f"{name}-")
                or [s.operator for s in requirement.specifier] == ["=="]
            ):
                found.append(requirement)
        return found[:MAX_PARTS]

    def _search_package(self, name: str, item: Installed | None) -> Report:
        failure = self.failure
        report = Report(failure, "undetermined", package=name)
        if item and not item.from_index and not self.package:
            report.installed = item.version
            report.status = "local"
            report.notes.append(
                f"{name} was installed from a local path or repository, not from the index."
            )
            return report

        self.progress(f"Listing releases of {name}")
        project = self.client.project(name)
        current = self._current_version(item)
        versions = project.versions(self.python, bool(current and current.is_prerelease))
        report.releases = len(versions)
        if not versions:
            report.notes.append(f"No release of {name} supports Python {self.python}.")
            return report
        if current is None:
            current, report.assumed = self._newest_allowed(name, versions), True
        report.installed = str(current)
        if self.guessed:
            report.notes.append(
                f"The package name {name!r} was taken from the import. "
                "If that is wrong, ask again with --package NAME."
            )

        if self.chosen:
            report.notes.append(
                f"{name} is the most used package with a module called {failure.module}. "
                "If you use another one, ask again with --package NAME."
            )

        here = self._check(project, current) if current in project.files else Presence.UNKNOWN
        # The crash proves the name is missing here. If a hint says otherwise, hints
        # are worthless for this package and only firm evidence counts.
        trust_hints = here is not Presence.LIKELY or report.assumed

        def check(version: Version) -> Presence:
            answer = self._check(project, version)
            if answer is Presence.LIKELY:
                return Presence.PRESENT if trust_hints else Presence.UNKNOWN
            return answer

        prober: Prober[Version] = Prober(check)
        here = prober.one(current)
        if (
            here is Presence.PRESENT
            and failure.kind == "attribute"
            and self._is_submodule(project, current)
        ):
            # No release loads it by itself, so another version would not help.
            report.checked = len(prober.answers)
            return self._submodule(report)
        if here is Presence.PRESENT and report.assumed and not (failure.circular or failure.asked):
            # The version that failed is not known, so say which ones are too old.
            self._since(report, project, prober, versions)
        if here is Presence.PRESENT:
            report.checked = len(prober.answers)
            return self._present(report, item)
        if here is Presence.UNKNOWN and failure.asked and current in project.files:
            # Without a crash nothing says that the name is missing.
            report.checked = 1
            report.notes.append(
                f"{name} {current} could not be read well enough to tell. Compiled modules and "
                "names built at run time cause this."
            )
            return report

        older = [v for v in reversed(versions) if v < current]
        newer = [v for v in versions if v > current]
        near = current if here is Presence.ABSENT else None
        removed = nearest(prober, older, Presence.PRESENT, near)
        added = None
        if removed is None:
            added = nearest(prober, newer, Presence.PRESENT)
        elif newer and self._check(project, newer[-1]) is Presence.PRESENT:
            # Removed and brought back. A hint is not enough here: new releases often
            # keep an old name only to say that it is gone.
            firm: Prober[Version] = Prober(lambda version: self._check(project, version))
            added = nearest(firm, newer, Presence.PRESENT)
            prober.answers.update(firm.answers)
        report.checked = len(prober.answers)

        if removed or added:
            self._explain(report, project, removed, added)
        elif (unread := list(prober.answers.values()).count(Presence.UNKNOWN)) * 4 > report.checked:
            report.notes.append(
                f"{unread} of the {report.checked} releases checked could not be read well enough "
                "to tell. Compiled modules and names built at run time cause this."
            )
        else:
            report.status = "never-existed"
            report.notes.append(
                f"None of the {report.checked} releases checked has it. Check the spelling, and "
                "check the docs if an AI assistant wrote the import."
            )
        self._check_importer(report, provider=name)
        self._find_new_home(report, project, current, item)
        return report

    def _current_version(self, item: Installed | None) -> Version | None:
        text = self.forced_version or (item.version if item else None)
        if text is None:
            return None
        try:
            return Version(text)
        except InvalidVersion:
            return None

    def _explain(
        self,
        report: Report,
        project: Project,
        removed: Boundary[Version] | None,
        added: Boundary[Version] | None,
    ) -> None:
        name = project.name
        if added:
            report.status = "added-later"
            report.added_in = str(added.match)
            report.fixes.append(
                self._fix("upgrade", project, added.match, f"{name}>={added.match}",
                          f"{name} {added.match} has it.")
            )  # fmt: skip
        if removed and not removed.other and not project.has_wheel(removed.match, self.python):
            # Too old to install and not proven to be the last one: useless advice.
            report.status = "removed"
            report.last_good = str(removed.match)
            report.notes.append(
                f"{removed.match} is the newest release that surely has it, but it has no wheel "
                f"for Python {self.python}. Releases in between build their names at run time."
            )
        elif removed:
            report.status = "removed"
            report.last_good = str(removed.match)
            if removed.other:
                report.first_bad = str(removed.other)
                report.first_bad_date = project.released(removed.other)
            else:
                report.notes.append(
                    f"Releases just after {removed.match} could not be read well enough, so a "
                    "slightly newer one may work too."
                )
            bound = f"<{removed.other}" if removed.other else f"<={removed.match}"
            report.fixes.append(
                self._fix("pin", project, removed.match, f"{name}{bound}",
                          f"{name} {removed.match} is the last release that has it.")
            )  # fmt: skip

    def _fix(
        self, kind: str, project: Project, version: Version, requirement: str, reason: str
    ) -> Fix:
        if not project.has_wheel(version, self.python):
            reason += f" It has no ready-made wheel for Python {self.python}, so it must be built."
        return Fix(
            kind,
            reason,
            install_command(requirement, self.env, self.failure),
            self.env.conflicts(project.name, str(version)) if self.env else [],
        )

    def _since(
        self, report: Report, project: Project, prober: Prober[Version], versions: list[Version]
    ) -> None:
        """Find the first release of the unbroken run that leads to the newest one."""
        gone = nearest(prober, versions[-2::-1], Presence.ABSENT, versions[-1])
        if gone and gone.other:
            report.added_in = str(gone.other)
            report.fixes.append(
                self._fix("upgrade", project, gone.other, f"{project.name}>={gone.other}",
                          f"{project.name} {gone.match} does not have it, {gone.other} does.")
            )  # fmt: skip

    def _is_submodule(self, project: Project, version: Version) -> bool:
        file = project.best_file(version, self.python)
        if file is None or not self.failure.name:
            return False
        try:
            return symbols.is_unimported_submodule(
                self.client.archive(file), self.failure.module, self.failure.name
            )
        except IndexProblem:
            return False

    def _submodule(self, report: Report) -> Report:
        """``import a`` does not load ``a.b``, so ``a.b`` can fail while a/b.py exists."""
        report.status = "submodule"
        report.notes.append(
            f"{self.failure.symbol} is a module of its own. Python only loads it when "
            "something imports it by its full name."
        )
        self._check_importer(report, provider=report.package)
        if not report.importer:
            report.fixes.append(
                Fix("edit", "Add this import next to the existing one.",
                    f"import {self.failure.symbol}")
            )  # fmt: skip
        return report

    def _present(self, report: Report, item: Installed | None) -> Report:
        failure, name = self.failure, report.package
        if failure.circular:
            circular = self._circular()
            circular.package, circular.installed = name, report.installed
            circular.checked, circular.releases = report.checked, report.releases
            return circular
        report.status = "present"
        if failure.asked:
            if report.added_in:
                report.notes.append(f"{name} has had it since {report.added_in}.")
            report.fixes.clear()
            return report
        if report.assumed:
            if report.added_in:
                report.status = "added-later"
                report.notes.append(
                    "The version installed where this failed is unknown. It is probably older. "
                    "Add --installed VERSION to be sure."
                )
            else:
                report.notes.append(
                    "Every release checked has it, so the version is probably not the problem."
                )
            return report
        report.notes.append(
            f"{name} {report.installed} as published does have it, so the version is not the "
            "problem. Usual causes: files left over from another version, a notebook or server "
            "that was not restarted after an upgrade, or a different Python than you expect."
        )
        if item:
            report.fixes.append(
                Fix(
                    "reinstall",
                    "Replaces any leftover files. Restart running notebooks and servers first.",
                    install_command(f"{name}=={report.installed}", self.env, failure, force=True),
                )
            )
        return report

    # -- The package that does the importing ---------------------------------------

    def _check_importer(self, report: Report, provider: str | None) -> None:
        """See whether a newer release of the importing package already copes."""
        frame = self.failure.importer
        split = split_site(frame.file) if frame else None
        if not split:
            return
        relative = split[1]
        item = self.env.owner_of_file(relative) if self.env else None
        guess = relative.partition("/")[0].removesuffix(".py")
        name = canonicalize_name(item.name if item else alias(guess) or guess)
        report.importer = name
        if item is None:
            report.notes.append(f"The package name {name!r} was taken from a path in the error.")
        report.importer_version = item.version if item else None
        if name == provider:
            if report.status == "never-existed" and item:
                report.fixes.append(
                    Fix(
                        "reinstall",
                        f"{name} fails to import from itself, so its files are probably mixed.",
                        install_command(f"{name}=={item.version}", self.env, self.failure, True),
                    )
                )
            return
        if item and not item.from_index:
            return
        try:
            project = self.client.project(name)
            found = self._importer_fixed_in(project, item, relative, report)
        except IndexProblem:
            return
        if found is None:
            return
        fixed, limit = found
        report.importer_fixed_in = str(fixed)
        if self.failure.isolated_build:
            # The installer already picks the newest release the build allows.
            report.notes.append(
                f"{name} {fixed} no longer needs it, but the project being built asks for an older "
                f"{name}. Try a newer release of that project, or an older Python."
            )
            return
        keeps = f", so you can keep {provider} {report.installed}" if provider else ""
        fix = self._fix("upgrade-importer", project, fixed, f"{name}>={fixed}{limit}",
                        f"{name} {fixed} no longer needs it{keeps}.")  # fmt: skip
        report.fixes.insert(0, fix)

    def _importer_fixed_in(
        self, project: Project, item: Installed | None, relative: str, report: Report
    ) -> tuple[Version, str] | None:
        """The first release that copes, and an upper limit if later ones drop the module."""
        versions = project.versions(self.python)
        if not versions:
            return None
        if item:
            try:
                current = Version(item.version)
            except InvalidVersion:
                return None
            versions = [v for v in versions if v > current]
            if not versions:
                report.notes.append(f"{project.name} {item.version} is already the newest release.")
                return None
        top = relative.partition("/")[0] + ("/" if "/" in relative else "")
        limit = ""
        if self._has_files(project, versions[-1], top) is Presence.ABSENT:
            # setuptools 82 dropped pkg_resources, for example.
            kept = nearest(
                Prober(lambda v: self._has_files(project, v, top)),
                versions[-2::-1],
                Presence.PRESENT,
                versions[-1],
            )
            if kept is None or kept.other is None:
                return None
            limit = f",<{kept.other}"
            versions = versions[: versions.index(kept.match) + 1]
        prober: Prober[Version] = Prober(lambda v: self._still_broken(project, v, top))
        if prober.one(versions[-1]) is not Presence.ABSENT:
            if prober.answers[versions[-1]] is Presence.PRESENT:
                report.notes.append(
                    f"The newest {project.name}, {versions[-1]}, still needs the missing name."
                )
            return None
        if item is None:
            # The installed version is unknown, so find the latest release that still broke.
            broken = nearest(prober, versions[-2::-1], Presence.PRESENT, versions[-1])
            return (broken.other, limit) if broken and broken.other else None
        boundary = nearest(prober, versions, Presence.ABSENT)
        return (boundary.match if boundary else versions[-1]), limit

    def _has_files(
        self, project: Project, version: Version, top: str | tuple[str, ...]
    ) -> Presence:
        file = project.best_file(version, self.python)
        if file is None:
            return Presence.UNKNOWN
        try:
            names = self.client.archive(file).names()
        except IndexProblem:
            return Presence.UNKNOWN
        return Presence.PRESENT if any(n.startswith(top) for n in names) else Presence.ABSENT

    def _still_broken(self, project: Project, version: Version, top: str) -> Presence:
        failure = self.failure
        file = project.best_file(version, self.python)
        if file is None:
            return Presence.UNKNOWN
        key = self._key(file, "uses", top, failure.kind, failure.symbol)
        known = self.client.cached("answers", key)
        if known in ("present", "likely", "absent"):
            return Presence(known)
        self.progress(f"Reading {project.name} {version}")
        try:
            answer = symbols.still_uses(
                self.client.archive(file),
                top,
                failure.module,
                failure.name,
                failure.kind == "attribute",
            )
        except IndexProblem:
            return Presence.UNKNOWN
        if answer is not Presence.UNKNOWN:
            self.client.store("answers", key, answer.value)
        return answer

    # -- Renamed or moved names -------------------------------------------------------

    def _find_new_home(
        self, report: Report, project: Project, current: Version, item: Installed | None
    ) -> None:
        failure = self.failure
        if (
            not failure.name
            or failure.name.startswith("_")
            or report.status
            not in (
                "removed",
                "never-existed",
            )
        ):
            return
        if report.importer:
            return  # only useful to someone who can edit the import
        archive: symbols.Archive | None = None
        if item and self.env and not self.forced_version:
            archive = self.env.archive(item)
        file: ReleaseFile | None = project.best_file(current, self.python)
        if archive is None and file:
            archive = self.client.archive(file)
        if archive is None:
            return
        top = failure.module.partition(".")[0] + "/"
        try:
            homes = symbols.definitions(archive, top, failure.name)
            if report.status == "never-existed" and not homes:
                known = symbols.public_names(archive, failure.module)
                close = difflib.get_close_matches(failure.name, sorted(known), n=3, cutoff=0.6)
                if close:
                    report.notes.append(f"Similar names in {failure.module}: {', '.join(close)}.")
        except IndexProblem:
            return
        report.moved_to = [m for m in homes if m != failure.module][:3]
        if report.moved_to:
            home = report.moved_to[0]
            report.fixes.insert(
                0,
                Fix(
                    "edit",
                    f"{project.name} {current} "
                    + ("has" if home.startswith(top[:-1]) else "itself imports")
                    + f" {failure.name!r} from there. Check that it is the same thing.",
                    f"from {home} import {failure.name}",
                ),
            )
