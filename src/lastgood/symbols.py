"""Decide from source text whether a module has a name. Nothing is ever imported."""

from __future__ import annotations

import ast
import contextlib
import enum
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol

EXTENSION_SUFFIXES = (".so", ".pyd")
# A syntax tree can take 700 times the memory of its text, so limit the size and only
# hold one at a time.
PARSE_LIMIT = 1024 * 1024
MAX_STARS = 60  # modules to follow through "import *"
_parsing = threading.Lock()
_UNPARSABLE = (SyntaxError, ValueError, RecursionError, MemoryError)
_NAME_BUILDERS = {"globals", "locals", "vars", "setattr", "exec"}
_GUARD_EXCEPTIONS = {
    "ImportError",
    "ModuleNotFoundError",
    "AttributeError",
    "Exception",
    "BaseException",
}


class Presence(enum.Enum):
    PRESENT = "present"
    LIKELY = "likely"  # a module that builds names at run time mentions it
    ABSENT = "absent"
    UNKNOWN = "unknown"


class Archive(Protocol):
    """The files of one release, addressed by path relative to site-packages."""

    def names(self) -> frozenset[str]: ...
    def read(self, name: str) -> bytes | None: ...
    def sources(self, top: str) -> Iterator[tuple[str, bytes]] | None: ...


@dataclass
class ModuleFacts:
    bound: set[str] = field(default_factory=set)
    typing_only: set[str] = field(default_factory=set)
    strings: set[str] = field(default_factory=set)
    exported: set[str] | None = None  # the contents of __all__
    export_unclear: bool = False  # __all__ is also filled in ways that cannot be read
    stars: list[tuple[int, str]] = field(default_factory=list)
    dynamic: bool = False  # names are also created at run time
    delegates: bool = False  # ... from places this file does not list
    copies: bool = False  # ... from the attributes of an object, like the methods of a class
    hands_over: bool = False  # ... by other code, which gets globals() to fill
    binary: list[bytes] = field(default_factory=list)


def _target_names(node: ast.AST) -> Iterator[str]:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            yield child.id


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _collect(body: list[ast.stmt], facts: ModuleFacts, typing_only: bool) -> None:
    names = facts.typing_only if typing_only else facts.bound
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            if node.name == "__getattr__":
                facts.dynamic = True
                facts.delegates |= _delegates(node)
        elif isinstance(node, ast.Import):
            names.update(a.asname or a.name.partition(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    facts.stars.append((node.level, node.module or ""))
                else:
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.If):
            only_typing = typing_only or _is_type_checking(node.test)
            _collect(node.body, facts, only_typing)
            _collect(node.orelse, facts, typing_only)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
            names.update(_target_names(node))
            _collect(node.body, facts, typing_only)
            _collect(getattr(node, "orelse", []), facts, typing_only)
        elif isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            blocks = [node.body, node.orelse, node.finalbody]  # type: ignore[attr-defined]
            blocks += [handler.body for handler in node.handlers]  # type: ignore[attr-defined]
            for block in blocks:
                _collect(block, facts, typing_only)
        elif isinstance(node, ast.Match):
            for case in node.cases:
                _collect(case.body, facts, typing_only)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func  # __all__.extend(...)
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                facts.export_unclear |= func.value.id == "__all__"
            names.update(_target_names(node))
        else:
            # Assignments of every form, walrus and "type X = ..." included.
            names.update(_target_names(node))
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                _collect_all(node, facts)


def _collect_all(node: ast.Assign | ast.AnnAssign | ast.AugAssign, facts: ModuleFacts) -> None:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets) and node.value:
        found = {
            c.value
            for c in ast.walk(node.value)
            if isinstance(c, ast.Constant) and isinstance(c.value, str)
        }
        facts.exported = (facts.exported or set()) | found
        facts.export_unclear |= any(
            isinstance(c, (ast.Name, ast.Attribute, ast.Call, ast.comprehension))
            for c in ast.walk(node.value)
        )


def module_facts(source: bytes) -> ModuleFacts | None:
    """Parse a module. None when this Python cannot parse the file."""
    with _parsing:
        try:
            return _facts(_parse(source))
        except _UNPARSABLE:
            return None


def _parse(source: bytes) -> ast.Module:
    if len(source) > PARSE_LIMIT:
        raise ValueError("too large to parse")
    return ast.parse(source)


def parse_module(source: bytes) -> ast.Module | None:
    with _parsing:
        try:
            return _parse(source)
        except _UNPARSABLE:
            return None


def names_bound_by(node: ast.stmt) -> set[str]:
    facts = ModuleFacts()
    _collect([node], facts, typing_only=False)
    return facts.bound


def _facts(tree: ast.Module) -> ModuleFacts:
    facts = ModuleFacts()
    _collect(tree.body, facts, typing_only=False)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            facts.strings.add(node.value)
        elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
            facts.binary.append(node.value)
    # "__getattr__, __dir__, __all__ = attach(...)", as opposed to a def in this file.
    attached = "__getattr__" in facts.bound and not facts.dynamic
    spelled_out = _spelled_out(tree)
    facts.dynamic |= bool(spelled_out)
    if attached or any(
        _builds_names(node) for node in _outside_functions(tree) if node not in spelled_out
    ):
        facts.dynamic = facts.delegates = True
        facts.copies = any(_copies_attributes(node) for node in _outside_functions(tree))
        facts.export_unclear |= any(
            isinstance(value, ast.Name) and value.id == "__all__"
            for node in _outside_functions(tree)
            for value in _given(node)
        )
        facts.hands_over = any(_hands_over(node) for node in _outside_functions(tree))
    return facts


def _hands_over(node: ast.AST) -> bool:
    """Match load_layer(name, globals_dict=globals())."""
    return any(isinstance(value, ast.Call) and _builds_names(value) for value in _given(node))


def _given(node: ast.AST) -> list[ast.expr]:
    """The arguments of a call."""
    if not isinstance(node, ast.Call):
        return []
    return [*node.args, *(keyword.value for keyword in node.keywords)]


def _copies_attributes(node: ast.AST) -> bool:
    """Match globals().update((n, getattr(obj, n)) for n in ...) and globals()[n] = getattr(...)."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        target: ast.AST = node.func.value
    elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Subscript):
        target = node.targets[0].value
    else:
        return False
    return _builds_names(target) and any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr"
        for n in ast.walk(node)
    )


def _outside_functions(tree: ast.AST) -> Iterator[ast.AST]:
    """Nodes that run while the module is imported."""
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _spelled_out(tree: ast.AST) -> set[ast.AST]:
    """Calls like globals()[name] = ... in a loop over names written in the same place.

    numpy has one. All its names are in the text, so no other file needs to be searched.
    """
    found: set[ast.AST] = set()
    for loop in _outside_functions(tree):
        if not (
            isinstance(loop, ast.For)
            and isinstance(loop.target, ast.Name)
            and isinstance(loop.iter, (ast.List, ast.Tuple, ast.Set))
            and all(isinstance(e, ast.Constant) for e in loop.iter.elts)
        ):
            continue
        inside = [node for statement in loop.body for node in ast.walk(statement)]
        uses = [n for n in inside if isinstance(n, ast.Name) and n.id == loop.target.id]
        if any(isinstance(use.ctx, ast.Store) for use in uses):
            continue  # the names are changed before use
        found |= {
            node.value
            for node in inside
            if isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Name)
            and node.slice.id == loop.target.id
            and _builds_names(node.value)
        }
    return found


def _delegates(function: ast.AST) -> bool:
    """Does a module's __getattr__ look names up elsewhere, not just in its own text?"""
    for node in ast.walk(function):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if called in ("getattr", "import_module", "__import__"):
                return True
    return False


def _builds_names(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        return isinstance(func, ast.Name) and func.id in _NAME_BUILDERS
    # sys.modules[__name__] = SomeLazyModule(...)
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "modules"
    )


def module_path(names: frozenset[str], module: str) -> str | None:
    """The file that implements *module*: Python source first, then compiled."""
    base = module.replace(".", "/")
    for candidate in (f"{base}/__init__.py", f"{base}.py"):
        if candidate in names:
            return candidate
    for prefix in (f"{base}.", f"{base}/__init__."):
        for name in names:
            if name.startswith(prefix) and name.endswith(EXTENSION_SUFFIXES):
                return name
    return None


def is_package(names: frozenset[str], module: str) -> bool:
    prefix = module.replace(".", "/") + "/"
    return any(n.startswith(prefix) and n.endswith((".py", *EXTENSION_SUFFIXES)) for n in names)


def _resolve(module: str, path: str, level: int, target: str) -> str:
    if level == 0:
        return target
    parts = module.split(".")
    if not path.endswith("/__init__.py"):
        parts = parts[:-1]
    parts = parts[: len(parts) - (level - 1)]
    return ".".join([*parts, target] if target else parts)


def _defined_at_top_level(name: str) -> re.Pattern[bytes]:
    word = re.escape(name).encode()
    return re.compile(rb"^(?:class|def|async def) " + word + rb"\b|^" + word + rb"\s*[:=]", re.M)


def is_unimported_submodule(archive: Archive, module: str, name: str) -> bool:
    """Is module.name a submodule that ``import module`` alone does not load?"""
    names = archive.names()
    full = f"{module}.{name}"
    if not (module_path(names, full) or is_package(names, full)):
        return False
    path = module_path(names, module)
    source = archive.read(path) if path else None
    facts = None if source is None else module_facts(source)
    return facts is not None and name not in facts.bound


def may_live_elsewhere(archive: Archive, module: str) -> bool:
    """Could another package provide *module*, going by the folders in this one?

    True when this release has nothing below the first name, or only a folder without
    __init__.py, which several packages can share.
    """
    names = archive.names()
    while module:
        if module_path(names, module):
            return False
        if is_package(names, module):
            return True
        module = module.rpartition(".")[0]
    return True


def lookup(archive: Archive, module: str, name: str | None) -> Presence:
    """Would ``from module import name`` (or ``import module``) work in this release?"""
    names = archive.names()
    if name is None:
        found = module_path(names, module) or is_package(names, module)
        return Presence.PRESENT if found else _made_at_run_time(archive, names, module)
    return _lookup_name(archive, names, module, name, seen=set())


def _lookup_name(
    archive: Archive,
    names: frozenset[str],
    module: str,
    name: str,
    seen: set[str],
    search_below: bool = True,  # False when a parent searches all its files anyway
) -> Presence:
    if module in seen:
        return Presence.ABSENT
    if len(seen) >= MAX_STARS:
        return Presence.UNKNOWN
    seen.add(module)
    if module_path(names, f"{module}.{name}") or is_package(names, f"{module}.{name}"):
        return Presence.PRESENT
    path = module_path(names, module)
    if path is None:
        return _made_at_run_time(archive, names, module)
    source = archive.read(path)
    if source is None:
        return Presence.UNKNOWN
    if path.endswith(EXTENSION_SUFFIXES):
        return _compiled(archive, names, path, name, source)
    facts = module_facts(source)
    if facts is None:
        # Usually Python 2 code. A name that is nowhere in the text cannot be there.
        if _defined_at_top_level(name).search(source):
            return Presence.PRESENT
        mentioned = re.search(rb"\b" + name.encode() + rb"\b|import\s+\*", source)
        return Presence.UNKNOWN if mentioned else Presence.ABSENT
    if name in facts.bound:
        return Presence.PRESENT
    if facts.dynamic and (name in facts.strings or name in facts.typing_only):
        return Presence.LIKELY

    outcome = Presence.ABSENT
    top = module.partition(".")[0]
    for level, target in facts.stars:
        resolved = _resolve(module, path, level, target)
        if resolved.partition(".")[0] != top:
            outcome = Presence.UNKNOWN  # star import from another package
            continue
        covered = facts.delegates and resolved.startswith(f"{module}.")
        below = search_below and not covered
        result = _star_exports(archive, names, resolved, name, seen, below)
        if result in (Presence.PRESENT, Presence.LIKELY):
            return result
        if result is Presence.UNKNOWN:
            outcome = result
    if facts.dynamic:
        # lazy_loader.attach_stub() takes the names from the type stub next to the module.
        stub = _stub_facts(archive, names, path.removesuffix(".py") + ".pyi")
        if stub and name in stub.bound:
            return Presence.LIKELY
        # Generated protobuf modules describe their classes in one binary text.
        if facts.delegates and any(name.encode() in data for data in facts.binary):
            return Presence.LIKELY
        if facts.hands_over and not is_package(names, module):
            parent = module.rpartition(".")[0]
            return _defined_anywhere(archive, parent, name, facts.copies)
        if facts.delegates and search_below:
            return _defined_anywhere(archive, module, name, facts.copies)
    return outcome


def _compiled(
    archive: Archive, names: frozenset[str], path: str, name: str, binary: bytes
) -> Presence:
    """A compiled module: trust its type stub, else look for the name as text.

    Text is only a hint. Private names, messages and argument names look the same.
    """
    facts = _stub_facts(archive, names, path.partition(".")[0] + ".pyi")
    if facts and name in facts.bound:
        return Presence.PRESENT
    return Presence.LIKELY if name.encode() in binary else Presence.ABSENT


def _stub_facts(archive: Archive, names: frozenset[str], stub: str) -> ModuleFacts | None:
    source = archive.read(stub) if stub in names else None
    return None if source is None else module_facts(source)


def _made_at_run_time(archive: Archive, names: frozenset[str], module: str) -> Presence:
    """A module without a file: gone, or an object its parent registers, like six.moves."""
    parent, _, child = module.rpartition(".")
    path = module_path(names, parent) if parent else None
    if path is None or not path.endswith(".py"):
        return Presence.ABSENT
    facts = module_facts(archive.read(path) or b"")
    return Presence.UNKNOWN if facts is None or child in facts.bound else Presence.ABSENT


def _star_exports(
    archive: Archive,
    names: frozenset[str],
    module: str,
    name: str,
    seen: set[str],
    search_below: bool,
) -> Presence:
    """What ``from module import *`` hands over: __all__, or else every public name."""
    if len(seen) >= MAX_STARS:
        return Presence.UNKNOWN
    path = module_path(names, module)
    source = archive.read(path) if path and path.endswith(".py") else None
    facts = None if source is None else module_facts(source)
    unsure = False
    if facts:
        if facts.exported is None and not facts.export_unclear:
            if name.startswith("_"):
                return Presence.ABSENT
        elif name not in (facts.exported or ()):
            if not facts.export_unclear:
                return Presence.ABSENT
            unsure = True
    answer = _lookup_name(archive, names, module, name, seen, search_below)
    return Presence.LIKELY if unsure and answer is Presence.PRESENT else answer


def public_names(archive: Archive, module: str, seen: set[str] | None = None) -> set[str]:
    """Names a user could import from *module*, following star imports."""
    seen = set() if seen is None else seen
    names = archive.names()
    path = module_path(names, module)
    if module in seen or len(seen) > 40 or path is None or not path.endswith(".py"):
        return set()
    seen.add(module)
    facts = module_facts(archive.read(path) or b"")
    if facts is None:
        return set()
    found = facts.bound | (facts.exported or set())
    for level, target in facts.stars:
        found |= public_names(archive, _resolve(module, path, level, target), seen)
    return {n for n in found if not n.startswith("_")}


def _defined_anywhere(archive: Archive, module: str, name: str, methods: bool) -> Presence:
    """For lazy modules: if nothing below the module defines the name, it is gone."""
    sources = archive.sources(module.replace(".", "/") + "/")
    if sources is None:
        return Presence.UNKNOWN
    pattern = _defined_at_top_level(name)
    method = re.compile(rb"^\s+(?:async )?def " + re.escape(name).encode() + rb"\b", re.M)
    outcome = Presence.ABSENT
    for _, source in sources:
        if pattern.search(source):
            return Presence.LIKELY
        if methods and method.search(source):
            outcome = Presence.UNKNOWN
    return outcome


def definitions(archive: Archive, top: str, name: str) -> list[str]:
    """Modules to import the name from instead, best first.

    Public modules come before private ones, and definitions before re-exports. A name
    that is only imported from another package is reported as living in that package.
    """
    hits: set[tuple[int, int, int, str]] = set()
    for path, source in archive.sources(top) or ():
        if name.encode() not in source or "/tests/" in path or "/test/" in path:
            continue
        module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
        if not all(part.isidentifier() for part in module.split(".")):
            continue  # not importable, and not something to print as code
        with _parsing, contextlib.suppress(*_UNPARSABLE):
            for kind, home in _homes(_parse(source), module, name):
                private = sum(part.startswith("_") for part in home.split("."))
                hits.add((private, kind, home.count("."), home))
    return list(dict.fromkeys(home for *_, home in sorted(hits)))


def _homes(tree: ast.Module, module: str, name: str) -> Iterator[tuple[int, str]]:
    """(0, module) for a definition, (1, module) for a re-export, (2, other package)."""
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            if any(a.name == name and a.asname in (None, name) for a in node.names):
                outside = (node.module or "").partition(".")[0] != module.partition(".")[0]
                yield (2, node.module or "") if outside and not node.level else (1, module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                yield 0, module
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and name in _target_names(node):
            yield 0, module


class _Uses(ast.NodeVisitor):
    def __init__(self, module: str, name: str | None, attribute: bool) -> None:
        self.module, self.name, self.attribute = module, name, attribute
        self.found = False

    def visit_Try(self, node: ast.Try) -> None:
        caught: set[str] = set()
        for handler in node.handlers:
            if handler.type is None:
                caught.add("Exception")
            else:
                caught |= {n.id for n in ast.walk(handler.type) if isinstance(n, ast.Name)}
        # With a fallback in place, a missing name does no harm.
        if not caught & _GUARD_EXCEPTIONS:
            for child in node.body:
                self.visit(child)
            for branch in (*node.handlers, *node.orelse, *node.finalbody):
                self.visit(branch)

    def visit_If(self, node: ast.If) -> None:
        text = ast.dump(node.test).lower()
        if _is_type_checking(node.test):
            for statement in node.orelse:
                self.visit(statement)
        elif "version" not in text and "hasattr" not in text:
            self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module:
            return
        if self.name is None:
            full = {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
            self.found |= any(m == self.module or m.startswith(self.module + ".") for m in full)
        elif node.module == self.module:
            self.found |= any(a.name == self.name for a in node.names)

    def visit_Import(self, node: ast.Import) -> None:
        if self.name is None:
            self.found |= any(
                a.name == self.module or a.name.startswith(self.module + ".") for a in node.names
            )

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self.attribute and node.attr == self.name:
            self.found = True
        self.generic_visit(node)


def still_uses(
    archive: Archive, top: str, module: str, name: str | None, attribute: bool
) -> Presence:
    """Does any file under *top* still depend on the missing name without a fallback?"""
    sources = archive.sources(top)
    if sources is None:
        return Presence.UNKNOWN
    needle = (name or module.rpartition(".")[2]).encode()
    seen_any = False
    for path, source in sources:
        seen_any = True
        if needle not in source or "/tests/" in path or "/test/" in path:
            continue
        visitor = _Uses(module, name, attribute)
        try:
            with _parsing:
                visitor.visit(_parse(source))
        except _UNPARSABLE:
            return Presence.UNKNOWN
        if visitor.found:
            return Presence.PRESENT
    return Presence.ABSENT if seen_any else Presence.UNKNOWN
