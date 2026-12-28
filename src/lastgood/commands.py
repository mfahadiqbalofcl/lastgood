"""Write install commands for the tool that manages the failing environment."""

from __future__ import annotations

import re
from pathlib import Path

from lastgood.env import Environment
from lastgood.errors import Failure

_LOCKS = (
    ("uv.lock", "uv add"),
    ("poetry.lock", "poetry add"),
    ("pdm.lock", "pdm add"),
    ("Pipfile.lock", "pipenv install"),
)
_TOOL_NAME = re.compile(r"[A-Za-z0-9][\w.-]*", re.A)
_REQUIREMENT = re.compile(r"[a-z0-9-]+(?:,?(?:==|>=|<=|<)[\w.!+]+)+", re.A)


def install_command(
    requirement: str, env: Environment | None, failure: Failure, force: bool = False
) -> str:
    if not _REQUIREMENT.fullmatch(requirement):
        raise ValueError("refused to print an unusual requirement as a command")
    quoted = f'"{requirement}"'
    if failure.isolated_build:
        # The broken package lives in a temporary build environment, so installing it
        # in the user's environment changes nothing.
        return (
            f"echo {quoted} > build-constraints.txt\n"
            "python -m pip install --build-constraint build-constraints.txt <package>"
        )
    for path in failure.paths:
        if tool := _tool(path, env, "pipx", "venvs"):
            return f"pipx inject --force {tool} {quoted}"
        if tool := _tool(path, env, "uv", "tools"):
            return f"uv tool install --force {tool} --with {quoted}"
    if not force and (add := _project_command(env)):
        return f"{add} {quoted}"
    reinstall = "--force-reinstall --no-deps " if force else ""
    if env and _uses_uv(env):
        return f"uv pip install {'--reinstall --no-deps ' if force else ''}{quoted}"
    return f"python -m pip install {reinstall}{quoted}"


def _tool(path: str, env: Environment | None, first: str, second: str) -> str | None:
    """The tool that *path* belongs to.

    The path comes from the log, which a stranger may have written, and the command would
    install whatever it names. So the name is only used if that tool is installed here.
    """
    name = _folder_after(re.split(r"[\\/]", path), first, second)
    if name is None:
        return None
    here = [_folder_after(list(site.parts), first, second) for site in env.sites] if env else []
    return name if name in here else "<tool>"


def _folder_after(parts: list[str], first: str, second: str) -> str | None:
    """The folder below .../first/.../second/, which is named after the tool."""
    if first not in parts:
        return None
    rest = parts[parts.index(first) + 1 :]
    if second not in rest[:3]:
        return None
    name = "".join(rest[rest.index(second) + 1 :][:1])
    return name if _TOOL_NAME.fullmatch(name) else None


def _project_command(env: Environment | None) -> str | None:
    """Use the project's own tool when its lock file sits next to the environment."""
    for site in env.sites if env else ():
        for folder in list(site.parents)[:6]:
            for lock, command in _LOCKS:
                if (folder / lock).is_file():
                    return command
            if folder == Path.cwd():
                break
    return None


def _uses_uv(env: Environment) -> bool:
    return bool(env.installed) and "pip" not in env.installed
