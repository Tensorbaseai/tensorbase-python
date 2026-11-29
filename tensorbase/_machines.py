"""Sandboxes (Firecracker microVMs for untrusted code) and desktops (computers for agents)."""

from __future__ import annotations

import base64
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Union

from ._buckets import without_buckets as _without_buckets
from ._volumes import mounts as _mounts
from ._client import Client, TensorbaseError, default_client

Egress = Union[str, Dict[str, Any], None]


def _egress(e: Egress = None, allow: Optional[Iterable[str]] = None, block_network: bool = False) -> Optional[dict]:
    """The EgressPolicy for ``egress`` ("open", "allowlist", "none" or a dict), ``allow`` (host
    names, ``*.domain`` wildcards, IPv4 addresses and CIDRs) and ``block_network`` (block all
    outbound traffic but DNS; it can be opened later)."""
    if isinstance(e, dict):
        return e
    if block_network and e not in (None, "allowlist"):
        raise ValueError("block_network cannot be combined with egress=" + repr(e))
    if e is None and allow is None and not block_network:
        return None
    if block_network and allow:
        raise ValueError("block_network blocks everything; pass allow=[...] alone to allow some destinations")
    out: Dict[str, Any] = {"mode": e or ("allowlist" if (allow is not None or block_network) else "open")}
    if out["mode"] == "allowlist":
        out["allow"] = list(allow or [])
    return out


def _resources(cpu: Optional[float], memory: Optional[int], disk: Optional[int]) -> Optional[dict]:
    r: Dict[str, Any] = {}
    if cpu is not None:
        r["cpu_millicores"] = int(cpu * 1000)
    if memory is not None:
        r["memory_mib"] = memory
    if disk is not None:
        r["disk_mib"] = disk
    return r or None


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _q(id_: str) -> str:
    return urllib.parse.quote(id_, safe="")


_PENDING = ("pending", "creating", "starting", "waking", "resuming")


def _wait_running(m, wait: float):
    """Polls until the machine leaves its starting states, or ``wait`` seconds pass. A failed
    machine raises with the reason the API gives."""
    deadline = time.monotonic() + wait
    while m.status in _PENDING and time.monotonic() < deadline:
        time.sleep(0.5)
        m.refresh()
    if m.status == "failed":
        raise TensorbaseError(0, "FAILED", f"{m.id} failed: {m.data.get('status_message') or 'no reason given'}")
    return m


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int = 0
    truncated: bool = False

    @classmethod
    def _from(cls, d: dict) -> "ExecResult":
        return cls(d.get("exit_code", 0), d.get("stdout", ""), d.get("stderr", ""), d.get("duration_ms", 0), d.get("truncated", False))


class _Files:
    def __init__(self, sbx: "Sandbox"):
        self._s = sbx

    def read(self, path: str) -> bytes:
        return self._s._client.request_raw("GET", f"/v1/sandboxes/{_q(self._s.id)}/files", query={"path": path})

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read(path).decode(encoding)

    def write(self, path: str, data: Union[str, bytes]) -> None:
        body = data.encode() if isinstance(data, str) else data
        self._s._client.request_raw("PUT", f"/v1/sandboxes/{_q(self._s.id)}/files", body, {"path": path},
                                    content_type="application/octet-stream")

    def list(self, path: str = "/") -> List[dict]:
        return self._s._client.request("GET", f"/v1/sandboxes/{_q(self._s.id)}/dir", query={"path": path})["items"]


class Sandbox:
    """A Firecracker microVM with its own kernel, for code you do not trust.

        sbx = tb.Sandbox.create(image="tensorbase/sandbox:python3.12", egress="none")
        sbx.files.write("/work/main.py", code)
        print(sbx.exec("python /work/main.py", timeout=30).stdout)
        sbx.delete()
    """

    def __init__(self, data: dict, client: Optional[Client] = None):
        self._client = client or default_client()
        self.data = data
        self.files = _Files(self)

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def status(self) -> str:
        return self.data.get("status", "")

    @classmethod
    def create(cls, image: Optional[str] = None, *, name: Optional[str] = None, cpu: Optional[float] = None,
               memory: Optional[int] = None, disk: Optional[int] = None, egress: Egress = None,
               allow: Optional[Iterable[str]] = None, block_network: bool = False, allow_list: Optional[Iterable[str]] = None,
               env: Optional[Dict[str, str]] = None,
               secrets: Optional[List[str]] = None, idle_timeout: Optional[int] = None, ttl: Optional[int] = None,
               from_snapshot: Optional[str] = None, labels: Optional[Dict[str, str]] = None, volumes=None, wait: int = 60,
               client: Optional[Client] = None) -> "Sandbox":
        """Creates a sandbox and waits up to ``wait`` seconds for it to run. ``egress`` is
        "open", "allowlist" (with ``allow``) or "none". ``block_network=True`` blocks all
        outbound traffic but DNS and can be opened later; ``allow`` (or ``allow_list``) lists host
        names, ``*.domain`` wildcards, IPv4 addresses and CIDRs. ``cpu`` is in vCPUs, ``memory``
        and ``disk`` in MiB. ``volumes`` takes Volume and CloudBucket mounts."""
        c = client or default_client()
        allow = allow if allow is not None else allow_list
        body = _clean({"image": image, "name": name, "resources": _resources(cpu, memory, disk),
                       "egress": _egress(egress, allow, block_network),
                       "env": env, "secrets": secrets, "idle_timeout_seconds": idle_timeout, "ttl_seconds": ttl,
                       "from_snapshot": from_snapshot, "labels": labels,
                       "volumes": _mounts(_without_buckets(volumes, "sandboxes"))})
        data = c.request("POST", f"/v1/workspaces/{_q(c.need_workspace())}/sandboxes", body, {"wait_seconds": min(max(int(wait), 0), 60)},
                         timeout=min(wait, 60) + 30)
        return _wait_running(cls(data, c), wait)

    @classmethod
    def get(cls, id: str, *, client: Optional[Client] = None) -> "Sandbox":
        c = client or default_client()
        return cls(c.request("GET", f"/v1/sandboxes/{_q(id)}"), c)

    @classmethod
    def list(cls, *, client: Optional[Client] = None) -> List["Sandbox"]:
        c = client or default_client()
        return [cls(d, c) for d in c.request("GET", f"/v1/workspaces/{_q(c.need_workspace())}/sandboxes")["items"]]

    def refresh(self) -> "Sandbox":
        self.data = self._client.request("GET", f"/v1/sandboxes/{_q(self.id)}")
        return self

    def exec(self, command: str, *, timeout: int = 60, cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
             stdin: Optional[str] = None) -> ExecResult:
        """Runs ``command`` with /bin/sh -lc and returns its exit code and output."""
        body = _clean({"command": command, "timeout_seconds": timeout, "cwd": cwd, "env": env, "stdin": stdin})
        return ExecResult._from(self._client.request("POST", f"/v1/sandboxes/{_q(self.id)}:exec", body, timeout=timeout + 30))

    def expose(self, port: int, *, public: bool = False) -> str:
        """Serves ``port`` at an HTTPS preview URL and returns the URL. Without ``public`` the URL
        needs ``Authorization: Bearer <API key>``."""
        return self._client.request("POST", f"/v1/sandboxes/{_q(self.id)}/ports", {"port": port, "public": public})["url"]

    expose_port = expose

    def unexpose(self, port: int) -> None:
        """Removes the preview URL of ``port`` (the app keeps running)."""
        self._client.request("DELETE", f"/v1/sandboxes/{_q(self.id)}/ports/{int(port)}")
        self.refresh()

    def list_urls(self) -> Dict[int, str]:
        """Exposed ports and their URLs."""
        return {p["port"]: p["url"] for p in self.refresh().data.get("ports") or []}

    def update_network_permissions(self, *, block_network: bool = False, allow_list: Optional[Iterable[str]] = None,
                                   egress: Egress = None) -> dict:
        """Changes the egress policy without a restart and returns it. ``block_network=True``
        blocks everything but DNS, ``allow_list=[...]`` allows only those destinations, and with
        neither the sandbox gets the open internet. Connections through the egress proxy are
        closed, so a narrower policy applies at once."""
        pol = _egress(egress, allow_list, block_network) or {"mode": "open"}
        self.data = self._client.request("PATCH", f"/v1/sandboxes/{_q(self.id)}", {"egress": pol})
        return self.data["egress"]

    def snapshot(self, name: Optional[str] = None) -> dict:
        """Saves memory and disk; start new sandboxes from it with ``from_snapshot``."""
        return self._client.request("POST", f"/v1/sandboxes/{_q(self.id)}:snapshot", _clean({"name": name}))

    def pause(self) -> "Sandbox":
        self.data = self._client.request("POST", f"/v1/sandboxes/{_q(self.id)}:pause", {})
        return self

    def resume(self) -> "Sandbox":
        self.data = self._client.request("POST", f"/v1/sandboxes/{_q(self.id)}:resume", {})
        return self

    def delete(self) -> None:
        self._client.request("DELETE", f"/v1/sandboxes/{_q(self.id)}")

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc) -> None:
        self.delete()

    def __repr__(self) -> str:
        return f"Sandbox({self.id!r}, status={self.status!r})"


class Desktop:
    """A Linux desktop with Chrome and a terminal that an agent drives with the computer-use API.

        desk = tb.Desktop.create(name="research", look={"display_name": "Research agent"})
        desk.act([{"type": "browser_open", "url": "https://example.com"}])
        png = desk.screenshot()
    """

    def __init__(self, data: dict, client: Optional[Client] = None):
        self._client = client or default_client()
        self.data = data

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def status(self) -> str:
        return self.data.get("status", "")

    @classmethod
    def create(cls, name: Optional[str] = None, *, look: Optional[dict] = None, cpu: Optional[float] = None,
               memory: Optional[int] = None, disk: Optional[int] = None, width: Optional[int] = None,
               height: Optional[int] = None, egress: Egress = None, allow: Optional[Iterable[str]] = None,
               block_network: bool = False, env: Optional[Dict[str, str]] = None, secrets: Optional[List[str]] = None,
               idle_timeout: Optional[int] = None, labels: Optional[Dict[str, str]] = None, volumes=None, wait: int = 120,
               client: Optional[Client] = None) -> "Desktop":
        c = client or default_client()
        screen = _clean({"width": width, "height": height}) or None
        body = _clean({"name": name, "look": look, "resources": _resources(cpu, memory, disk), "screen": screen,
                       "egress": _egress(egress, allow, block_network), "env": env, "secrets": secrets,
                       "idle_timeout_seconds": idle_timeout, "labels": labels,
                       "volumes": _mounts(_without_buckets(volumes, "desktops"))})
        data = c.request("POST", f"/v1/workspaces/{_q(c.need_workspace())}/desktops", body, {"wait_seconds": min(max(int(wait), 0), 60)},
                         timeout=min(wait, 60) + 30)
        return _wait_running(cls(data, c), wait)

    @classmethod
    def get(cls, id: str, *, client: Optional[Client] = None) -> "Desktop":
        c = client or default_client()
        return cls(c.request("GET", f"/v1/desktops/{_q(id)}"), c)

    @classmethod
    def list(cls, *, client: Optional[Client] = None) -> List["Desktop"]:
        c = client or default_client()
        return [cls(d, c) for d in c.request("GET", f"/v1/workspaces/{_q(c.need_workspace())}/desktops")["items"]]

    def refresh(self) -> "Desktop":
        self.data = self._client.request("GET", f"/v1/desktops/{_q(self.id)}")
        return self

    def act(self, actions: List[dict], *, screenshot: bool = False) -> dict:
        """Runs computer-use actions in order (click, type, key, scroll, browser_open, …). With
        ``screenshot=True`` the result's ``screenshot`` holds PNG bytes taken after the last one."""
        res = self._client.request("POST", f"/v1/desktops/{_q(self.id)}:act", {"actions": actions, "screenshot": screenshot})
        png = res.get("screenshot_png_base64")
        res["screenshot"] = base64.b64decode(png) if png else None
        return res

    def screenshot(self, width: Optional[int] = None) -> bytes:
        """The screen as PNG bytes (``width`` scales it down)."""
        return self._client.request_raw("GET", f"/v1/desktops/{_q(self.id)}/screenshot", query={"width": width})

    def exec(self, command: str, *, timeout: int = 60, cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> ExecResult:
        body = _clean({"command": command, "timeout_seconds": timeout, "cwd": cwd, "env": env})
        return ExecResult._from(self._client.request("POST", f"/v1/desktops/{_q(self.id)}:exec", body, timeout=timeout + 30))

    def live_url(self, *, control: bool = False) -> str:
        """A one-time, 60-second WebSocket URL for a noVNC viewer."""
        return self._client.request("POST", f"/v1/desktops/{_q(self.id)}/tickets", {"kind": "vnc", "control": control})["url"]

    def cdp_url(self) -> str:
        """A one-time Chrome DevTools Protocol URL (Puppeteer ``connect``, Playwright ``connect_over_cdp``)."""
        return self._client.request("POST", f"/v1/desktops/{_q(self.id)}/tickets", {"kind": "cdp"})["url"]

    def update_network_permissions(self, *, block_network: bool = False, allow_list: Optional[Iterable[str]] = None,
                                   egress: Egress = None) -> dict:
        """Changes the egress policy at once (see Sandbox.update_network_permissions)."""
        pol = _egress(egress, allow_list, block_network) or {"mode": "open"}
        self.data = self._client.request("PATCH", f"/v1/desktops/{_q(self.id)}", {"egress": pol})
        return self.data["egress"]

    def sleep(self) -> "Desktop":
        self.data = self._client.request("POST", f"/v1/desktops/{_q(self.id)}:sleep", {})
        return self

    def wake(self) -> "Desktop":
        self.data = self._client.request("POST", f"/v1/desktops/{_q(self.id)}:wake", {})
        return self

    def delete(self) -> None:
        self._client.request("DELETE", f"/v1/desktops/{_q(self.id)}")

    def __repr__(self) -> str:
        return f"Desktop({self.id!r}, status={self.status!r})"
