"""Prints the deployment manifest of a Python file for `tb deploy` / `tb serve`.

    python3 -m tensorbase._inspect app.py[:function]

Output: {"functions": [manifest, …]} as JSON on stdout. The file is imported with the project
directory (the current directory) on sys.path, as it will be inside the container.
"""

from __future__ import annotations

import importlib
import json
import os
import sys


def module_name(path: str) -> str:
    rel = os.path.relpath(os.path.abspath(path), os.getcwd())
    if rel.startswith(".."):
        raise SystemExit(f"{path} must be inside the current directory (the project that gets uploaded)")
    if rel.endswith(".py"):
        rel = rel[:-3]
    return rel.replace(os.sep, ".")


def main(argv: list) -> int:
    if len(argv) != 1:
        print("usage: python3 -m tensorbase._inspect app.py[:function]", file=sys.stderr)
        return 2
    target, _, fn_name = argv[0].partition(":")
    mod = module_name(target)
    sys.path.insert(0, os.getcwd())
    os.environ.setdefault("TB_INSPECT", "1")
    module = importlib.import_module(mod)
    from tensorbase import functions_in

    fns = functions_in(module)
    if fn_name:
        fns = [f for f in fns if f.func.__name__ == fn_name or f.name == fn_name]
        if not fns:
            print(f"{argv[0]}: no Tensorbase function named {fn_name!r}", file=sys.stderr)
            return 1
    if not fns:
        print(f"{target}: no @function, @endpoint, @asgi, @task_queue or @schedule found", file=sys.stderr)
        return 1
    json.dump({"functions": [f.manifest(mod) for f in fns]}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
