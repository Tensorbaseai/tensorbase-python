"""Minimal HTTP client for the Tensorbase API (standard library only)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

CONFIG_PATH = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "tensorbase", "config.json")


class TensorbaseError(Exception):
    """An API error: ``code`` is the canonical code (NOT_FOUND, …), ``status`` the HTTP status."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code} ({status}): {message}")
        self.status = status
        self.code = code
        self.message = message


def _file_config() -> dict:
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class Client:
    """Talks to the gateway. Settings come from arguments, then TB_API_URL / TB_TOKEN /
    TB_WORKSPACE, then ~/.config/tensorbase/config.json (written by ``tb login``)."""

    def __init__(self, api_url: Optional[str] = None, token: Optional[str] = None, workspace: Optional[str] = None,
                 timeout: float = 330):
        cfg = _file_config()
        self.api_url = (api_url or os.environ.get("TB_API_URL") or cfg.get("api_url") or "https://gateway.tensorbase.ai").rstrip("/")
        self.token = token or os.environ.get("TB_TOKEN") or os.environ.get("TB_API_KEY") or cfg.get("token") or ""
        self.workspace = workspace or os.environ.get("TB_WORKSPACE") or cfg.get("workspace") or ""
        self.timeout = timeout

    def request(self, method: str, path: str, body: Any = None, query: Optional[dict] = None, timeout: Optional[float] = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        raw = self.request_raw(method, path, data, query, timeout, "application/json" if body is not None else None)
        return json.loads(raw) if raw else None

    def request_raw(self, method: str, path: str, data: Optional[bytes] = None, query: Optional[dict] = None,
                    timeout: Optional[float] = None, content_type: Optional[str] = None) -> bytes:
        """Sends ``data`` as is and returns the response body as bytes (files, screenshots)."""
        with self.open(method, path, data, query, timeout, content_type) as res:
            return res.read()

    def open(self, method: str, path: str, data: Any = None, query: Optional[dict] = None,
             timeout: Optional[float] = None, content_type: Optional[str] = None, length: Optional[int] = None):
        """Like request_raw, but returns the open response to stream from. ``data`` may be a file
        object (pass ``length``)."""
        url = self.api_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        headers = {"Accept": "application/json, */*", "User-Agent": "tensorbase-python"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if content_type:
            headers["Content-Type"] = content_type
        if length is not None:
            headers["Content-Length"] = str(length)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                err = json.loads(raw)["error"]
                raise TensorbaseError(err.get("status", e.code), err.get("code", "UNKNOWN"), err.get("message", "")) from None
            except (ValueError, KeyError, TypeError):
                raise TensorbaseError(e.code, "HTTP_ERROR", raw.decode(errors="replace")[:500]) from None
        except urllib.error.URLError as e:
            raise TensorbaseError(0, "UNAVAILABLE", f"cannot reach {self.api_url}: {e.reason}") from None

    def need_workspace(self) -> str:
        if not self.workspace:
            raise TensorbaseError(0, "FAILED_PRECONDITION", "no workspace: set TB_WORKSPACE or run `tb login`")
        return self.workspace


_default: Optional[Client] = None


def default_client() -> Client:
    global _default
    if _default is None:
        _default = Client()
    return _default
