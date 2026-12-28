# lastgood

[![CI](https://github.com/mfahadiqbalofcl/lastgood/actions/workflows/ci.yml/badge.svg)](https://github.com/mfahadiqbalofcl/lastgood/actions/workflows/ci.yml)

Finds the package release that broke a Python import, and the version to go back to.

```console
$ python app.py 2>&1 | lastgood
werkzeug 3.0.0 (released 2023-09-30) removed werkzeug.urls.url_quote

  Installed  werkzeug 3.0.0
  Last good  werkzeug 2.3.8
  Needed by  flask 2.2.2 (line 30 of .venv/lib/python3.12/site-packages/flask/app.py)

Fix, best option first
  1. uv pip install "flask>=2.2.4"
     flask 2.2.4 no longer needs it, so you can keep werkzeug 3.0.0.
  2. uv pip install "werkzeug<3.0.0"
     werkzeug 2.3.8 is the last release that has it.

Checked 9 of 99 releases. Nothing was installed or run.
```

## Install

```sh
uv tool install git+https://github.com/mfahadiqbalofcl/lastgood
# or
pipx install git+https://github.com/mfahadiqbalofcl/lastgood
```

Not on PyPI yet. `lastgood` needs Python 3.10 or newer to run. The project you are fixing can use a different one.

## Use

```sh
python app.py 2>&1 | lastgood           # read an error from a pipe
lastgood error.log                      # read a saved log, also from CI or another machine
lastgood run pytest                     # run a command and explain its import error
lastgood check scipy.integrate:simps    # ask about one name, without an error
lastgood scan .                         # check every import in a project
lastgood scan --latest .                # see which imports an upgrade would break
```

`scan` reads your files without running them. It takes the packages and version limits from `pyproject.toml` and the requirements files.

It understands these errors, in plain tracebacks, pytest output and coloured logs:

- `ImportError: cannot import name 'x' from 'y'`
- `AttributeError: module 'y' has no attribute 'x'`
- `ModuleNotFoundError: No module named 'y.z'`

| Option | Meaning |
| --- | --- |
| `--package NAME` | The package that provides the module, if the import name is different |
| `--installed VERSION` | The version that was installed where it failed |
| `--python PATH` | The Python whose packages to inspect |
| `--index-url URL` | A private index. `UV_DEFAULT_INDEX`, `UV_INDEX_URL` and `PIP_INDEX_URL` work too |
| `--json` | Output for scripts |
| `--no-cache` | Do not read or write the cache |

### Coding agents

`lastgood setup` installs a skill file, so that an agent runs `lastgood` when an import fails. Add `--project` to install it only for the current folder. It prints the files it writes, and `--remove` deletes them again.

There is also an MCP server, which needs Python 3.11 or newer:

```sh
uv tool install "lastgood[mcp] @ git+https://github.com/mfahadiqbalofcl/lastgood"
```

```json
{"mcpServers": {"lastgood": {"type": "stdio", "command": "lastgood", "args": ["mcp"]}}}
```

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | A fix was found. For `check` and `scan`: every name exists |
| 1 | No fix. For `check` and `scan`: a name does not exist |
| 2 | Bad usage, or no import error in the input |
| 3 | The package index failed |

`lastgood run` always returns the exit code of the command it ran, so it is safe to put in front of a CI step.

## What it finds

- The release that removed a name, and the new place to import it from if it moved.
- An upgrade of the package doing the import, if that already fixes it. This is listed first.
- A name that needs a newer version than the one installed.
- A name that no release ever had, with similar real names.
- Names that Python itself removed or added, such as `distutils` or `typing.Self`.
- Circular imports, one of your files hiding a standard module, and submodules nobody imported.

Install commands match the environment: uv, pip, Poetry, PDM, Pipenv, pipx and `uv tool`.

## How it works

1. It reads the error and finds the environment that failed.
2. It asks the package index for the list of releases.
3. It searches them like `git bisect`. For large wheels it downloads only the parts it needs.
4. It reads the source as text to see whether each release has the name.

Answers are cached in `~/.cache/lastgood`, or `%LOCALAPPDATA%\lastgood` on Windows. Releases never change, so asking again is quick.

## Where the data comes from

- Releases are read from the package index when you ask.
- What each Python version added or removed comes from typeshed, in the copy inside the newest mypy release.
- Which package provides a module (`cv2` is `opencv-python`) comes from [import_names.json](src/lastgood/import_names.json). A monthly job rebuilds it from the most used packages on PyPI and opens a pull request.

## Safety

- It never runs, imports or installs the packages it downloads.
- It never changes your environment. You decide whether to run a command.
- It only talks to your package index and the file server that index points to.
- It does not guess a package for `No module named 'xyz'`, because lookalike names are used in attacks. It only names one that is installed or among the most used packages on PyPI.
- The MCP tools accept an error text or a name, never a path, a program or an address.
- When a package name was taken from the text of the error, it says so. Look at that name before you install, above all when the log came from a stranger.

## Limits

- It checks that a name exists, not that it behaves the same as before.
- Compiled modules and names built while a program runs cannot always be read. It then says so and does not guess.
- It fixes one missing name at a time. After a fix, the next error may be a different one.
- The first lookup in a very large package, such as numpy or torch, can take a minute or more on a slow connection. Ctrl-C is safe: releases it has already read are remembered, so the next run continues from there.
- Conda packages are not searched, only package indexes that pip can use.
- A name inside `try` or `if` is not checked by `scan`, because that code already copes.
- `scan` checks at most 5,000 files and 300 packages at a time, and says so when there is more.
- Developed on macOS. Linux and Windows are only covered by the CI runs.

## Development

```sh
uv sync
uv run pytest                       # offline, uses a fake index on localhost
uv run python tools/replay.py       # recreates real crashes and applies every suggested fix
uv run python tools/refresh.py      # learns import names again
```

`tools/replay.py` builds a throwaway environment for each known crash, runs `lastgood`, applies each fix and checks that the crash is gone.

## License

MIT
