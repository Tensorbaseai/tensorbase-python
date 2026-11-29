"""Managed databases: Postgres and Redis that scale to zero."""

from __future__ import annotations

import time
import urllib.parse
from typing import Dict, List, Optional

from ._client import Client, TensorbaseError, default_client


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


class Database:
    """A managed Postgres or Redis database.

        db = tb.Database.create("web", engine="postgres")
        print(db.credentials()["url"])          # postgresql://app:…@db-….db.tensorbase.run:5432/app?sslmode=require

        @app.function(env={"DATABASE_URL": db.env_ref})   # "${{db.web.DATABASE_URL}}"
        def handler(): ...

    A database starts on its first connection and scales to zero after ``idle_timeout``
    seconds without one (``always_on=True`` keeps it running). Its data lives in the volume
    ``db-<name>``.
    """

    def __init__(self, data: dict, client: Optional[Client] = None):
        self._client = client or default_client()
        self.data = data

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def name(self) -> str:
        return self.data["name"]

    @property
    def status(self) -> str:
        return self.data.get("status", "")

    @property
    def host(self) -> str:
        return self.data["host"]

    @property
    def port(self) -> int:
        return int(self.data["port"])

    @property
    def env_ref(self) -> str:
        """The environment reference for deployments, e.g. ``${{db.web.DATABASE_URL}}``."""
        return self.data["env_ref"]

    @classmethod
    def create(cls, name: str, *, engine: str = "postgres", cpu: Optional[float] = None, memory: Optional[int] = None,
               always_on: bool = False, idle_timeout: Optional[int] = None, username: Optional[str] = None,
               database: Optional[str] = None, wait: int = 60, client: Optional[Client] = None) -> "Database":
        """Creates a database (``engine`` "postgres" or "redis") and waits up to ``wait``
        seconds for it to accept connections. ``cpu`` is in vCPUs and ``memory`` in MiB
        (default 1 vCPU, 512 MiB)."""
        c = client or default_client()
        res: Dict[str, int] = {}
        if cpu is not None:
            res["cpu_millicores"] = int(cpu * 1000)
        if memory is not None:
            res["memory_mib"] = int(memory)
        body = {k: v for k, v in {"name": name, "engine": engine, "resources": res or None, "always_on": always_on,
                                  "idle_timeout_seconds": idle_timeout, "username": username, "database": database}.items()
                if v is not None}
        data = c.request("POST", f"/v1/workspaces/{_q(c.need_workspace())}/databases", body,
                         {"wait_seconds": min(max(int(wait), 0), 60)}, timeout=min(wait, 60) + 30)
        db = cls(data, c)
        deadline = time.monotonic() + wait
        while db.status == "starting" and time.monotonic() < deadline:
            time.sleep(1)
            db.refresh()
        if db.status == "failed":
            raise TensorbaseError(0, "FAILED", f"{db.name} failed to start: {db.data.get('status_message') or 'no reason given'}")
        return db

    @classmethod
    def get(cls, name: str, *, client: Optional[Client] = None) -> "Database":
        """A database by name or ``db_`` id."""
        c = client or default_client()
        if name.startswith("db_"):
            return cls(c.request("GET", f"/v1/databases/{_q(name)}"), c)
        for db in cls.list(client=c):
            if db.name == name:
                return db
        raise TensorbaseError(404, "NOT_FOUND", f"no database named {name!r}")

    @classmethod
    def list(cls, *, client: Optional[Client] = None) -> List["Database"]:
        c = client or default_client()
        return [cls(d, c) for d in c.request("GET", f"/v1/workspaces/{_q(c.need_workspace())}/databases", query={"limit": 200})["items"]]

    def refresh(self) -> "Database":
        self.data = self._client.request("GET", f"/v1/databases/{_q(self.id)}")
        return self

    def credentials(self) -> dict:
        """host, port, username, password, database, url and env_var."""
        return self._client.request("GET", f"/v1/databases/{_q(self.id)}/credentials")

    @property
    def url(self) -> str:
        """The connection URL (includes the password)."""
        return self.credentials()["url"]

    def start(self, wait: int = 60) -> "Database":
        self.data = self._client.request("POST", f"/v1/databases/{_q(self.id)}:start", {}, {"wait_seconds": min(wait, 60)},
                                         timeout=min(wait, 60) + 30)
        return self

    def stop(self) -> "Database":
        """Scales to zero now; the next connection starts it again."""
        self.data = self._client.request("POST", f"/v1/databases/{_q(self.id)}:stop", {})
        return self

    def update(self, *, cpu: Optional[float] = None, memory: Optional[int] = None, always_on: Optional[bool] = None,
               idle_timeout: Optional[int] = None) -> "Database":
        """Changes size or mode. A new size applies when it next starts (a running database stops)."""
        res: Dict[str, int] = {}
        if cpu is not None:
            res["cpu_millicores"] = int(cpu * 1000)
        if memory is not None:
            res["memory_mib"] = int(memory)
        body = {k: v for k, v in {"resources": res or None, "always_on": always_on, "idle_timeout_seconds": idle_timeout}.items()
                if v is not None}
        self.data = self._client.request("PATCH", f"/v1/databases/{_q(self.id)}", body)
        return self

    def rotate_password(self) -> dict:
        """Sets a new password and returns the new credentials. Deployments that reference the
        database restart to pick it up."""
        return self._client.request("POST", f"/v1/databases/{_q(self.id)}:rotate-password", {})

    def delete(self, *, delete_volume: bool = False) -> None:
        """Deletes the database. Its data volume ``db-<name>`` is kept unless ``delete_volume``."""
        self._client.request("DELETE", f"/v1/databases/{_q(self.id)}", query={"delete_volume": "true" if delete_volume else None})

    def __repr__(self) -> str:
        return f"Database({self.name!r}, engine={self.data.get('engine')!r}, status={self.status!r})"
