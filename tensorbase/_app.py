"""Apps, decorators and handles for deployed functions."""

from __future__ import annotations

import concurrent.futures
import functools
import inspect
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

from ._client import Client, TensorbaseError, default_client
from ._buckets import CloudBucket, CloudBucketConfig, bucket_mounts as _bucket_mounts, without_buckets as _without_buckets
from ._volumes import Volume, mounts as _mounts

IN_CONTAINER = os.environ.get("TB_CONTAINER") == "1"


@dataclass
class Image:
    """A container image built once per spec (hash) by the platform.

    ``Image(python_packages=["numpy"])`` extends ``python:3.12-slim``; ``Image(dockerfile=...)``
    builds a Dockerfile instead.
    """

    base: str = "python:3.12-slim"
    python_packages: List[str] = field(default_factory=list)
    apt_packages: List[str] = field(default_factory=list)
    commands: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    dockerfile: Optional[str] = None

    def add_python_packages(self, *pkgs: str) -> "Image":
        return Image(self.base, self.python_packages + list(pkgs), self.apt_packages, self.commands, self.env, self.dockerfile)

    def add_apt_packages(self, *pkgs: str) -> "Image":
        return Image(self.base, self.python_packages, self.apt_packages + list(pkgs), self.commands, self.env, self.dockerfile)

    def add_commands(self, *cmds: str) -> "Image":
        return Image(self.base, self.python_packages, self.apt_packages, self.commands + list(cmds), self.env, self.dockerfile)

    def with_env(self, **env: str) -> "Image":
        return Image(self.base, self.python_packages, self.apt_packages, self.commands, {**self.env, **env}, self.dockerfile)

    def spec(self) -> dict:
        return {"base": self.base, "python_packages": self.python_packages, "apt_packages": self.apt_packages,
                "commands": self.commands, "env": self.env, "dockerfile": self.dockerfile}

    def is_plain(self) -> bool:
        """A stock python image with nothing added: no build needed."""
        return (self.dockerfile is None and not self.python_packages and not self.apt_packages and not self.commands
                and not self.env and self.base.startswith("python:3.") and self.base.endswith("-slim"))


@dataclass
class Secret:
    """A workspace secret exposed to the function as an environment variable of the same name."""

    name: str


def _runtime_of(image: Optional[Image]) -> str:
    if image and image.base.startswith("python:3.") and image.base.endswith("-slim"):
        return "python" + image.base[len("python:"):-len("-slim")]
    return "python{}.{}".format(*sys.version_info[:2]) if sys.version_info[:2] in ((3, 10), (3, 11), (3, 12), (3, 13)) else "python3.12"


class Task:
    """A queued call. ``result()`` waits for it."""

    def __init__(self, data: dict, client: Client):
        self._data = data
        self._client = client

    @property
    def id(self) -> str:
        return self._data["id"]

    @property
    def status(self) -> str:
        return self._data["status"]

    def refresh(self, wait: int = 0) -> "Task":
        self._data = self._client.request("GET", f"/v1/tasks/{self.id}", query={"wait_seconds": wait or None}, timeout=wait + 30)
        return self

    def result(self, timeout: Optional[float] = None) -> Any:
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.status not in ("succeeded", "failed", "cancelled", "timed_out"):
            left = 60 if deadline is None else max(0, min(60, deadline - time.monotonic()))
            if deadline is not None and left == 0:
                raise TimeoutError(f"task {self.id} is still {self.status}")
            self.refresh(int(left) or 1)
        if self.status != "succeeded":
            err = self._data.get("error") or {}
            raise RemoteError(err.get("type", self.status), err.get("message", self.status), err.get("traceback", ""))
        return self._data.get("result")

    def cancel(self) -> "Task":
        self._data = self._client.request("POST", f"/v1/tasks/{self.id}:cancel")
        return self

    def __repr__(self) -> str:
        return f"<Task {self.id} {self.status}>"


class RemoteError(Exception):
    """The remote function raised. ``traceback`` is the remote traceback."""

    def __init__(self, type_: str, message: str, traceback: str = ""):
        super().__init__(f"{type_}: {message}")
        self.type = type_
        self.traceback = traceback


def _mib(v) -> int:
    """Memory in MiB: a number of MiB, or a string such as "512Mi", "4Gi", "2G" or "1024"."""
    if isinstance(v, (int, float)):
        return int(v)
    t = str(v).strip()
    units = {"ki": 1 / 1024, "mi": 1, "gi": 1024, "ti": 1024 * 1024, "k": 1000 / 1024 / 1024, "m": 1000 * 1000 / 1024 / 1024,
             "g": 1000 ** 3 / 1024 / 1024, "": 1}
    num = t.rstrip("KkMmGgTtIi")
    unit = t[len(num):].lower()
    if unit not in units or not num:
        raise ValueError(f"memory {v!r}: use MiB (512) or a size like '512Mi' or '4Gi'")
    return int(float(num) * units[unit])


class Function:
    """A decorated function. Call it to run locally; ``.remote()`` runs the deployed version."""

    def __init__(self, func: Callable, kind: str, app: "App", options: dict):
        functools.update_wrapper(self, func)
        self.__tb_func__ = func
        self.__tb_kind__ = kind
        self.func = func
        self.kind = kind
        self.app = app
        self.options = options
        self.name = options.get("name") or func.__name__.replace("_", "-").lower()
        self._deployment_id: Optional[str] = None

    @classmethod
    def lookup(cls, app: str, name: str, *, client: Optional[Client] = None) -> "Function":
        """A handle to a deployed function without importing its code:
        ``tb.Function.lookup("hello", "square").remote(7)``."""
        def not_local(*_a, **_k):
            raise TypeError(f"{app}/{name} was looked up; call .remote(), .map() or .spawn()")
        not_local.__name__ = not_local.__qualname__ = name
        fn = cls(not_local, "function", App(app, client=client), {"name": name})
        dep = fn._client().request("GET", f"/v1/deployments/{fn.deployment_id()}")
        fn.kind = fn.__tb_kind__ = dep.get("kind", "function")
        return fn

    @property
    def app_name(self) -> str:
        if not self.app.implicit:
            return self.app.name
        mod = self.func.__module__
        if mod == "__main__":
            mod = os.path.splitext(os.path.basename(getattr(sys.modules["__main__"], "__file__", "app") or "app"))[0]
        return mod.split(".")[-1].replace("_", "-").lower()

    def __call__(self, *args, **kwargs):
        return self.func(*args, **kwargs)

    def local(self, *args, **kwargs):
        return self.func(*args, **kwargs)

    # ---- deployment manifest (read by `tb deploy`) ----

    def manifest(self, module: str) -> dict:
        o = self.options
        image: Optional[Image] = o.get("image")
        resources = {"cpu_millicores": int(float(o.get("cpu", 1)) * 1000), "memory_mib": _mib(o.get("memory", 1024))}
        if o.get("gpu"):
            resources["gpu"] = o["gpu"]
            resources["gpu_count"] = int(o.get("gpu_count", 1))
        m = {
            "app": self.app_name, "name": self.name, "kind": self.kind, "handler": f"{module}:{self.func.__name__}",
            "runtime": _runtime_of(image), "resources": resources,
            "autoscaling": {k: o[k] for k in ("min_containers", "max_containers", "concurrency", "keep_warm_seconds") if o.get(k) is not None},
            "timeout_seconds": int(o.get("timeout", 300)), "retries": int(o.get("retries", 0)),
            "env": dict(o.get("env") or {}),
            "secrets": [s.name if isinstance(s, Secret) else str(s) for s in (o.get("secrets") or [])],
            "volumes": _mounts(_without_buckets(o.get("volumes"))) or [],
            "auth": "public" if o.get("public") else "api_key",
            "routes": list(o.get("routes") or []),
        }
        if self.kind == "schedule":
            m["schedule"] = o["cron"]
        if o.get("callback_url"):
            m["callback_url"] = str(o["callback_url"])
        buckets = _bucket_mounts(o.get("volumes"))
        if buckets:
            m["buckets"] = buckets
        from ._machines import _egress
        allow = o.get("allow") if o.get("allow") is not None else o.get("allow_list")
        egress = _egress(o.get("egress"), allow, bool(o.get("block_network")))
        if egress is not None:
            m["egress"] = egress
        if image is not None and not image.is_plain():
            m["image"] = image.spec()
        return m

    # ---- remote calls ----

    def _client(self) -> Client:
        return self.app.client or default_client()

    def deployment_id(self) -> str:
        if self._deployment_id:
            return self._deployment_id
        c = self._client()
        ws = c.need_workspace()
        apps = c.request("GET", f"/v1/workspaces/{ws}/apps", query={"limit": 200})["items"]
        app = next((a for a in apps if a["name"] == self.app_name), None)
        if app is None:
            raise TensorbaseError(404, "NOT_FOUND", f"app {self.app_name!r} is not deployed (tb deploy)")
        deps = c.request("GET", f"/v1/apps/{app['id']}/deployments", query={"limit": 200})["items"]
        dep = next((d for d in deps if d["name"] == self.name), None)
        if dep is None:
            raise TensorbaseError(404, "NOT_FOUND", f"{self.name!r} is not deployed in app {self.app_name!r} (tb deploy)")
        self._deployment_id = dep["id"]
        return dep["id"]

    def remote(self, *args, **kwargs) -> Any:
        """Run the deployed function and return its result (raises RemoteError on failure)."""
        if self.kind not in ("function", "task_queue", "schedule"):
            raise TypeError(f"{self.kind} deployments are called at their URL")
        inv = self._client().request("POST", f"/v1/deployments/{self.deployment_id()}:invoke", {"args": list(args), "kwargs": kwargs},
                                     timeout=int(self.options.get("timeout", 300)) + 60)
        if inv["status"] != "succeeded":
            err = inv.get("error") or {}
            raise RemoteError(err.get("type", inv["status"]), err.get("message", ""), err.get("traceback", ""))
        return inv.get("result")

    def map(self, inputs: Iterable[Any], *, max_workers: int = 32, return_exceptions: bool = False) -> List[Any]:
        """Call the function once per input, in parallel, and return results in order. Tuples are
        spread as positional arguments, dicts as keyword arguments."""
        items = list(inputs)

        def one(x):
            try:
                if isinstance(x, tuple):
                    return self.remote(*x)
                if isinstance(x, dict):
                    return self.remote(**x)
                return self.remote(x)
            except Exception as e:  # noqa: BLE001
                if return_exceptions:
                    return e
                raise

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(items) or 1))) as pool:
            return list(pool.map(one, items))

    def spawn(self, *args, **kwargs) -> Task:
        """Queue a call and return a Task (task queues, or any function asynchronously).

        To get a signed POST when the task finishes, deploy with ``callback_url=...`` or use
        :meth:`spawn_with_callback`; verify it with :func:`tensorbase.webhooks.verify`.
        """
        return self._spawn(None, args, kwargs)

    def spawn_with_callback(self, callback_url: str, *args, **kwargs) -> Task:
        """Like :meth:`spawn`, but POST the finished task to ``callback_url`` (instead of the
        deployment's ``callback_url``)."""
        return self._spawn(callback_url, args, kwargs)

    def _spawn(self, callback_url: Optional[str], args, kwargs) -> Task:
        body = {"args": list(args), "kwargs": kwargs}
        if callback_url:
            body["callback_url"] = callback_url
        t = self._client().request("POST", f"/v1/deployments/{self.deployment_id()}/tasks", body)
        return Task(t, self._client())

    put = spawn

    @property
    def url(self) -> Optional[str]:
        return self._client().request("GET", f"/v1/deployments/{self.deployment_id()}").get("url")


class App:
    """Groups functions that deploy together. ``App("name")``; decorators register functions."""

    def __init__(self, name: Optional[str] = None, *, image: Optional[Image] = None, secrets: Optional[list] = None,
                 client: Optional[Client] = None):
        # Without a name, the app is named after the file that defines its functions.
        self.implicit = name is None and not os.environ.get("TB_APP")
        name = name or os.environ.get("TB_APP") or "app"
        self.name = name.replace("_", "-").lower()
        self.image = image
        self.secrets = secrets or []
        self.client = client
        self.functions: Dict[str, Function] = {}

    def _decorator(self, kind: str, func: Optional[Callable], options: dict):
        def wrap(f: Callable) -> Function:
            opts = dict(options)
            if opts.get("image") is None and self.image is not None:
                opts["image"] = self.image
            if self.secrets:
                opts["secrets"] = list(self.secrets) + list(opts.get("secrets") or [])
            fn = Function(f, kind, self, opts)
            self.functions[fn.name] = fn
            return fn
        return wrap(func) if func is not None else wrap

    def function(self, func=None, **options):
        """A function called with ``.remote()`` / ``.map()`` (Lambda-style)."""
        return self._decorator("function", func, options)

    def endpoint(self, func=None, **options):
        """An HTTP endpoint: the JSON body (or query) is passed as keyword arguments."""
        return self._decorator("endpoint", func, options)

    def asgi(self, func=None, **options):
        """An ASGI app (FastAPI, Starlette…): decorate a function that returns the app."""
        return self._decorator("asgi", func, options)

    def task_queue(self, func=None, **options):
        """A task queue: ``.put()`` / ``.spawn()`` enqueue; containers scale with queue depth."""
        return self._decorator("task_queue", func, options)

    def schedule(self, cron: str, **options):
        """Run on a cron expression (UTC), e.g. ``@app.schedule("*/5 * * * *")``."""
        return self._decorator("schedule", None, {**options, "cron": cron})


_default_app: Optional[App] = None


def _app() -> App:
    global _default_app
    if _default_app is None:
        _default_app = App()
    return _default_app


def function(func=None, **options):
    return _app().function(func, **options)


def endpoint(func=None, **options):
    return _app().endpoint(func, **options)


def asgi(func=None, **options):
    return _app().asgi(func, **options)


def task_queue(func=None, **options):
    return _app().task_queue(func, **options)


def schedule(cron: str, **options):
    return _app().schedule(cron, **options)


def functions_in(module) -> List[Function]:
    """Every decorated function defined at the top level of a module."""
    seen, out = set(), []
    for _, v in inspect.getmembers(module):
        if isinstance(v, Function) and id(v) not in seen:
            seen.add(id(v))
            out.append(v)
    return out
