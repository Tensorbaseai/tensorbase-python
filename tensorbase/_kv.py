"""Distributed queues and dicts, shared by functions, task queues, sandboxes and programs.

    import tensorbase as tb

    q = tb.Queue.from_name("jobs")
    q.put({"url": "https://…"})
    job = q.get(timeout=30)            # waits up to 30 s; None when nothing came

    d = tb.Dict.from_name("cache")
    d["model"] = {"version": 3}
    d.incr("requests")

Values are JSON, or pickled when JSON cannot carry them. Inside Tensorbase containers the
container's own token (TB_TOKEN) is used; elsewhere, your API key.
"""

from __future__ import annotations

import base64
import pickle
import time
import urllib.parse
from typing import Any, Iterator, List, Optional

from ._app import _plain
from ._client import Client, TensorbaseError, default_client

_MISSING = object()


def _item(v: Any) -> dict:
    if _plain(v):
        return {"value": v}
    return {"value_pickle": base64.b64encode(pickle.dumps(v, protocol=4)).decode()}


def _unitem(d: dict) -> Any:
    if d.get("value_pickle"):
        return pickle.loads(base64.b64decode(d["value_pickle"]))
    return d.get("value")


class _Named:
    _kind = ""

    def __init__(self, name: str, client: Optional[Client] = None):
        self.name = name
        self._c = client

    @classmethod
    def from_name(cls, name: str, *, client: Optional[Client] = None):
        """A handle; the object is created on first write."""
        return cls(name, client)

    def _client(self) -> Client:
        return self._c or default_client()

    def _path(self, suffix: str = "") -> str:
        c = self._client()
        return f"/v1/workspaces/{urllib.parse.quote(c.need_workspace())}/{self._kind}/{urllib.parse.quote(self.name)}{suffix}"

    def delete(self) -> None:
        """Delete it and everything in it."""
        self._client().request("DELETE", self._path())


class Queue(_Named):
    """A FIFO queue."""

    _kind = "queues"

    def put(self, value: Any) -> None:
        self.put_many([value])

    def put_many(self, values: List[Any]) -> None:
        for i in range(0, len(values), 1000):
            self._client().request("POST", self._path("/items"), {"items": [_item(v) for v in values[i:i + 1000]]})

    def get(self, block: bool = True, timeout: Optional[float] = None) -> Any:
        """Remove and return the first item. Blocks until one comes (or timeout seconds pass,
        then returns None); with block=False returns None at once when empty."""
        items = self.get_many(1, block=block, timeout=timeout)
        return items[0] if items else None

    def get_many(self, n: int, block: bool = True, timeout: Optional[float] = None) -> List[Any]:
        """Remove and return up to n items (waiting, like get, for the first one)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            wait = 0.0
            if block:
                wait = 55.0 if deadline is None else max(0.0, min(55.0, deadline - time.monotonic()))
            res = self._client().request("POST", self._path(":get"), query={"count": n, "wait_seconds": wait or None}, timeout=wait + 30)
            items = [_unitem(d) for d in res.get("items", [])]
            if items or not block or (deadline is not None and time.monotonic() >= deadline):
                return items

    def __len__(self) -> int:
        return int(self._client().request("GET", self._path()).get("size", 0))

    def __repr__(self) -> str:
        return f"<tb.Queue {self.name}>"


class Dict(_Named):
    """A key-value map with string keys."""

    _kind = "dicts"

    def _q(self, key: str) -> dict:
        if not isinstance(key, str):
            raise TypeError("tb.Dict keys are strings")
        return {"key": key}

    def __getitem__(self, key: str) -> Any:
        v = self.get(key, _MISSING)
        if v is _MISSING:
            raise KeyError(key)
        return v

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return _unitem(self._client().request("GET", self._path("/item"), query=self._q(key)))
        except TensorbaseError as e:
            if e.status == 404:
                return default
            raise

    def __setitem__(self, key: str, value: Any) -> None:
        self.put(key, value)

    def put(self, key: str, value: Any, *, skip_if_exists: bool = False) -> bool:
        """Store a value. With skip_if_exists, only when the key is absent; returns whether it was stored."""
        q = self._q(key)
        if skip_if_exists:
            q["if_absent"] = "true"
        try:
            self._client().request("PUT", self._path("/item"), _item(value), query=q)
            return True
        except TensorbaseError as e:
            if skip_if_exists and e.status == 409:
                return False
            raise

    def __delitem__(self, key: str) -> None:
        if self.pop(key, _MISSING) is _MISSING:
            raise KeyError(key)

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        try:
            return _unitem(self._client().request("DELETE", self._path("/item"), query=self._q(key)))
        except TensorbaseError as e:
            if e.status == 404 and default is not _MISSING:
                return default
            if e.status == 404:
                raise KeyError(key) from None
            raise

    def __contains__(self, key: str) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def incr(self, key: str, by: int = 1) -> int:
        """Add by to an integer value (0 when missing), atomically; returns the new value."""
        return int(self._client().request("POST", self._path(":increment"), {"key": key, "by": by})["value"])

    def keys(self) -> Iterator[str]:
        cursor = None
        while True:
            res = self._client().request("GET", self._path("/keys"), query={"cursor": cursor, "limit": 1000})
            yield from res.get("items", [])
            cursor = res.get("next_cursor")
            if not cursor:
                return

    def items(self) -> Iterator[tuple]:
        for k in self.keys():
            v = self.get(k, _MISSING)
            if v is not _MISSING:
                yield k, v

    def __len__(self) -> int:
        return int(self._client().request("GET", self._path()).get("size", 0))

    def __repr__(self) -> str:
        return f"<tb.Dict {self.name}>"


class Signal(_Named):
    """An event one app sends to others: ``set()`` it (with an optional value and expiry), and
    every watcher sees each set once. Watchers wait on the server (no polling).

        tb.Signal("reload-model").set({"version": 7}, ttl=600)     # in the trainer

        def reload(value):                                          # in the inference app
            load_model(value["version"])
        tb.Signal("reload-model", handler=reload)                  # a background watcher

    ``handler`` runs in a daemon thread for every set after the watcher started (not for a
    set that happened before), and when ``on_clear`` is given, ``on_clear()`` after a clear.
    The handler of a deployment runs in each of its containers.
    """

    _kind = "signals"

    def __init__(self, name: str, handler=None, *, on_clear=None, client: Optional[Client] = None):
        super().__init__(name, client)
        self._thread = None
        self._stop = False
        if handler is not None or on_clear is not None:
            self.watch_in_background(handler, on_clear=on_clear)

    @classmethod
    def from_name(cls, name: str, *, client: Optional[Client] = None) -> "Signal":
        return cls(name, client=client)

    def set(self, value: Any = None, *, ttl: Optional[float] = None) -> int:
        """Set the signal (again); ``ttl`` seconds clears it automatically. Returns its version."""
        body = _item(value) if value is not None else {}
        if ttl:
            body["ttl_seconds"] = ttl
        return int(self._client().request("POST", self._path(":set"), body)["version"])

    def clear(self) -> None:
        self._client().request("POST", self._path(":clear"), {})

    def state(self) -> dict:
        """``{"set", "version", "value"?, "set_at"?, "expires_at"?}``."""
        return self._client().request("GET", self._path())

    def is_set(self) -> bool:
        return bool(self.state().get("set"))

    def get(self, default: Any = None) -> Any:
        """The value of a set signal, else default."""
        s = self.state()
        return _unitem(s) if s.get("set") else default

    def _next(self, after: int, timeout: Optional[float]) -> Optional[dict]:
        """The state once the version passes after (None when timeout passes first)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._stop:
            wait = 55.0 if deadline is None else max(0.0, min(55.0, deadline - time.monotonic()))
            s = self._client().request("GET", self._path(), query={"after_version": after, "wait_seconds": wait}, timeout=wait + 30)
            if int(s.get("version", 0)) > after:
                return s
            if deadline is not None and time.monotonic() >= deadline:
                return None
        return None

    def wait(self, timeout: Optional[float] = None) -> Any:
        """Block until the signal is set, then return its value (at once when it is set now).
        Raises TimeoutError when timeout seconds pass first."""
        s = self.state()
        while not s.get("set"):
            s = self._next(int(s.get("version", 0)), timeout)
            if s is None:
                raise TimeoutError(f"signal {self.name!r} was not set within {timeout} s")
        return _unitem(s)

    def watch(self) -> Iterator[dict]:
        """Yields the signal's state after every set and clear from now on."""
        after = int(self.state().get("version", 0))
        while not self._stop:
            s = self._next(after, None)
            if s is None:
                return
            after = int(s["version"])
            yield s

    def watch_in_background(self, handler=None, *, on_clear=None) -> None:
        import threading
        import traceback

        def run():
            backoff = 1.0
            while not self._stop:
                try:
                    for s in self.watch():
                        backoff = 1.0
                        try:
                            if s.get("set") and handler is not None:
                                handler(_unitem(s))
                            elif not s.get("set") and on_clear is not None:
                                on_clear()
                        except Exception:  # noqa: BLE001 - a failing handler must not stop the watcher
                            traceback.print_exc()
                except Exception:  # noqa: BLE001 - network errors: try again
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)

        self._thread = threading.Thread(target=run, name=f"tb-signal-{self.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the background watcher (after its current wait)."""
        self._stop = True

    def __repr__(self) -> str:
        return f"<tb.Signal {self.name}>"
