"""The script that learns package names must leave a name out rather than get it wrong."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location("refresh", ROOT / "tools" / "refresh.py")
assert _spec and _spec.loader
refresh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(refresh)


def choose(*rows):
    return refresh.choose([r[0] for r in rows], [r[1] for r in rows], lambda n: n == "enum")


def test_the_most_used_package_gets_the_name():
    assert choose(("pyyaml", {"yaml"}), ("other-yaml", {"yaml"})) == {"yaml": "pyyaml"}


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("requests-fork", {"requests"}), ("requests", {"requests"})], "requests"),
        ([("pyspark", None), ("databricks-connect", {"pyspark"})], "pyspark"),
        ([("fastmcp", set()), ("fastmcp-slim", {"fastmcp"})], "fastmcp"),
    ],
    ids=["same name", "unread package", "moved files"],
)
def test_a_popular_package_keeps_its_own_name(rows, expected):
    assert choose(*rows) == {expected: expected}


def test_names_that_say_nothing_are_left_out():
    assert choose(*[(f"family-{n}", {"family"}) for n in range(refresh.CROWD + 1)]) == {}
    assert choose(("nvidia-curand", {"nvidia"})) == {}, "a shared first name"
    assert choose(("enum34", {"enum"})) == {}, "part of Python"


def test_reads_import_names_from_the_files_of_a_wheel():
    files = {
        "yaml/__init__.py",
        "yaml/nodes.py",
        "google/cloud/storage/__init__.py",
        "six.py",
        "tests/__init__.py",
        "yapftests/__init__.py",
        "_private/__init__.py",
        "pkg-1.0.dist-info/METADATA",
    }
    assert refresh.provided(frozenset(files)) == {"yaml", "google.cloud.storage", "six"}


def test_the_shipped_list_is_sound():
    names = json.loads((ROOT / "src/lastgood/import_names.json").read_text("utf-8"))
    assert len(names) > 300
    assert names["yaml"] == "pyyaml"
    assert names["rest_framework"] == "djangorestframework"
    for name in ("pandas", "requests", "pyspark", "fastmcp"):
        assert names[name] == name
    assert not {"nvidia", "enum"} & set(names)
