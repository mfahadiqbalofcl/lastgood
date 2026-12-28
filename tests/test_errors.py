from __future__ import annotations

import time

import pytest

from lastgood.errors import parse

SITE = "/app/.venv/lib/python3.12/site-packages"
TRACE = f"""Traceback (most recent call last):
  File "/app/main.py", line 1, in <module>
    import stats
  File "{SITE}/stats/api.py", line 7, in <module>
    from scipy.util import gone
ImportError: cannot import name 'gone' from 'scipy.util' ({SITE}/scipy/util.py)
"""


def test_reads_everything_from_a_traceback() -> None:
    failure = parse(TRACE)
    assert failure
    assert (failure.kind, failure.module, failure.name) == ("name", "scipy.util", "gone")
    assert failure.module_file == f"{SITE}/scipy/util.py"
    assert failure.importer
    assert failure.importer.file == f"{SITE}/stats/api.py"
    assert failure.importer.line == 7


@pytest.mark.parametrize(
    ("text", "kind", "module", "name"),
    [
        ("ImportError: cannot import name 'x' from 'a.b' (unknown location)", "name", "a.b", "x"),
        ("cannot import name x from a.b", "name", "a.b", "x"),
        ("cannot import name `x` from `a.b`.", "name", "a.b", "x"),
        ("cannot import name \u2018x\u2019 from \u2018a.b\u2019", "name", "a.b", "x"),
        ("AttributeError: module 'numpy' has no attribute 'float'.", "attribute", "numpy", "float"),
        ("module transformers has no attribute Auto", "attribute", "transformers", "Auto"),
        ("ModuleNotFoundError: No module named 'a.b'", "module", "a.b", None),
        ("ModuleNotFoundError: No module named 'a.b'; 'a' is not a package", "module", "a.b", None),
        ("ImportError: No module named yaml", "module", "yaml", None),
        ("\x1b[31mImportError\x1b[0m: cannot import name '\x1b[1mx\x1b[0m' from 'a'", "name", "a", "x"),  # noqa: E501
        ("ModuleNotFoundError: No module named 'caf\u00e9'", "module", "caf\u00e9", None),
    ],
)  # fmt: skip
def test_message_forms(text: str, kind: str, module: str, name: str | None) -> None:
    failure = parse(text)
    assert failure
    assert (failure.kind, failure.module, failure.name) == (kind, module, name)


@pytest.mark.parametrize(
    "text", ["", "\0\0\0", "all good", "ImportError", "AttributeError: 'X' object has no attribute 'y'"]  # noqa: E501
)  # fmt: skip
def test_no_import_error(text: str) -> None:
    assert parse(text) is None


def test_last_error_wins() -> None:
    failure = parse("No module named 'first'\n" + TRACE)
    assert failure
    assert failure.name == "gone"


def test_pytest_output() -> None:
    text = f"""
{SITE}/stats/api.py:7: in <module>
    from scipy.util import gone
E   ImportError: cannot import name 'gone' from 'scipy.util' ({SITE}/scipy/util.py)
"""
    failure = parse(text)
    assert failure
    assert failure.importer
    assert failure.importer.file == f"{SITE}/stats/api.py"


def test_windows_paths_and_line_endings() -> None:
    failure = parse(TRACE.replace("/", "\\").replace("\n", "\r\n"))
    assert failure
    assert failure.module_file
    assert failure.module_file.endswith("scipy\\util.py")


def test_circular_and_build_environment() -> None:
    circular = parse(
        "cannot import name 'x' from partially initialized module 'a' "
        "(most likely due to a circular import) (/w/a.py)"
    )
    assert circular
    assert circular.circular
    assert circular.module_file == "/w/a.py"
    build = parse(TRACE.replace("/app/", "/tmp/pip-build-env-abc/overlay/"))
    assert build
    assert build.isolated_build


@pytest.mark.parametrize(
    "junk", ["\n" * 300_000, " " * 300_000, "File \"" * 60_000, "\x1b[" * 100_000, "'" * 300_000,
             "a." * 150_000, "No module named " * 20_000]
)  # fmt: skip
def test_no_slow_patterns(junk: str) -> None:
    start = time.perf_counter()
    parse(junk)
    assert time.perf_counter() - start < 3
