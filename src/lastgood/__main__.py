import os
import sys

# "python -m" puts the current folder first on the import path. A project with a file
# called packaging.py must not become part of this program.
if sys.path and sys.path[0] in ("", os.getcwd()):  # noqa: PTH109
    del sys.path[0]

from lastgood.cli import main

raise SystemExit(main())
