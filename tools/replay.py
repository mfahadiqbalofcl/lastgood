"""Recreate reported crashes, apply the advice, and check that the crash is gone.

Each case installs real packages in a throwaway environment, so run this by hand:
    python tools/replay.py [case ...]
"""

from __future__ import annotations

import concurrent.futures as futures
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LASTGOOD = Path(sys.executable).with_name("lastgood")
# name: (python, packages, code that crashes)
CASES = {
    "statsmodels-scipy": ("3.12", ["statsmodels==0.14.4", "scipy==1.16.0"], "import statsmodels.api"),  # noqa: E501
    "dynaconf-dynabox": ("3.12", ["dynaconf==3.2.11"], "from dynaconf.utils import DynaBox"),
    "marshmallow-T": ("3.12", ["marshmallow==3.24.0"], "from marshmallow.fields import _T"),
    "flask-werkzeug": ("3.11", ["flask==2.2.2", "werkzeug==3.0.0"], "import flask"),
    "jinja-markup": ("3.11", ["jinja2==3.1.6"], "from jinja2 import Markup"),
    "flask-escape": ("3.11", ["flask==3.0.0"], "from flask import escape"),
    "pkg-resources": ("3.12", ["setuptools==82.0.0"], "import pkg_resources"),
    "pygls-server": ("3.12", ["pygls==2.0.0"], "from pygls.server import LanguageServer"),
    "numpy-float": ("3.11", ["numpy==1.24.0"], "import numpy; numpy.float"),
    "attr-submodule": ("3.12", ["urllib3==2.0.0"], "import urllib3; urllib3.contrib"),
    "pydantic-settings": ("3.12", ["pydantic==2.8.0"], "from pydantic.fields import ModelField"),
    "typing-ext-old": ("3.12", ["typing_extensions==4.10.0"], "from typing_extensions import Sentinel"),  # noqa: E501
    "pip-stdlib-pkgs": ("3.12", ["pip==26.2", "pip-tools==7.5.0"], "import piptools.repositories.pypi, piptools.utils, piptools.sync"),  # noqa: E501
    "numpy-attr": ("3.12", ["numpy==2.1.0"], "import numpy.core.multiarray, numpy.lib.function_base as f; from numpy.lib.function_base import add_newdoc"),  # noqa: E501
    "invented": ("3.12", ["requests==2.32.3"], "from requests import get_json_async"),
    "circular": ("3.12", ["requests==2.32.3"], "import a_mod"),
}  # fmt: skip


def sh(command: list[str], cwd: Path, **kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=170, **kwargs)  # type: ignore[call-overload,no-any-return]


def replay(name: str) -> str:
    python, packages, code = CASES[name]
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="lastgood-") as folder:
        work = Path(folder)
        (work / "app.py").write_text(code + "\n")
        (work / "a_mod.py").write_text("from b_mod import x\ny = 1\n")
        (work / "b_mod.py").write_text("from a_mod import y\nx = 1\n")
        sh(["uv", "venv", "-q", "-p", python, "venv"], work)
        exe = str(work / "venv/bin/python")
        done = sh(
            [
                "uv",
                "pip",
                "install",
                "-q",
                "-p",
                exe,
                "--no-deps" if name.startswith("statsm") else "-q",
                *packages,
            ],
            work,
        )
        if name.startswith("statsm"):
            done = sh(
                [
                    "uv",
                    "pip",
                    "install",
                    "-q",
                    "-p",
                    exe,
                    "pandas<3",
                    "patsy",
                    "packaging",
                    "numpy<2.3",
                ],
                work,
            )
        if done.returncode:
            return f"SETUP  {name}: {done.stderr.strip()[-300:]}"
        crash = sh([exe, "app.py"], work)
        if not crash.returncode:
            return f"SETUP  {name}: did not crash"
        error = crash.stderr.strip().splitlines()[-1][:150]
        t = time.time()
        answer = sh([str(LASTGOOD), "--json", "--no-cache"], work, input=crash.stderr)
        took = time.time() - t
        if answer.returncode not in (0, 1):
            return f"FAIL   {name}: exit {answer.returncode} {answer.stderr[-600:]}"
        report = json.loads(answer.stdout)
        lines = [
            f"{name}  [{error}]",
            f"         {report['summary']}  ({took:.0f}s, {report['releases_checked']} checked)",
        ]
        ok = True
        for fix in report["fixes"]:
            if fix["kind"] == "edit":
                (work / "app.py").write_text(
                    fix["command"]
                    + "\n"
                    + (code + "\n" if fix["command"].startswith("import ") else "")
                )
                after = sh([exe, "app.py"], work)
                (work / "app.py").write_text(code + "\n")
            else:
                wanted = [
                    w for w in fix["command"].replace('"', "").split() if "=" in w or "<" in w
                ]
                copy = sh(["uv", "pip", "freeze", "-p", exe], work).stdout
                install = sh(["uv", "pip", "install", "-q", "-p", exe, *wanted], work)
                after = sh([exe, "app.py"], work) if not install.returncode else install
                (work / "back.txt").write_text(copy)
                sh(["uv", "pip", "sync", "-q", "-p", exe, "back.txt"], work)
            good = after.returncode == 0
            ok &= good
            tail = "" if good else "   <- " + (after.stderr.strip().splitlines() or ["?"])[-1][:140]
            lines.append(
                f"         {'works' if good else 'BROKEN'}: {fix['kind']}: {fix['command']}{tail}"
            )
            lines += [f"                conflict: {c}" for c in fix["conflicts"]]
        lines += [f"         note: {n[:150]}" for n in report["notes"]]
        state = (
            "OK    " if ok and report["fixes"] else "NOFIX " if not report["fixes"] else "WRONG "
        )
        return state + " " + "\n".join(lines) + f"\n         total {time.time() - started:.0f}s"


if __name__ == "__main__":
    with futures.ThreadPoolExecutor(5) as pool:
        for text in pool.map(replay, sys.argv[1:] or CASES):
            print(text, flush=True)
