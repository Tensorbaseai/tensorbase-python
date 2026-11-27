"""Volumes: durable files shared by functions, sandboxes and desktops."""

from __future__ import annotations

import os
import shutil
import urllib.parse
from typing import Dict, Iterator, List, Optional, Union

from ._client import Client, TensorbaseError, default_client


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


class Volume:
    """A workspace volume.

    Mount it into functions, sandboxes and desktops::

        @app.function(volumes=[tb.Volume("models", "/models")])
        def predict(x): ...

        tb.Sandbox.create(volumes=[tb.Volume("models", "/models", read_only=True)])

    or work with its files from anywhere::

        vol = tb.Volume.create("models")          # or tb.Volume("models")
        vol.write_file("config.json", b"{}")
        vol.put_file("weights.bin", "out/weights.bin")
        vol.listdir("out")
        vol.read_file("out/weights.bin")

    Workloads that mount a volume see API changes within seconds, and their own changes are
    committed every 30 seconds and when they stop or pause. When two writers change the same
    file, the last commit wins.
    """

    def __init__(self, name: str, mount_path: str = "", *, read_only: bool = False, client: Optional[Client] = None):
        self.name = name
        self.mount_path = mount_path
        self.read_only = read_only
        self._client = client
        self._id: Optional[str] = name if name.startswith("vol_") else None

    def __repr__(self) -> str:
        return f"Volume({self.name!r}" + (f", {self.mount_path!r}" if self.mount_path else "") + ")"

    def __eq__(self, other) -> bool:
        return isinstance(other, Volume) and (self.name, self.mount_path, self.read_only) == (other.name, other.mount_path, other.read_only)

    def mount(self) -> dict:
        """The mount entry for a sandbox or desktop."""
        if not self.mount_path:
            raise ValueError(f"{self!r} needs a mount_path to be mounted")
        d = {"volume": self.name, "mount_path": self.mount_path}
        if self.read_only:
            d["read_only"] = True
        return d

    # ---------- management ----------

    @property
    def client(self) -> Client:
        return self._client or default_client()

    @classmethod
    def create(cls, name: str, *, exist_ok: bool = True, client: Optional[Client] = None) -> "Volume":
        c = client or default_client()
        try:
            data = c.request("POST", f"/v1/workspaces/{_q(c.need_workspace())}/volumes", {"name": name})
        except TensorbaseError as e:
            if e.status == 409 and exist_ok:
                return cls(name, client=c)
            raise
        v = cls(name, client=c)
        v._id = data["id"]
        return v

    @classmethod
    def list(cls, *, client: Optional[Client] = None) -> List[dict]:
        c = client or default_client()
        return c.request("GET", f"/v1/workspaces/{_q(c.need_workspace())}/volumes")["items"]

    @property
    def id(self) -> str:
        if self._id is None:
            for v in Volume.list(client=self.client):
                if v["name"] == self.name:
                    self._id = v["id"]
                    break
            else:
                raise TensorbaseError(404, "NOT_FOUND", f"volume {self.name} not found")
        return self._id

    def _path(self, suffix: str = "") -> str:
        return f"/v1/volumes/{_q(self.id)}{suffix}"

    def info(self) -> dict:
        """Size, file count, version and whether running workloads mount it."""
        return self.client.request("GET", self._path())

    def delete(self) -> None:
        """Deletes the volume and every file in it."""
        self.client.request("DELETE", self._path())

    # ---------- files ----------

    def listdir(self, path: str = "", *, recursive: bool = False) -> List[dict]:
        """Entries under ``path``: dicts with path, size_bytes, is_dir, mode, modified_at."""
        res = self.client.request("GET", self._path("/files"), query={"prefix": path.strip("/"), "recursive": str(recursive).lower()})
        return res["items"]

    def iterdir(self, path: str = "") -> Iterator[str]:
        for e in self.listdir(path):
            yield e["path"]

    def exists(self, path: str) -> bool:
        path = path.strip("/")
        parent = os.path.dirname(path)
        return any(e["path"] == path for e in self.listdir(parent))

    def read_file(self, path: str) -> bytes:
        return self.client.request_raw("GET", self._path("/content"), query={"path": path})

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        return self.read_file(path).decode(encoding)

    def write_file(self, path: str, data: Union[str, bytes], *, mode: Optional[int] = None) -> dict:
        if isinstance(data, str):
            data = data.encode()
        q = {"path": path, "mode": None if mode is None else format(mode, "o")}
        with self.client.open("PUT", self._path("/content"), data, q, content_type="application/octet-stream", length=len(data)) as res:
            import json
            return json.loads(res.read())

    def put_file(self, local_path: str, path: Optional[str] = None) -> dict:
        """Uploads a local file (streamed) to ``path`` (default: its base name)."""
        path = path or os.path.basename(local_path)
        size = os.path.getsize(local_path)
        mode = os.stat(local_path).st_mode & 0o777
        with open(local_path, "rb") as f, self.client.open("PUT", self._path("/content"), f, {"path": path, "mode": format(mode, "o")},
                                                           timeout=3600, content_type="application/octet-stream", length=size) as res:
            import json
            return json.loads(res.read())

    def put_directory(self, local_dir: str, path: str = "") -> int:
        """Uploads a local directory tree under ``path``; returns the number of files."""
        n = 0
        for root, _dirs, files in os.walk(local_dir):
            for name in files:
                src = os.path.join(root, name)
                if not os.path.isfile(src) or os.path.islink(src):
                    continue
                rel = os.path.relpath(src, local_dir).replace(os.sep, "/")
                self.put_file(src, f"{path.strip('/')}/{rel}".lstrip("/"))
                n += 1
        return n

    def get_file(self, path: str, local_path: Optional[str] = None) -> str:
        """Downloads a file (streamed) and returns the local path."""
        local_path = local_path or os.path.basename(path.rstrip("/"))
        os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
        tmp = local_path + ".tb-part"
        with self.client.open("GET", self._path("/content"), None, {"path": path}, timeout=3600) as res, open(tmp, "wb") as f:
            shutil.copyfileobj(res, f, 1 << 20)
        os.replace(tmp, local_path)
        return local_path

    def get_directory(self, path: str = "", local_dir: str = ".") -> int:
        """Downloads everything under ``path`` into ``local_dir``; returns the number of files."""
        prefix = path.strip("/")
        n = 0
        for e in self.listdir(prefix, recursive=True):
            rel = e["path"][len(prefix):].lstrip("/") if prefix else e["path"]
            dst = os.path.join(local_dir, *rel.split("/"))
            if e["is_dir"]:
                os.makedirs(dst, exist_ok=True)
            else:
                self.get_file(e["path"], dst)
                n += 1
        return n

    def mkdir(self, path: str) -> dict:
        return self.client.request("POST", self._path("/directories"), {"path": path})

    def remove(self, path: str, *, recursive: bool = False) -> None:
        """Deletes a file, or a directory with ``recursive=True``."""
        self.client.request("DELETE", self._path("/files"), query={"path": path, "recursive": str(recursive).lower()})


def mounts(volumes) -> Optional[List[dict]]:
    """Accepts a list of Volume, or a {mount_path: Volume | name} mapping."""
    if not volumes:
        return None
    if isinstance(volumes, dict):
        out = []
        for path, v in volumes.items():
            name = v.name if isinstance(v, Volume) else str(v)
            ro = v.read_only if isinstance(v, Volume) else False
            out.append(Volume(name, path, read_only=ro).mount())
        return out
    return [v.mount() for v in volumes]
