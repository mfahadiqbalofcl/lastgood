"""Standard library names that came or went with a Python version.

Only names that people still hit through packages are listed. tests/test_stdlib.py
checks every entry against the real interpreters on the machine.
"""

from __future__ import annotations

import sys

_COLLECTIONS_ABC = (
    "Awaitable Coroutine AsyncIterable AsyncIterator AsyncGenerator Hashable Iterable Iterator "
    "Generator Reversible Sized Container Callable Collection Set MutableSet Mapping "
    "MutableMapping MappingView KeysView ItemsView ValuesView Sequence MutableSequence"
).split()

REMOVED_NAMES: dict[tuple[str, str], tuple[str, str]] = {
    **{
        ("collections", name): ("3.10", f"import {name} from collections.abc")
        for name in _COLLECTIONS_ABC
    },
    ("pkgutil", "ImpImporter"): ("3.12", "usually fixed by a newer setuptools"),
    ("pkgutil", "ImpLoader"): ("3.12", "usually fixed by a newer setuptools"),
    ("inspect", "getargspec"): ("3.11", "use inspect.getfullargspec or inspect.signature"),
    ("inspect", "formatargspec"): ("3.11", "use inspect.signature"),
    ("fractions", "gcd"): ("3.9", "use math.gcd"),
    ("asyncio", "coroutine"): ("3.11", "use async def"),
    ("typing", "io"): ("3.13", "import from typing directly"),
    ("typing", "re"): ("3.13", "import from typing directly"),
    ("ssl", "wrap_socket"): ("3.12", "use ssl.SSLContext.wrap_socket"),
    ("ssl", "match_hostname"): ("3.12", "let ssl.SSLContext check host names"),
    ("ast", "Str"): ("3.14", "use ast.Constant"),
    ("ast", "Num"): ("3.14", "use ast.Constant"),
    ("ast", "Bytes"): ("3.14", "use ast.Constant"),
    ("ast", "NameConstant"): ("3.14", "use ast.Constant"),
    ("ast", "Ellipsis"): ("3.14", "use ast.Constant"),
    ("pkgutil", "find_loader"): ("3.14", "use importlib.util.find_spec"),
    ("pkgutil", "get_loader"): ("3.14", "use importlib.util.find_spec"),
}

REMOVED_MODULES: dict[str, tuple[str, str]] = {
    **{
        name: ("3.13", "removed by PEP 594")
        for name in (
            "aifc audioop cgi cgitb chunk crypt imghdr mailcap msilib nis nntplib ossaudiodev "
            "pipes sndhdr spwd sunau telnetlib uu xdrlib"
        ).split()
    },
    "lib2to3": ("3.13", "use a maintained parser such as libcst"),
    "distutils": ("3.12", "installing setuptools provides a replacement"),
    "imp": ("3.12", "use importlib"),
    "asynchat": ("3.12", "use asyncio"),
    "asyncore": ("3.12", "use asyncio"),
    "smtpd": ("3.12", "use aiosmtpd"),
}

_BACKPORT = "typing_extensions has it for older versions"
ADDED_NAMES: dict[tuple[str, str], tuple[str, str]] = {
    **{
        ("typing", name): (version, _BACKPORT)
        for version, names in {
            "3.10": "ParamSpec Concatenate TypeAlias TypeGuard is_typeddict",
            "3.11": "Self Never LiteralString Required NotRequired Unpack TypeVarTuple "
            "assert_never assert_type reveal_type dataclass_transform",
            "3.12": "override TypeAliasType",
            "3.13": "ReadOnly TypeIs NoDefault",
        }.items()
        for name in names.split()
    },
    ("enum", "StrEnum"): ("3.11", "the StrEnum package has it for older versions"),
    ("datetime", "UTC"): ("3.11", "use datetime.timezone.utc on older versions"),
    ("itertools", "pairwise"): ("3.10", "more_itertools has it for older versions"),
    ("itertools", "batched"): ("3.12", "more_itertools has it for older versions"),
    ("asyncio", "TaskGroup"): ("3.11", "the taskgroup package has it for older versions"),
    ("asyncio", "timeout"): ("3.11", "the async-timeout package has it for older versions"),
    ("warnings", "deprecated"): ("3.13", _BACKPORT),
    ("collections.abc", "Buffer"): ("3.12", _BACKPORT),
}

ADDED_MODULES: dict[str, tuple[str, str]] = {
    "tomllib": ("3.11", "the tomli package has it for older versions"),
    "annotationlib": ("3.14", "typing_extensions has part of it for older versions"),
    "compression": ("3.14", "the backports.zstd package has zstd for older versions"),
}


def is_stdlib(module: str) -> bool:
    top = module.partition(".")[0]
    return top in sys.stdlib_module_names or top in REMOVED_MODULES or top in ADDED_MODULES


def removal(module: str, name: str | None) -> tuple[str, str] | None:
    """Return (python version, advice) when a new Python removed this name."""
    if name and (module, name) in REMOVED_NAMES:
        return REMOVED_NAMES[module, name]
    return REMOVED_MODULES.get(module.partition(".")[0])


def addition(module: str, name: str | None) -> tuple[str, str] | None:
    """Return (python version, advice) when only newer Pythons have this name."""
    if name and (module, name) in ADDED_NAMES:
        return ADDED_NAMES[module, name]
    return ADDED_MODULES.get(module.partition(".")[0])
