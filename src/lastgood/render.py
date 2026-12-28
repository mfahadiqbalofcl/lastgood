"""Show a report as text or JSON."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any

from lastgood import __version__
from lastgood.diagnose import Report
from lastgood.scan import Result


def printable(text: str) -> str:
    """Drop control characters: some of this text comes from logs and packages."""
    return "".join(c if c.isprintable() or c == "\n" else "?" for c in text)


def _short(path: str) -> str:
    """Show paths below the current folder the way people type them."""
    with contextlib.suppress(OSError, ValueError):
        path = str(Path(path).relative_to(Path.cwd()))
    return path.replace("\n", "?")  # a file name must not look like a line of our own


def _all_checked(report: Report) -> bool:
    return report.checked >= report.releases


def headline(report: Report) -> str:
    failure, package = report.failure, report.package
    symbol = failure.symbol
    match report.status:
        case "removed" if report.first_bad:
            when = f" (released {report.first_bad_date})" if report.first_bad_date else ""
            return f"{package} {report.first_bad}{when} removed {symbol}"
        case "removed":
            return f"{package} no longer has {symbol}; {report.last_good} did"
        case "added-later":
            return f"{symbol} needs {package} {report.added_in} or newer"
        case "present":
            return f"{symbol} exists in {package} {report.installed}"
        case "never-existed" if not package:
            return f"{symbol} was not found in any version of Python"
        case "never-existed":
            some = f"the {report.checked} releases of {package} that were checked"
            every = f"any release of {package}"
            return f"{symbol} was not found in {every if _all_checked(report) else some}"
        case "python-removed":
            return f"Python {report.first_bad} removed {symbol}"
        case "python-too-old":
            return f"{symbol} needs Python {report.added_in} or newer"
        case "submodule":
            return f"{symbol} exists, but nothing imported it"
        case "circular":
            return f"Circular import: {symbol} was requested too early"
        case "shadowed":
            return f"One of your files hides the standard library module {failure.module}"
        case "local":
            return f"{failure.module} was not loaded from an installed release"
        case "not-installed":
            return f"{failure.module} is not installed"
        case "stdlib":
            return f"{symbol} belongs to Python itself"
    return f"Could not work out what happened to {symbol}"


def to_text(report: Report, color: bool = False) -> str:
    def style(code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    lines = [style("1", printable(headline(report))), ""]
    rows = []
    if report.installed:
        label = "Assumed" if report.assumed else "Installed"
        rows.append((label, f"{report.package} {report.installed}"))
    if report.last_good:
        rows.append(("Last good", f"{report.package} {report.last_good}"))
    if report.importer:
        frame = report.failure.importer
        where = f" (line {frame.line} of {_short(frame.file)})" if frame else ""
        rows.append(
            ("Needed by", f"{report.importer} {report.importer_version or ''}".strip() + where)
        )
    lines += [f"  {label:<11}{printable(value)}" for label, value in rows]
    if rows:
        lines.append("")

    if report.fixes:
        lines.append(style("1", "Fix" if len(report.fixes) == 1 else "Fix, best option first"))
        for number, fix in enumerate(report.fixes, 1):
            command = printable(fix.command or "").split("\n")
            lines.append(f"  {number}. {style('32', command[0])}")
            lines += [f"     {style('32', extra)}" for extra in command[1:]]
            lines.append(f"     {printable(fix.reason)}")
            lines += [f"     Conflict: {printable(c)}" for c in fix.conflicts[:4]]
            if len(fix.conflicts) > 4:
                lines.append(f"     ... and {len(fix.conflicts) - 4} more conflicts")
        lines.append("")
    lines += [printable(note) for note in report.notes]
    if report.checked:
        lines.append(
            style("2", f"Checked {report.checked} of {report.releases} releases. "
                       "Nothing was installed or run.")
        )  # fmt: skip
    return "\n".join(lines).rstrip() + "\n"


def to_dict(report: Report) -> dict[str, Any]:
    failure = report.failure
    return {
        "schema": 1,
        "lastgood": __version__,
        "status": report.status,
        "summary": headline(report),
        "error": {"kind": failure.kind, "module": failure.module, "name": failure.name},
        "package": report.package,
        "installed": None if report.assumed else report.installed,
        "assumed_installed": report.installed if report.assumed else None,
        "last_good": report.last_good,
        "first_bad": report.first_bad,
        "added_in": report.added_in,
        "importer": (
            {
                "package": report.importer,
                "version": report.importer_version,
                "fixed_in": report.importer_fixed_in,
            }
            if report.importer
            else None
        ),
        "moved_to": report.moved_to,
        "fixes": [
            {
                "kind": fix.kind,
                "command": fix.command,
                "reason": fix.reason,
                "conflicts": fix.conflicts,
            }
            for fix in report.fixes
        ],
        "notes": report.notes,
        "releases_checked": report.checked,
    }


def to_json(report: Report) -> str:
    return json.dumps(to_dict(report), indent=2) + "\n"


def scan_to_text(result: Result) -> str:
    lines = []
    for problem in result.problems:
        report = problem.report
        lines.append(headline(report) if report else problem.summary)
        lines += [f"  {_short(place)}" for place in problem.places[:5]]
        if len(problem.places) > 5:
            lines.append(f"  ... and {len(problem.places) - 5} more places")
        if report and report.fixes:
            lines.append(f"  Fix: {report.fixes[0].command}")
        if report:
            lines += [f"  {note}" for note in report.notes]
        lines.append("")
    lines.append(
        f"{result.names} imports in {result.files} files: "
        f"{len(result.problems) or 'no'} problem{'' if len(result.problems) == 1 else 's'}."
    )
    if result.unclear:
        lines.append(f"{result.unclear} could not be read well enough to tell.")
    if result.unknown:
        shown = ", ".join(result.unknown[:8]) + (", ..." if len(result.unknown) > 8 else "")
        lines.append(f"Not checked, because the package is not known: {shown}.")
    if result.skipped:
        lines.append(f"{result.skipped} more packages were not checked, which is over the limit.")
    if result.stopped:
        lines.append(f"Only the first {result.files} files were read. Scan the folders one by one.")
    return printable("\n".join(lines)) + "\n"


def scan_to_json(result: Result) -> str:
    data = {
        "schema": 1,
        "lastgood": __version__,
        "files": result.files,
        "imports": result.names,
        "unclear": result.unclear,
        "not_checked": result.unknown,
        "over_the_limit": result.skipped,
        "more_files": result.stopped,
        "problems": [
            {
                "symbol": problem.symbol,
                "summary": headline(problem.report) if problem.report else problem.summary,
                "places": problem.places,
                "report": to_dict(problem.report) if problem.report else None,
            }
            for problem in result.problems
        ],
    }
    return json.dumps(data, indent=2) + "\n"
