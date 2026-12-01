"""Apps, decorators and handles for deployed functions."""

from __future__ import annotations

import base64
import concurrent.futures
import functools
import inspect
import json
import math
import os
import pickle
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Union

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


def _plain(v, depth: int = 0) -> bool:
    """True when JSON carries v exactly (no tuples, sets, bytes, objects or non-string keys)."""
    if depth > 64:
        return False
    if v is None or isinstance(v, (bool, int, str)):
        return True
    if isinstance(v, float):
        return math.isfinite(v)
    if type(v) is list:
        return all(_plain(x, depth + 1) for x in v)
    if type(v) is dict:
        return all(isinstance(k, str) and _plain(x, depth + 1) for k, x in v.items())
    return False


def _call_body(args, kwargs, method: Optional[str] = None) -> dict:
    """An InvokeRequest: plain JSON arguments travel as JSON, anything else (numpy arrays,
    dataclasses, bytes, tuples…) pickled. Results come back pickled when they are not plain JSON."""
    body: dict = {"accept_pickle": True}
    args = list(args)
    if _plain(args) and _plain(kwargs):
        body["args"], body["kwargs"] = args, dict(kwargs)
    else:
        body["pickle"] = base64.b64encode(pickle.dumps((tuple(args), dict(kwargs)), protocol=4)).decode()
    if method:
        body["method"] = method
    return body


def _value(d: dict, key: str) -> Any:
    """d[key], or the unpickled d[key + "_pickle"]. The pickle comes from the workspace's own
    deployment, which only callers with access to the workspace can reach."""
    raw = d.get(key + "_pickle")
    if raw:
        return pickle.loads(base64.b64decode(raw))
    return d.get(key)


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
        return _value(self._data, "result")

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
        functools.update_wrapper(self, func, updated=() if inspect.isclass(func) else functools.WRAPPER_UPDATES)
        self.__tb_func__ = func
        self.__tb_kind__ = kind
        self.func = func
        self.kind = kind
        self.app = app
        self.options = options
        self.name = options.get("name") or func.__name__.replace("_", "-").lower()
        self._deployment_id: Optional[str] = None
        self._local_start: Any = _UNSET

    @property
    def __tb_on_start__(self) -> Optional[Callable]:
        """Runs once per container before the first call; handlers that take ``context`` get its
        return value as ``context.on_start_value``."""
        return self.options.get("on_start")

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
        return self.local(*args, **kwargs)

    def local(self, *args, **kwargs):
        on_start = self.options.get("on_start")
        if on_start is not None and "context" not in kwargs and "context" in _params(self.func):
            if self._local_start is _UNSET:
                self._local_start = on_start()
            kwargs["context"] = _LocalContext(self._local_start)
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
        if o.get("memory_snapshot"):
            m["memory_snapshot"] = True
        if o.get("capacity"):
            m["capacity"] = str(o["capacity"])  # performance, shared or spot
        if o.get("pool"):
            m["pool"] = str(o["pool"])  # a compute pool of the workspace (its own servers)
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
        return self._invoke(args, kwargs, None)

    def remote_gen(self, *args, **kwargs) -> Iterator[Any]:
        """Run the deployed function and yield what its generator yields, as it yields it. A
        function that returns instead of yielding produces one item."""
        return self._stream(args, kwargs, None)

    def _check_invokable(self) -> None:
        if self.kind not in ("function", "task_queue", "schedule"):
            raise TypeError(f"{self.kind} deployments are called at their URL")

    def _invoke(self, args, kwargs, method: Optional[str]) -> Any:
        self._check_invokable()
        inv = self._client().request("POST", f"/v1/deployments/{self.deployment_id()}:invoke", _call_body(args, kwargs, method),
                                     timeout=int(self.options.get("timeout", 300)) + 60)
        if inv["status"] != "succeeded":
            err = inv.get("error") or {}
            raise RemoteError(err.get("type", inv["status"]), err.get("message", ""), err.get("traceback", ""))
        return _value(inv, "result")

    def _stream(self, args, kwargs, method: Optional[str]) -> Iterator[Any]:
        self._check_invokable()
        body = dict(_call_body(args, kwargs, method), stream=True)
        res = self._client().open("POST", f"/v1/deployments/{self.deployment_id()}:invoke", json.dumps(body).encode(),
                                  timeout=int(self.options.get("timeout", 300)) + 60, content_type="application/json")
        with res:
            for line in res:
                if not line.strip():
                    continue
                ev = json.loads(line)
                t = ev.get("type")
                if t == "item":
                    yield _value(ev, "value")
                elif t == "error":
                    err = ev.get("error") or {}
                    raise RemoteError(err.get("type", "Error"), err.get("message", ""), err.get("traceback", ""))
                elif t == "done":
                    return

    def map(self, inputs: Iterable[Any], *, max_workers: int = 32, return_exceptions: bool = False) -> List[Any]:
        """Call the function once per input, in parallel, and return results in order. Tuples are
        spread as positional arguments, dicts as keyword arguments."""
        return self._map(inputs, None, max_workers, return_exceptions)

    def _map(self, inputs, method, max_workers, return_exceptions) -> List[Any]:
        items = list(inputs)

        def one(x):
            try:
                if isinstance(x, tuple):
                    return self._invoke(x, {}, method)
                if isinstance(x, dict):
                    return self._invoke((), x, method)
                return self._invoke((x,), {}, method)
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

    def _spawn(self, callback_url: Optional[str], args, kwargs, method: Optional[str] = None) -> Task:
        body = _call_body(args, kwargs, method)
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

    def cls(self, user_cls=None, **options):
        """A class deployed as one function: one instance per container. ``@tb.enter`` methods
        set it up (load a model once), ``@tb.exit`` methods run on shutdown, and callers pick a
        ``@tb.method``: ``Model().predict.remote(x)``. Takes the options of ``@app.function``."""
        def wrap(c):
            opts = dict(options)
            if opts.get("image") is None and self.image is not None:
                opts["image"] = self.image
            if self.secrets:
                opts["secrets"] = list(self.secrets) + list(opts.get("secrets") or [])
            k = Cls(c, self, opts)
            self.functions[k.name] = k._fn
            return k
        return wrap(user_cls) if user_cls is not None else wrap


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


def cls(user_cls=None, **options):
    return _app().cls(user_cls, **options)


def functions_in(module) -> List[Function]:
    """Every decorated function (and class) defined at the top level of a module."""
    seen, out = set(), []
    for _, v in inspect.getmembers(module):
        if isinstance(v, Cls):
            v = v._fn
        if isinstance(v, Function) and id(v) not in seen:
            seen.add(id(v))
            out.append(v)
    return out


# ---------------------------------------------------------------- classes and hooks

_UNSET = object()


def _params(f) -> set:
    try:
        return set(inspect.signature(f).parameters)
    except (TypeError, ValueError):
        return set()


class _LocalContext:
    def __init__(self, value):
        self.on_start_value = value
        self.container_id = ""
        self.deployment_id = ""


def enter(func=None, *, snap: bool = False):
    """Marks a method of a ``@app.cls`` class to run once when a container starts, before it
    takes calls. With ``memory_snapshot=True``, ``snap=True`` hooks run before the snapshot (load
    weights into memory) and ``snap=False`` hooks after every restore (open connections, move
    weights to the GPU)."""
    def mark(f):
        f.__tb_enter__ = {"snap": bool(snap)}
        return f
    return mark(func) if func is not None else mark


def exit(func=None):  # noqa: A001 - tb.exit mirrors tb.enter
    """Marks a method of a ``@app.cls`` class to run when its container stops."""
    def mark(f):
        f.__tb_exit__ = True
        return f
    return mark(func) if func is not None else mark


def method(func=None):
    """Marks a method of a ``@app.cls`` class as callable remotely. Without any ``@tb.method``,
    every public method is."""
    def mark(f):
        f.__tb_method__ = True
        return f
    return mark(func) if func is not None else mark


class Cls:
    """A class deployed with ``@app.cls``. ``Model()`` is a handle: ``Model().predict.remote(x)``
    calls the deployed method, ``.local(x)`` runs it here (after the enter hooks)."""

    def __init__(self, user_cls, app: "App", options: dict):
        functools.update_wrapper(self, user_cls, updated=())
        self.__tb_cls__ = user_cls
        self.cls = user_cls
        self._fn = Function(user_cls, "function", app, options)
        self.name = self._fn.name

    @classmethod
    def lookup(cls, app: str, name: str, *, client: Optional[Client] = None) -> "Cls":
        """A handle to a deployed class without importing its code:
        ``tb.Cls.lookup("models", "model")().predict.remote(x)``."""
        fn = Function.lookup(app, name, client=client)
        k = cls.__new__(cls)
        k.__tb_cls__ = None
        k.cls = None
        k._fn = fn
        k.name = fn.name
        return k

    def __call__(self) -> "_Instance":
        return _Instance(self)

    def deployment_id(self) -> str:
        return self._fn.deployment_id()

    def manifest(self, module: str) -> dict:
        return self._fn.manifest(module)


class _Instance:
    def __init__(self, k: Cls):
        self._cls = k
        self._local = None

    def __getattr__(self, name: str) -> "_Method":
        if name.startswith("_"):
            raise AttributeError(name)
        user = self._cls.cls
        if user is not None and not callable(getattr(user, name, None)):
            raise AttributeError(f"{user.__name__} has no method {name!r}")
        return _Method(self, name)

    def _local_instance(self):
        if self._local is None:
            user = self._cls.cls
            if user is None:
                raise TypeError("a looked-up class can only be called remotely")
            inst = user()
            for klass in reversed(user.__mro__):
                for n, v in vars(klass).items():
                    if callable(v) and getattr(v, "__tb_enter__", None) is not None:
                        getattr(inst, n)()
            self._local = inst
        return self._local


class _Method:
    def __init__(self, inst: _Instance, name: str):
        self._inst = inst
        self.name = name

    @property
    def _fn(self) -> Function:
        return self._inst._cls._fn

    def remote(self, *args, **kwargs) -> Any:
        return self._fn._invoke(args, kwargs, self.name)

    def remote_gen(self, *args, **kwargs) -> Iterator[Any]:
        return self._fn._stream(args, kwargs, self.name)

    def map(self, inputs: Iterable[Any], *, max_workers: int = 32, return_exceptions: bool = False) -> List[Any]:
        return self._fn._map(inputs, self.name, max_workers, return_exceptions)

    def spawn(self, *args, **kwargs) -> Task:
        return self._fn._spawn(None, args, kwargs, self.name)

    def local(self, *args, **kwargs) -> Any:
        return getattr(self._inst._local_instance(), self.name)(*args, **kwargs)

    __call__ = local
