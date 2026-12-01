"""Files a call hands back as public URLs.

    import tensorbase as tb

    @app.task_queue()
    def render(prompt):
        path = make_image(prompt)          # e.g. /tmp/out.png
        return {"url": tb.Output.save(path)}

``Output.save`` returns the URL at once. The file is copied out of the container when the call
finishes (functions, task queues, schedules) or when the response starts (endpoints, ASGI apps),
and is served until it expires: one day unless ``expires_in`` (seconds, at most seven days) says
otherwise. Anyone with the URL can download the file.

Outside a Tensorbase container (``f.local()``, tests), files go to ./tb-outputs and the URL is a
file:// URL.
"""

from __future__ import annotations

import contextvars
import mimetypes
import os
import re
import shutil
import threading
import urllib.parse
from typing import Any, List, Optional

ROOT = os.environ.get("TB_OUTPUT_DIR") or "/tmp/.tb-outputs"
MAX_OUTPUTS = 50
MAX_TOTAL_BYTES = 5 << 30
DEFAULT_EXPIRES = 86400
MAX_EXPIRES = 7 * 86400
MIN_EXPIRES = 60

_TOKEN = re.compile(r"^out_[a-z2-7]{16,64}$")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class _Sink:
    def __init__(self, base: str, token: str, root: str = ROOT):
        self.base = base.rstrip("/")
        self.token = token
        self.dir = os.path.join(root, token)
        self.items: dict = {}
        self.total = 0
        self.closed = False
        self.closed_reason = ""
        self.lock = threading.Lock()

    def manifest(self) -> List[dict]:
        with self.lock:
            return [dict(v) for v in self.items.values()]

    def close(self, reason: str) -> None:
        with self.lock:
            self.closed = True
            self.closed_reason = reason


_current: "contextvars.ContextVar[Optional[_Sink]]" = contextvars.ContextVar("tb_output_sink", default=None)


def token_of(base: str) -> Optional[str]:
    tok = base.rstrip("/").rsplit("/", 1)[-1]
    return tok if _TOKEN.match(tok) else None


class _Handle:
    def __init__(self, sink: _Sink, token: contextvars.Token):
        self.sink = sink
        self.token = token


def begin(base: str) -> Optional[_Handle]:
    """Starts collecting outputs for the running call (the runner calls this)."""
    tok = token_of(base or "")
    if not tok:
        return None
    sink = _Sink(base, tok)
    return _Handle(sink, _current.set(sink))


def current() -> Optional[_Sink]:
    return _current.get()


def end(handle: Optional[_Handle]) -> List[dict]:
    """Stops collecting and returns what was saved (the runner calls this). Safe to call from
    another task or context than begin's (ASGI servers may send from a child task)."""
    if handle is None:
        return []
    try:
        _current.reset(handle.token)
    except ValueError:
        pass  # another context: the call's own context ends with its task
    handle.sink.close("the call has finished")
    return handle.sink.manifest()


def path_of(token: str, name: str, root: str = ROOT) -> Optional[str]:
    """The local file of a saved output, or None for names that are not ours."""
    if not _TOKEN.match(token or "") or not name or name != _clean_name(name):
        return None
    return os.path.join(root, token, name)


def _clean_name(name: str) -> str:
    name = _UNSAFE.sub("_", os.path.basename(str(name))).lstrip(".")[:120]
    return name or "output"


def _unique(items: dict, name: str) -> str:
    if name not in items:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    for i in range(2, 10000):
        cand = f"{stem}-{i}.{ext}" if ext else f"{stem}-{i}"
        if cand not in items:
            return cand
    raise RuntimeError("too many outputs with the same name")


class Output:
    """Saves a file (a path, bytes or a binary file object) and returns its public URL."""

    @staticmethod
    def save(data: Any, name: Optional[str] = None, *, content_type: Optional[str] = None,
             expires_in: Optional[int] = None) -> str:
        sink = _current.get()
        local = sink is None and not os.environ.get("TB_CONTAINER")
        if sink is None and not local:
            raise RuntimeError("tb.Output.save works only while a call is running (a function, task, schedule, "
                               "endpoint or ASGI request)")
        if name is None:
            if isinstance(data, (str, os.PathLike)):
                name = os.path.basename(os.fspath(data))
            else:
                name = getattr(data, "name", None) or "output"
                name = os.path.basename(str(name))
        clean = _clean_name(name)
        ctype = content_type or mimetypes.guess_type(clean)[0] or "application/octet-stream"
        expires = DEFAULT_EXPIRES if expires_in is None else max(MIN_EXPIRES, min(MAX_EXPIRES, int(expires_in)))
        if local:
            out_dir = os.path.abspath("tb-outputs")
            os.makedirs(out_dir, exist_ok=True)
            dest = os.path.join(out_dir, clean)
            _write(data, dest)
            return "file://" + urllib.parse.quote(dest)
        with sink.lock:
            if sink.closed:
                raise RuntimeError("tb.Output.save was called too late: " + sink.closed_reason +
                                   " (endpoints and ASGI apps must save outputs before the response starts)")
            if len(sink.items) >= MAX_OUTPUTS:
                raise RuntimeError(f"a call can save at most {MAX_OUTPUTS} outputs")
            clean = _unique(sink.items, clean)
            sink.items[clean] = None  # reserve the name
        os.makedirs(sink.dir, mode=0o700, exist_ok=True)
        dest = os.path.join(sink.dir, clean)
        try:
            size = _write(data, dest)
        except BaseException:
            with sink.lock:
                sink.items.pop(clean, None)
            raise
        with sink.lock:
            if sink.total + size > MAX_TOTAL_BYTES:
                sink.items.pop(clean, None)
                os.unlink(dest)
                raise RuntimeError("the outputs of one call are limited to 5 GiB")
            sink.total += size
            sink.items[clean] = {"name": clean, "size": size, "content_type": ctype, "expires_in": expires}
        return sink.base + "/" + urllib.parse.quote(clean)


def _write(data: Any, dest: str) -> int:
    if isinstance(data, (bytes, bytearray, memoryview)):
        with open(dest, "wb") as f:
            f.write(data)
    elif isinstance(data, (str, os.PathLike)):
        src = os.fspath(data)
        if not os.path.isfile(src):
            raise FileNotFoundError(src)
        shutil.copyfile(src, dest)
    elif hasattr(data, "read"):
        with open(dest, "wb") as f:
            shutil.copyfileobj(data, f, 1 << 20)
    else:
        raise TypeError("Output.save takes a path, bytes or a binary file object")
    return os.path.getsize(dest)
