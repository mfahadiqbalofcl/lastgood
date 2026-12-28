"""Turn error output into a structured import failure."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# Prefixes added by pytest ("E   "), rich and docker/CI log viewers.
_GUTTER = re.compile(r"^[ \t]*(?:E[ \t]{2,}|[│|┃][ \t]?)", re.M)

_Q = r"['\"\u2018\u2019`]"
_NAME = re.compile(
    rf"[Cc]annot import name {_Q}?(?P<name>\w+){_Q}? from "
    rf"(?P<partial>partially initialized module )?{_Q}?(?P<module>\w+(?:\.\w+)*){_Q}?"
    r"(?P<circular>[^\n]{0,40}circular import\))?(?:[^\n(]{0,4}\((?P<path>[^)\n]+)\))?"
)
_ATTRIBUTE = re.compile(
    rf"(?P<partial>partially initialized )?module {_Q}?(?P<module>\w+(?:\.\w+)*){_Q}? "
    rf"has no attribute {_Q}?(?P<name>\w+){_Q}?"
)
_MODULE = re.compile(rf"No module named {_Q}?(?P<module>\w+(?:\.\w+)*){_Q}?")
_FRAME = re.compile(
    r"^[ \t]*File \"(?P<file>[^\"\n]+)\", line (?P<line>\d{1,9})"
    r"|^(?P<pfile>[^\s:][^:\n]*\.py):(?P<pline>\d{1,9}): in ",
    re.M,
)
_START = re.compile(r"Traceback \(most recent call last\)")
_SYMBOL = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)*(?::[^\W\d]\w*)?")
_BUILD_ENV = re.compile(r"pip-build-env-|[\\/]builds-v\d+[\\/]|build-env-\w+")


def is_reasonable(symbol: str) -> bool:
    """Real names are short. A log can hold one with thousands of parts to keep us busy."""
    return len(symbol) <= 255 and symbol.count(".") < 32


@dataclass(frozen=True)
class Frame:
    file: str
    line: int


@dataclass(frozen=True)
class Failure:
    """One failed import or module attribute lookup."""

    kind: str  # "name", "attribute" or "module"
    module: str
    name: str | None = None
    module_file: str | None = None
    importer: Frame | None = None
    circular: bool = False
    isolated_build: bool = False
    paths: tuple[str, ...] = ()
    asked: bool = False  # a question from "lastgood check"; nothing has failed

    @property
    def symbol(self) -> str:
        return f"{self.module}.{self.name}" if self.name else self.module


def parse_symbol(text: str) -> Failure | None:
    """A question about one name, written module:name or module.name."""
    if not (is_reasonable(text) and _SYMBOL.fullmatch(text)):
        return None
    module, _, name = text.partition(":")
    if not name:
        module, _, name = text.rpartition(".")
    if not module:
        return Failure("module", name, asked=True)
    return Failure("name", module, name, asked=True)


def clean(text: str) -> str:
    # Text copied from web pages has non-breaking spaces.
    return _GUTTER.sub("", _ANSI.sub("", text).replace("\r\n", "\n").replace("\xa0", " "))


def parse(text: str) -> Failure | None:
    """Return the last import failure in *text*, or None if there isn't one.

    The last one is used because Python prints the uncaught exception at the end.
    """
    text = clean(text)
    found = [
        (match.start(), kind, match)
        for kind, pattern in (("name", _NAME), ("attribute", _ATTRIBUTE), ("module", _MODULE))
        for match in pattern.finditer(text)
        if is_reasonable(match["module"])
    ]
    if not found:
        return None
    start, kind, match = max(found, key=lambda item: item[0])

    before = text[:start]
    starts = [m.start() for m in _START.finditer(before)]
    frames = [
        Frame(m["file"] or m["pfile"], int(m["line"] or m["pline"]))
        for m in _FRAME.finditer(before, starts[-1] if starts else 0)
    ]
    real = [f for f in frames if not f.file.startswith("<")]
    groups = match.groupdict()
    path = groups.get("path")
    if path in ("unknown location", "most likely due to a circular import"):
        path = None
    return Failure(
        kind=kind,
        module=groups["module"],
        name=groups.get("name"),
        module_file=path,
        importer=real[-1] if real else None,
        circular=bool(groups.get("partial") or groups.get("circular")),
        isolated_build=bool(_BUILD_ENV.search(text)),
        paths=tuple(dict.fromkeys([f.file for f in real] + ([path] if path else []))),
    )
