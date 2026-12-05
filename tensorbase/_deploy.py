"""Deploying from Python: ``app.deploy()``, ``fn.deploy()`` or ``tb.deploy(fn, …)``.

What ``tb deploy`` does, without the CLI: the current directory is uploaded (honouring
.tbignore), so the functions must be defined in .py files inside it.
"""

from __future__ import annotations

import fnmatch
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import urllib.error
import urllib.request
from typing import Dict, Iterable, List, Optional

from ._client import Client, TensorbaseError, default_client

IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".tox", ".idea",
               ".vscode", ".ipynb_checkpoints"}
MAX_BUNDLE = 256 << 20


def _tar_gz(files: Dict[str, bytes]) -> bytes:
    """A deterministic tar.gz (sorted names, zero times), like the CLI's bundles."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name in sorted(files):
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            tf.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


def _matches(rel: str, pattern: str) -> bool:
    """One glob per path segment, like path.Match in the CLI: * does not cross /."""
    parts, pats = rel.split("/"), pattern.split("/")
    return len(parts) == len(pats) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, pats))


def directory_files(root: str) -> Dict[str, bytes]:
    ignores: List[str] = []
    try:
        with open(os.path.join(root, ".tbignore")) as f:
            ignores = [l.strip().rstrip("/") for l in f if l.strip() and not l.strip().startswith("#")]
    except OSError:
        pass
    files: Dict[str, bytes] = {}
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        keep = []
        for d in sorted(dirnames):
            rel = d if rel_dir == "." else os.path.join(rel_dir, d)
            if d not in IGNORE_DIRS and not any(_matches(rel.replace(os.sep, "/"), p) for p in ignores):
                keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            rel = fn if rel_dir == "." else os.path.join(rel_dir, fn)
            path = os.path.join(dirpath, fn)
            if fn.endswith(".pyc") or any(_matches(rel.replace(os.sep, "/"), p) for p in ignores) or not os.path.isfile(path) or os.path.islink(path):
                continue
            with open(path, "rb") as f:
                data = f.read()
            total += len(data)
            if total > MAX_BUNDLE:
                raise TensorbaseError(0, "INVALID_ARGUMENT", "the project is larger than 256 MiB: add a .tbignore")
            files[rel.replace(os.sep, "/")] = data
    return files


def upload(c: Client, data: bytes) -> str:
    """Stores a code bundle (content-addressed) and returns its obj_ id."""
    res = c.request("POST", f"/v1/workspaces/{c.need_workspace()}/uploads",
                    {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)})
    if not res.get("exists") and res.get("put_url"):
        req = urllib.request.Request(res["put_url"], data=data, method="PUT", headers={"Content-Length": str(len(data))})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                r.read()
        except urllib.error.HTTPError as e:
            raise TensorbaseError(e.code, "UPLOAD_FAILED", e.read().decode(errors="replace")[:500]) from None
    return res["object_id"]


def ensure_app(c: Client, name: str) -> str:
    ws = c.need_workspace()
    for a in c.request("GET", f"/v1/workspaces/{ws}/apps", query={"limit": 200})["items"]:
        if a["name"] == name:
            return a["id"]
    return c.request("POST", f"/v1/workspaces/{ws}/apps", {"name": name})["id"]


def module_name(path: str, root: str) -> Optional[str]:
    rel = os.path.relpath(os.path.abspath(path), root)
    if rel.startswith("..") or not rel.endswith(".py"):
        return None
    return rel[:-3].replace(os.sep, ".")


def deploy(fns: Iterable, *, client: Optional[Client] = None, quiet: bool = False) -> List[dict]:
    """Deploys decorated functions (and classes) and returns their deployments."""
    from ._app import Cls, Function

    fns = [f._fn if isinstance(f, Cls) else f for f in fns]
    for f in fns:
        if not isinstance(f, Function):
            raise TypeError(f"{f!r} is not a Tensorbase function (decorate it with @app.function or similar)")
    if not fns:
        raise ValueError("nothing to deploy")
    c = client or fns[0].app.client or default_client()
    root = os.getcwd()
    pairs = []
    for f in fns:
        mod = f.func.__module__
        path = getattr(sys.modules.get(mod), "__file__", None)
        if not path or not os.path.isfile(path):
            raise TensorbaseError(0, "FAILED_PRECONDITION",
                                  f"{f.func.__name__} is not defined in a .py file (a notebook or the REPL): move it into a file and deploy that")
        name = module_name(path, root)
        if name is None:
            raise TensorbaseError(0, "FAILED_PRECONDITION",
                                  f"{f.func.__name__} is defined in {path}, outside the current directory ({root}), which is what gets uploaded")
        pairs.append((f, name))
    groups = [(_tar_gz(directory_files(root)), pairs)]  # (bundle bytes, [(fn, module)])

    images: Dict[str, str] = {}
    out = []
    for bundle, pairs in groups:
        obj = upload(c, bundle)
        for f, module in pairs:
            m = f.manifest(module)
            app_id = ensure_app(c, m.pop("app"))
            body = {k: v for k, v in m.items() if k != "image"}
            body["code_object_id"] = obj
            spec = m.get("image")
            if spec is not None:
                key = json.dumps(spec, sort_keys=True)
                if key not in images:
                    from ._app import Image, RegistryAuth
                    ra = spec.get("registry_auth")
                    img = Image(base=spec.get("base") or "python:3.12-slim", python_packages=spec.get("python_packages") or [],
                                apt_packages=spec.get("apt_packages") or [], commands=spec.get("commands") or [],
                                env=spec.get("env") or {}, dockerfile=spec.get("dockerfile"),
                                registry_auth=RegistryAuth(**ra) if ra else None)
                    if not quiet:
                        print(f"Building the image of {f.name}…", flush=True)
                    images[key] = img.build(client=c)
                body["image_id"] = images[key]
            d = c.request("POST", f"/v1/apps/{app_id}/deployments", body)
            f._deployment_id = d["id"]
            if not quiet:
                print(f"✓ {d.get('kind', ''):<10} {d.get('name', f.name):<20} v{d.get('version', '?')}  {d.get('url') or d['id']}", flush=True)
            out.append(d)
    return out
