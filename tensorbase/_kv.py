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
