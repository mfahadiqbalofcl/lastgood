from __future__ import annotations

from collections.abc import Iterator

import pytest

from lastgood import symbols
from lastgood.symbols import Presence


class Memory:
    def __init__(self, files: dict[str, str | bytes]) -> None:
        self.files = {k: v.encode() if isinstance(v, str) else v for k, v in files.items()}

    def names(self) -> frozenset[str]:
        return frozenset(self.files)

    def read(self, name: str) -> bytes | None:
        return self.files.get(name)

    def sources(self, top: str) -> Iterator[tuple[str, bytes]]:
        return ((n, s) for n, s in self.files.items() if n.startswith(top) and n.endswith(".py"))


def look(files: dict[str, str | bytes], module: str = "p", name: str | None = "x") -> Presence:
    return symbols.lookup(Memory(files), module, name)


@pytest.mark.parametrize(
    "source",
    ["x = 1", "x: int = 1", "x, y = 1, 2", "def x(): ...", "async def x(): ...", "class x: ...",
     "import x", "import a as x", "import x.y", "from a import x", "from a import b as x",
     "try:\n    import x\nexcept ImportError:\n    x = None", "if 1:\n    x = 1",
     "if a:\n    pass\nelse:\n    x = 1", "for x in []:\n    pass", "with a as x:\n    pass",
     "print(x := 1)", "while 1:\n    x = 1"],
)  # fmt: skip
def test_ways_to_bind_a_name(source: str) -> None:
    assert look({"p/__init__.py": source}) is Presence.PRESENT


@pytest.mark.parametrize(
    "source",
    ["", "y = 1", "def f():\n    x = 1", "class A:\n    x = 1", "# x = 1", "a.x = 1", "print(x)",
     "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from a import x"],
)  # fmt: skip
def test_names_that_are_not_importable(source: str) -> None:
    assert look({"p/__init__.py": source}) is Presence.ABSENT


def test_submodules() -> None:
    files: dict[str, str | bytes] = {"p/__init__.py": "", "p/x.py": "", "p/ns/a.py": ""}
    assert look(files) is Presence.PRESENT
    assert look(files, "p.x", None) is Presence.PRESENT
    assert look(files, "p.ns", None) is Presence.PRESENT
    assert look(files, "p.gone", None) is Presence.ABSENT
    assert symbols.is_unimported_submodule(Memory(files), "p", "x")
    assert not symbols.is_unimported_submodule(
        Memory({"p/__init__.py": "from . import x", "p/x.py": ""}), "p", "x"
    )


def test_star_imports() -> None:
    init = {"p/__init__.py": "from .a import *"}
    assert look({**init, "p/a.py": "x = 1"}) is Presence.PRESENT
    assert look({**init, "p/a.py": "x = 1\n__all__ = ['y']"}) is Presence.ABSENT
    assert look({**init, "p/a.py": "_x = 1"}, name="_x") is Presence.ABSENT
    assert look({**init, "p/a.py": "from .b import *", "p/b.py": "x = 1"}) is Presence.PRESENT
    assert look({"p/__init__.py": "from other import *"}) is Presence.UNKNOWN
    loop = {"p/__init__.py": "from .a import *", "p/a.py": "from p import *"}
    assert look({**loop}) is Presence.ABSENT


def test_lazy_modules() -> None:
    table = "_names = {'x': 'a'}\ndef __getattr__(name):\n    return _names[name]"
    assert look({"p/__init__.py": table}) is Presence.LIKELY
    assert look({"p/__init__.py": table}, name="z") is Presence.ABSENT
    lazy = "def __getattr__(name):\n    import importlib\n    return importlib.import_module(name)"
    assert look({"p/__init__.py": lazy, "p/a.py": "class x: ..."}) is Presence.LIKELY
    assert look({"p/__init__.py": lazy, "p/a.py": ""}) is Presence.ABSENT


def test_compiled_modules() -> None:
    binary = "p/c.cpython-312-darwin.so"
    assert look({binary: b"\0x\0"}, "p.c") is Presence.LIKELY
    assert look({binary: b"\0\0"}, "p.c") is Presence.ABSENT
    assert look({binary: b"\0\0", "p/c.pyi": "def x(): ..."}, "p.c") is Presence.PRESENT


def test_files_this_python_cannot_parse() -> None:
    assert look({"p/__init__.py": "print 'hi'\nclass x: pass"}) is Presence.PRESENT
    assert look({"p/__init__.py": "print 'hi'\nif a:\n    x = 1"}) is Presence.UNKNOWN
    assert look({"p/__init__.py": "print 'hi'"}) is Presence.ABSENT
    assert look({"p/__init__.py": b"\xff\xfe\0"}) is Presence.ABSENT
    assert look({"p/__init__.py": "(" * 5000}) is Presence.ABSENT


def test_new_home_prefers_public_modules_and_skips_unsafe_paths() -> None:
    files: dict[str, str | bytes] = {
        "p/_impl/deep.py": "def x(): ...",
        "p/public.py": "from ._impl.deep import x",
        "p/tests/t.py": "x = 1",
        "p/a;rm -rf ~.py": "x = 1",
    }
    assert symbols.definitions(Memory(files), "p/", "x") == ["p.public", "p._impl.deep"]
    outside: dict[str, str | bytes] = {"p/a.py": "from other import x"}
    assert symbols.definitions(Memory(outside), "p/", "x") == ["other"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from m import x", Presence.PRESENT),
        ("def f():\n    from m import x", Presence.PRESENT),
        ("from m import y", Presence.ABSENT),
        ("try:\n    from m import x\nexcept ImportError:\n    x = None", Presence.ABSENT),
        ("try:\n    from m import x\nexcept KeyError:\n    x = None", Presence.PRESENT),
        ("if version >= (1, 2):\n    from m import x", Presence.ABSENT),
        ("if TYPE_CHECKING:\n    from m import x", Presence.ABSENT),
        ("x = " + "-" * 3000 + "1\nfrom m import x", None),
    ],
)
def test_still_uses(source: str, expected: Presence | None) -> None:
    answer = symbols.still_uses(Memory({"u/a.py": source}), "u/", "m", "x", False)
    assert expected is None or answer is expected


def test_similar_names() -> None:
    files: dict[str, str | bytes] = {
        "p/__init__.py": "from .a import *\n_z = 1",
        "p/a.py": "Timeout = 1",
    }
    assert symbols.public_names(Memory(files), "p") == {"Timeout"}


def test_attached_lazy_loader() -> None:
    attach = "__getattr__, __dir__, __all__ = _attach(__name__, {'a': ['x']})"
    assert look({"p/__init__.py": attach}) is Presence.LIKELY
    assert look({"p/__init__.py": attach}, name="z") is Presence.ABSENT
    stub: dict[str, str | bytes] = {
        "p/__init__.py": "__getattr__, _, _ = lazy.attach_stub(__name__, __file__)",
        "p/__init__.pyi": "from .a import x",
    }
    assert look(stub) is Presence.LIKELY


def test_module_made_at_run_time() -> None:
    six: dict[str, str | bytes] = {"six.py": "moves = _Moves(__name__ + '.moves')"}
    assert look(six, "six.moves", None) is Presence.UNKNOWN
    assert look(six, "six.moves", "range") is Presence.UNKNOWN
    assert look(six, "six.other", None) is Presence.ABSENT


@pytest.mark.parametrize(
    ("loop", "expected"),
    [
        ("for n in ['x', 'y']:\n    globals()[n] = 1", Presence.LIKELY),
        ("for n in ['y']:\n    globals()[n] = 1", Presence.ABSENT),
        # These can make a name that is not written here, so the other files count.
        ("for n in ['y']:\n    n = f(n)\n    globals()[n] = 1", Presence.LIKELY),
        ("for n in ['y']:\n    globals()['a' + n] = 1", Presence.LIKELY),
        ("for n in names:\n    globals()[n] = 1", Presence.LIKELY),
        ("for n in ['y']:\n    globals()[n] = 1\nglobals().update(a)", Presence.LIKELY),
    ],
)
def test_names_made_in_a_loop(loop: str, expected: Presence) -> None:
    assert look({"p/__init__.py": loop, "p/a.py": "x = 1"}) is expected


def test_a_loop_over_written_names_needs_no_other_file() -> None:
    class Closed(Memory):
        def sources(self, top: str) -> Iterator[tuple[str, bytes]]:
            raise AssertionError("read the whole package")

    files: dict[str, str | bytes] = {
        "p/__init__.py": "for n in ['y']:\n    try:\n        globals()[n] = 1\n"
        "    except AttributeError:\n        pass"
    }
    assert symbols.lookup(Closed(files), "p", "x") is Presence.ABSENT


def test_a_lazy_package_is_searched_once(monkeypatch: pytest.MonkeyPatch) -> None:
    lazy = (
        "def __getattr__(name):\n    import importlib\n    return importlib.import_module(name)\n"
    )
    stars = "".join(f"from .m{n} import *\n" for n in range(30))
    files: dict[str, str | bytes] = {"p/__init__.py": lazy + stars}
    for n in range(30):
        files[f"p/m{n}/__init__.py"] = lazy + "from .code import *\n"
        files[f"p/m{n}/code.py"] = "__all__ = ['y']\ny = 1"
    searches = []
    real = Memory.sources

    def sources(self: Memory, top: str) -> Iterator[tuple[str, bytes]]:
        searches.append(top)
        return real(self, top)

    monkeypatch.setattr(Memory, "sources", sources)
    assert look(files) is Presence.ABSENT
    assert searches == ["p/"]
    files["p/__init__.py"] = lazy + "from q0 import *\nfrom .m0 import *\nNAMES = ['x']\n"
    assert look(files) is Presence.LIKELY
    assert searches == ["p/"]


def test_too_many_star_imports_are_not_an_answer() -> None:
    count = symbols.MAX_STARS + 5
    files: dict[str, str | bytes] = {f"p/m{n}.py": "y = 1" for n in range(count)}
    files["p/__init__.py"] = "".join(f"from .m{n} import *\n" for n in range(count))
    assert look(files) is Presence.UNKNOWN
    files["p/m3.py"] = "x = 1"
    assert look(files) is Presence.PRESENT


@pytest.mark.parametrize(
    "code",
    [
        "from .ctx import c\nglobals().update((n, getattr(c, n)) for n in c.__all__)\n",
        "from .ctx import c\nfor n in c.__all__:\n    globals()[n] = getattr(c, n)\n",
    ],
)
def test_names_copied_from_an_object(code: str) -> None:
    """billiard and multiprocessing hand out the methods of one object."""
    files: dict[str, str | bytes] = {"p/__init__.py": code}
    assert look({**files, "p/ctx.py": "class C:\n    def x(self): ...\n"}) is Presence.UNKNOWN
    assert look({**files, "p/ctx.py": "class C:\n    def y(self): ...\n"}) is Presence.ABSENT


def test_generated_protobuf_module() -> None:
    code = (
        "_globals = globals()\nD = add(b'\\n\\tx\\x12\\x18')\n"
        "_builder.BuildTopDescriptorsAndMessages(D, 'p.a_pb2', _globals)\n"
    )
    files: dict[str, str | bytes] = {"p/__init__.py": "", "p/a_pb2.py": code}
    assert look(files, "p.a_pb2") is Presence.LIKELY
    assert look(files, "p.a_pb2", "gone") is Presence.ABSENT


def test_globals_filled_by_other_code() -> None:
    """scapy.all has the classes that its layers define."""
    files: dict[str, str | bytes] = {
        "p/__init__.py": "",
        "p/all.py": "from p.layers.all import *\n",
        "p/layers/__init__.py": "",
        "p/layers/all.py": "__all__ = []\nfor n in L:\n"
        "    load(n, globals_dict=globals(), symb_list=__all__)\n",
        "p/layers/inet.py": "class x: ...\n",
    }
    assert look(files, "p.all") is Presence.LIKELY
    assert look(files, "p.all", "gone") is Presence.ABSENT
