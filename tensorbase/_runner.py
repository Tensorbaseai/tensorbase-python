"""Tensorbase container runtime.

Runs inside every Python function, endpoint, ASGI app, task queue and schedule container (and
deployment shells). It imports the user's handler and serves it over HTTP/1.1 on TB_LISTEN
(``tcp:0.0.0.0:8000`` or ``unix:/tb/run/http.sock``). The worker agent connects to it; the
container itself never connects to the platform.

Routes:
  GET    /__tb/health            200 once the handler is loaded and its setup hooks have run
  POST   /__tb/invoke            {"args", "kwargs", "method"?, "pickle"?, "accept_pickle"?, "stream"?}
                                 -> {"result" | "result_pickle" | "error", "duration_ms", "outputs"}
                                 stream: NDJSON lines {"item"|"item_pickle"}…, then {"done"} or {"error"}
  GET    /__tb/outputs/T/NAME    a file the call saved with tb.Output (the gateway copies it out)
  DELETE /__tb/outputs/T         forget a call's outputs
  POST   /__tb/snapshot          prepare for a memory snapshot: stop listening until SIGUSR1
  GET    /__tb/shell             (TB_KIND=shell) a WebSocket attached to a shell in a PTY
  *      anything else           kind=endpoint: the function is called with the JSON body (or query)
                                 as kwargs; kind=asgi: the ASGI application (HTTP and WebSocket),
                                 or for @tb.realtime handlers a WebSocket where every message is
                                 one call (POST: one message, one answer)

Handlers are functions or classes. A class deployment is instantiated once per container; its
@tb.enter methods run before the container takes calls (with a memory snapshot, enter(snap=True)
runs before the snapshot and enter(snap=False) after every restore), @tb.exit methods run on
shutdown, and calls pick a @tb.method by name.

Only the standard library is used, so any Python 3.9+ image works.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import hashlib
import importlib
import inspect
import json
import math
import os
import pickle
import signal
import struct
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import _output, _schema

KIND = os.environ.get("TB_KIND", "function")
HANDLER = os.environ.get("TB_HANDLER", "")
LISTEN = os.environ.get("TB_LISTEN", "tcp:0.0.0.0:8000")
CONCURRENCY = max(1, int(os.environ.get("TB_CONCURRENCY", "1") or 1))
CODE_DIR = os.environ.get("TB_CODE_DIR", "/code")
MEMORY_SNAPSHOT = os.environ.get("TB_MEMORY_SNAPSHOT") == "1"
MAX_BODY = 64 << 20
MAX_WS_MESSAGE = 64 << 20
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PICKLE_PROTOCOL = 4

_pool = ThreadPoolExecutor(max_workers=max(CONCURRENCY, 1), thread_name_prefix="tb-call")
_target = None  # the user's callable or ASGI app
_methods: dict = {}  # class deployments: method name -> bound method
_default_method = None
_on_start_value = None
_has_on_start = False
_realtime = False  # @tb.realtime: _target is called once per WebSocket message
_in_schema = None  # inputs=: the handler gets one validated instance
_out_schema = None  # outputs=: results are validated and sent as JSON
_late_hooks: list = []  # enter(snap=False) hooks, run before the first call after start or restore
_late_done = True
_late_lock = None
_exit_hooks: list = []
_ready = False
_load_error = None
_server = None
_conns: set = set()
_inflight = 0
_snapshotting = False

STATUS_TEXT = {101: "Switching Protocols", 200: "OK", 201: "Created", 204: "No Content", 400: "Bad Request",
               403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large",
               426: "Upgrade Required", 500: "Internal Server Error", 503: "Service Unavailable"}


def _log(msg: str) -> None:
    print(f"[tensorbase] {msg}", file=sys.stderr, flush=True)


class Context:
    """Passed as ``context`` to handlers that take it when the deployment has ``on_start``."""

    def __init__(self, on_start_value):
        self.on_start_value = on_start_value
        self.container_id = os.environ.get("TB_CONTAINER_ID", "")
        self.deployment_id = os.environ.get("TB_DEPLOYMENT_ID", "")


class CallError(Exception):
    def __init__(self, type_: str, message: str):
        super().__init__(message)
        self.type = type_


# ---------------------------------------------------------------- loading

def _resolve():
    if CODE_DIR and CODE_DIR not in sys.path:
        sys.path.insert(0, CODE_DIR)
    if CODE_DIR and os.path.isdir(CODE_DIR):
        os.chdir(CODE_DIR)
    mod_name, _, attr = HANDLER.partition(":")
    if not mod_name or not attr:
        raise RuntimeError(f"TB_HANDLER must be module:function, got {HANDLER!r}")
    if mod_name.endswith(".py"):
        mod_name = mod_name[:-3].replace("/", ".")
    obj = importlib.import_module(mod_name)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def _members(cls, marker: str) -> list:
    """(name, function) of the class's methods carrying marker, in definition order."""
    seen: dict = {}
    for klass in reversed(cls.__mro__):
        for name, v in vars(klass).items():
            f = v.__func__ if isinstance(v, (staticmethod, classmethod)) else v
            if callable(f) and getattr(f, marker, None) is not None:
                seen.pop(name, None)
                seen[name] = f
            elif name in seen:
                seen.pop(name)  # overridden without the marker
    return list(seen.items())


async def _run_hook(fn, *args):
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    res = await asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *args))
    if inspect.isawaitable(res):
        res = await res
    return res


async def _load():
    global _target, _methods, _default_method, _on_start_value, _has_on_start, _late_hooks, _late_done, _ready, _realtime
    global _in_schema, _out_schema
    if KIND == "shell":
        _ready = True
        return
    obj = _resolve()
    cls = getattr(obj, "__tb_cls__", None)
    if cls is None and inspect.isclass(obj):
        cls = obj
    early, late = [], []
    if cls is not None:
        inst = cls()
        for name, f in _members(cls, "__tb_enter__"):
            (late if f.__tb_enter__.get("snap") is False and MEMORY_SNAPSHOT else early).append(getattr(inst, name))
        for name, _ in _members(cls, "__tb_exit__"):
            _exit_hooks.append(getattr(inst, name))
        marked = _members(cls, "__tb_method__")
        if not marked:
            hooks ={n for n, _ in _members(cls, "__tb_enter__")} | {n for n, _ in _members(cls, "__tb_exit__")}
            marked = [(n, f) for n, f in inspect.getmembers(cls, inspect.isfunction) if not n.startswith("_") and n not in hooks]
        _methods = {n: getattr(inst, n) for n, _ in marked}
        if not _methods:
            raise RuntimeError(f"class {cls.__name__} has no methods to call (mark them with @tb.method)")
        _default_method = next(iter(_methods)) if len(_methods) == 1 else None
        if KIND == "asgi":
            _target = _methods[_default_method or next(iter(_methods))]()
    else:
        func = getattr(obj, "__tb_func__", obj)
        _in_schema = getattr(obj, "__tb_inputs__", None)
        _out_schema = getattr(obj, "__tb_outputs__", None)
        on_start = getattr(obj, "__tb_on_start__", None)
        if on_start is not None:
            _has_on_start = True
            early.insert(0, ("on_start", on_start))
        if KIND == "asgi" and getattr(obj, "__tb_kind__", "") == "realtime":
            _realtime = True
        elif KIND == "asgi":
            # @asgi decorates a factory that returns the app; a bare ASGI app is accepted too.
            if getattr(obj, "__tb_kind__", "") == "asgi" or _is_factory(func):
                func = func()
        _target = func
    for hook in early:
        if isinstance(hook, tuple):
            _on_start_value = await _run_hook(hook[1])
        else:
            await _run_hook(hook)
    _late_hooks = late
    _late_done = not late
    _ready = True


async def _run_late_hooks():
    """enter(snap=False) hooks of a memory-snapshotted container, once per start or restore."""
    global _late_done
    if _late_done:
        return
    async with _late_lock:
        if _late_done:
            return
        for hook in _late_hooks:
            await _run_hook(hook)
        _late_done = True


def _is_factory(f) -> bool:
    try:
        params = [p for p in inspect.signature(f).parameters.values()
                  if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return False
    return len(params) == 0


def _wants_context(fn) -> bool:
    try:
        return "context" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------- values

def _default(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        try:
            return b.decode()
        except UnicodeDecodeError:
            return base64.b64encode(b).decode()
    if isinstance(v, (set, frozenset)):
        return list(v)
    if hasattr(v, "model_dump"):
        return v.model_dump()
    if hasattr(v, "tolist"):  # numpy arrays and scalars
        return v.tolist()
    if hasattr(v, "__dict__"):
        return {k: x for k, x in vars(v).items() if not k.startswith("_")}
    return repr(v)


def _jsonable(v):
    """v as JSON can carry it (lossy for values that are not plain JSON)."""
    if _plain(v):
        return v
    try:
        return json.loads(json.dumps(v, default=_default))
    except (TypeError, ValueError):
        return repr(v)


def _plain(v, depth=0) -> bool:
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


def _encode(v, accept_pickle: bool, key: str) -> dict:
    if accept_pickle and not _plain(v):
        try:
            return {key + "_pickle": base64.b64encode(pickle.dumps(v, protocol=PICKLE_PROTOCOL)).decode()}
        except Exception as e:  # noqa: BLE001 - fall back to JSON for unpicklable values
            _log(f"cannot pickle the {key} ({type(e).__name__}: {e}); sending it as JSON")
    return {key: _jsonable(v)}


def _error(e: BaseException) -> dict:
    if isinstance(e, _schema.ValidationError):
        return {"type": "ValidationError" if e.what == "input" else "OutputValidationError", "message": str(e),
                "traceback": "", "details": e.errors}
    return {"type": getattr(e, "type", None) or type(e).__name__, "message": str(e),
            "traceback": "" if isinstance(e, CallError) else "".join(traceback.format_exception(type(e), e, e.__traceback__))}


def _inputs(payload: dict):
    if payload.get("pickle"):
        try:
            args, kwargs = pickle.loads(base64.b64decode(payload["pickle"]))
        except Exception as e:  # noqa: BLE001
            raise CallError("BadInput", f"cannot unpickle the arguments: {type(e).__name__}: {e}") from None
        return list(args or []), dict(kwargs or {})
    return payload.get("args") or [], payload.get("kwargs") or {}


def _pick(method):
    """The callable a call runs: a class method by name, or the function."""
    if _methods:
        name = method or _default_method
        if not name:
            raise CallError("MethodNotFound", "this class has several methods; name one: " + ", ".join(sorted(_methods)))
        fn = _methods.get(name)
        if fn is None:
            raise CallError("MethodNotFound", f"no method {name!r}; methods: " + ", ".join(sorted(_methods)))
        return fn
    if method:
        raise CallError("MethodNotFound", "this deployment is a function, not a class; it has no methods")
    return _target


def _schema_inputs(args, kwargs):
    """The call's arguments as one validated inputs instance (plus context, if given)."""
    rest = {k: v for k, v in kwargs.items() if k != "context"}
    if len(args) == 1 and not rest:
        data = args[0]
    elif not args:
        data = rest
    else:
        raise _schema.ValidationError([{"loc": "", "msg": "pass the input fields as keyword arguments or one object"}])
    extra = {"context": kwargs["context"]} if "context" in kwargs else {}
    return [_schema.validate(_in_schema, data)], extra


async def _call(fn, args, kwargs):
    """Calls fn (sync functions on the call pool) and returns (result, context)."""
    await _run_late_hooks()
    schema_fn = fn is _target and not _methods
    if schema_fn and _in_schema is not None:
        args, kwargs = _schema_inputs(args, kwargs)
    if _has_on_start and not _methods and "context" not in kwargs and _wants_context(fn):
        kwargs = dict(kwargs, context=Context(_on_start_value))
    ctx = contextvars.copy_context()
    if inspect.iscoroutinefunction(fn):
        res = await fn(*args, **kwargs)
    else:
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(_pool, functools.partial(ctx.run, fn, *args, **kwargs))
        if inspect.isawaitable(res):
            res = await res
    if schema_fn and _out_schema is not None and not _is_gen(res):
        res = _schema.dump(_out_schema, res)
    return res, ctx


_END = object()


def _next(gen):
    try:
        return next(gen)
    except StopIteration:
        return _END


async def _items(res, ctx):
    """Yields the items of a generator result (sync generators advance on the call pool)."""
    if inspect.isasyncgen(res):
        async for x in res:
            yield x
        return
    loop = asyncio.get_running_loop()
    while True:
        x = await loop.run_in_executor(_pool, ctx.run, _next, res)
        if x is _END:
            return
        yield x


def _is_gen(v) -> bool:
    return inspect.isgenerator(v) or inspect.isasyncgen(v)


# ---------------------------------------------------------------- HTTP/1.1

class Request:
    def __init__(self, method, target, version, headers, body):
        self.method = method
        self.target = target
        self.version = version
        self.headers = headers  # list of (lower-name, value)
        self.body = body
        path, _, query = target.partition("?")
        self.path = urllib.parse.unquote(path)
        self.raw_path = path
        self.query = query

    def header(self, name, default=""):
        name = name.lower()
        for k, v in self.headers:
            if k == name:
                return v
        return default

    def is_websocket(self) -> bool:
        return (self.method == "GET" and self.header("upgrade").lower() == "websocket"
                and "upgrade" in self.header("connection").lower())


async def _read_request(reader: asyncio.StreamReader):
    line = await reader.readline()
    if not line:
        return None
    try:
        method, target, version = line.decode("latin-1").rstrip("\r\n").split(" ", 2)
    except ValueError:
        raise ValueError("bad request line")
    headers = []
    while True:
        h = await reader.readline()
        if h in (b"\r\n", b"\n", b""):
            break
        k, _, v = h.decode("latin-1").partition(":")
        headers.append((k.strip().lower(), v.strip()))
    req = Request(method, target, version, headers, b"")
    te = req.header("transfer-encoding").lower()
    if "chunked" in te:
        chunks = []
        size_total = 0
        while True:
            size_line = await reader.readline()
            size = int(size_line.split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                break
            size_total += size
            if size_total > MAX_BODY:
                raise OverflowError
            chunks.append(await reader.readexactly(size))
            await reader.readline()
        req.body = b"".join(chunks)
    else:
        n = int(req.header("content-length", "0") or 0)
        if n > MAX_BODY:
            raise OverflowError
        if n:
            req.body = await reader.readexactly(n)
    return req


def _head(status, headers, keep_alive):
    lines = [f"HTTP/1.1 {status} {STATUS_TEXT.get(status, 'Status')}"]
    names = set()
    for k, v in headers:
        lines.append(f"{k}: {v}")
        names.add(k.lower())
    if "connection" not in names:
        lines.append("Connection: " + ("keep-alive" if keep_alive else "close"))
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _respond(writer, status, body: bytes, content_type="application/json", keep_alive=True, extra=()):
    headers = [("Content-Type", content_type), ("Content-Length", str(len(body)))] + list(extra)
    writer.write(_head(status, headers, keep_alive) + body)
    await writer.drain()


class _Chunked:
    """A chunked response body."""

    def __init__(self, writer):
        self.writer = writer

    async def write(self, data: bytes):
        if data:
            self.writer.write(b"%x\r\n%s\r\n" % (len(data), data))
            await self.writer.drain()

    async def end(self):
        self.writer.write(b"0\r\n\r\n")
        await self.writer.drain()


def _json(v) -> bytes:
    return json.dumps(v, default=repr).encode()


def _outputs_header(items) -> list:
    return [("X-Tb-Outputs", json.dumps(items, separators=(",", ":")))] if items else []


# ---------------------------------------------------------------- invoke

async def _handle_invoke(req, writer, keep_alive):
    try:
        payload = json.loads(req.body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("the body must be a JSON object")
    except ValueError as e:
        return await _respond(writer, 400, _json({"error": {"type": "BadRequest", "message": str(e)}}), keep_alive=keep_alive)
    accept_pickle = bool(payload.get("accept_pickle"))
    stream = bool(payload.get("stream"))
    sink = _output.begin(req.header("x-tb-output-base"))
    start = time.monotonic()
    if stream:
        return await _invoke_stream(payload, writer, keep_alive, accept_pickle, sink, start)
    try:
        args, kwargs = _inputs(payload)
        res, ctx = await _call(_pick(payload.get("method")), args, kwargs)
        if _is_gen(res):
            res = [x async for x in _items(res, ctx)]
        body = _encode(res, accept_pickle, "result")
    except BaseException as e:  # noqa: BLE001 - user code may raise anything
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        if not isinstance(e, CallError):
            traceback.print_exc()
        body = {"error": _error(e)}
    body["duration_ms"] = int((time.monotonic() - start) * 1000)
    body["outputs"] = _output.end(sink)
    await _respond(writer, 200, _json(body), keep_alive=keep_alive)


async def _invoke_stream(payload, writer, keep_alive, accept_pickle, sink, start):
    writer.write(_head(200, [("Content-Type", "application/x-ndjson"), ("Transfer-Encoding", "chunked")], keep_alive))
    out = _Chunked(writer)
    last = None
    try:
        args, kwargs = _inputs(payload)
        res, ctx = await _call(_pick(payload.get("method")), args, kwargs)
        if _is_gen(res):
            async for x in _items(res, ctx):
                await out.write(_json(_encode(x, accept_pickle, "item")) + b"\n")
        else:
            await out.write(_json(_encode(res, accept_pickle, "item")) + b"\n")
        last = {"done": True}
    except (ConnectionError, asyncio.CancelledError):
        _output.end(sink)
        raise
    except BaseException as e:  # noqa: BLE001
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        if not isinstance(e, CallError):
            traceback.print_exc()
        last = {"error": _error(e)}
    last["duration_ms"] = int((time.monotonic() - start) * 1000)
    last["outputs"] = _output.end(sink)
    await out.write(_json(last) + b"\n")
    await out.end()


async def _handle_outputs(req, writer, keep_alive):
    parts = req.path.split("/")  # "", "__tb", "outputs", token, name?
    token = parts[3] if len(parts) > 3 else ""
    if req.method == "DELETE" and len(parts) == 4:
        d = _output.path_of(token, "x")
        if d:
            import shutil
            shutil.rmtree(os.path.dirname(d), ignore_errors=True)
        return await _respond(writer, 204, b"", keep_alive=keep_alive)
    path = _output.path_of(token, parts[4]) if req.method == "GET" and len(parts) == 5 else None
    if not path or not os.path.isfile(path):
        return await _respond(writer, 404, _json({"error": "no such output"}), keep_alive=keep_alive)
    size = os.path.getsize(path)
    writer.write(_head(200, [("Content-Type", "application/octet-stream"), ("Content-Length", str(size))], keep_alive))
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()


# ---------------------------------------------------------------- endpoints

async def _handle_endpoint(req, writer, keep_alive):
    kwargs = {}
    if req.body:
        try:
            parsed = json.loads(req.body)
        except ValueError:
            return await _respond(writer, 400, _json({"error": "the request body must be JSON"}), keep_alive=keep_alive)
        if isinstance(parsed, dict):
            kwargs = parsed
        else:
            kwargs = {"body": parsed}
    elif req.query:
        kwargs = {k: v[0] if len(v) == 1 else v for k, v in urllib.parse.parse_qs(req.query).items()}
    sink = _output.begin(req.header("x-tb-output-base"))
    try:
        result, ctx = await _call(_pick(None), [], kwargs)
    except _schema.ValidationError as e:
        _output.end(sink)
        if e.what == "output":
            traceback.print_exc()
            return await _respond(writer, 500, _json({"error": str(e), "details": e.errors}), keep_alive=keep_alive)
        return await _respond(writer, 422, _json({"error": str(e), "details": e.errors}), keep_alive=keep_alive)
    except TypeError as e:
        traceback.print_exc()
        _output.end(sink)
        return await _respond(writer, 400, _json({"error": str(e)}), keep_alive=keep_alive)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        _output.end(sink)
        return await _respond(writer, 500, _json({"error": _error(e)["message"]}), keep_alive=keep_alive)
    extra = _outputs_header(_output.end(sink))
    if _is_gen(result):
        # A generator streams: str and bytes items as they are, anything else as JSON lines.
        writer.write(_head(200, [("Content-Type", "text/plain; charset=utf-8"), ("Transfer-Encoding", "chunked")] + extra, keep_alive))
        out = _Chunked(writer)
        try:
            async for x in _items(result, ctx):
                if isinstance(x, str):
                    x = x.encode()
                elif not isinstance(x, (bytes, bytearray)):
                    x = _json(_jsonable(x)) + b"\n"
                await out.write(bytes(x))
        except (ConnectionError, asyncio.CancelledError):
            raise
        except Exception:  # noqa: BLE001 - the status is sent; end the stream
            traceback.print_exc()
        await out.end()
        return
    if isinstance(result, bytes):
        return await _respond(writer, 200, result, "application/octet-stream", keep_alive, extra)
    if isinstance(result, str):
        return await _respond(writer, 200, result.encode(), "text/plain; charset=utf-8", keep_alive, extra)
    await _respond(writer, 200, _json(_jsonable(result)), keep_alive=keep_alive, extra=extra)


# ---------------------------------------------------------------- ASGI (HTTP)

def _scope_base(req, client, server, typ):
    return {
        "type": typ, "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": req.version.split("/")[-1] if "/" in req.version else "1.1",
        "path": req.path, "raw_path": req.raw_path.encode(), "query_string": req.query.encode(),
        "root_path": "", "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in req.headers],
        "client": client, "server": server,
    }


async def _handle_asgi(req, writer, keep_alive, client, server):
    await _run_late_hooks()
    scope = _scope_base(req, client, server, "http")
    scope["method"] = req.method
    scope["scheme"] = req.header("x-forwarded-proto", "http")
    body_sent = False
    state = {"started": False, "chunked": False, "done": False}
    sink = _output.begin(req.header("x-tb-output-base"))

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": req.body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        t = message["type"]
        if t == "http.response.start":
            headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in message.get("headers", [])]
            headers += _outputs_header(_output.end(sink) if sink is not None else [])
            names = {k.lower() for k, _ in headers}
            if "content-length" not in names:
                headers.append(("Transfer-Encoding", "chunked"))
                state["chunked"] = True
            writer.write(_head(message["status"], headers, keep_alive))
            state["started"] = True
        elif t == "http.response.body":
            body = message.get("body", b"")
            more = message.get("more_body", False)
            if state["chunked"]:
                if body:
                    writer.write(b"%x\r\n%s\r\n" % (len(body), body))
                if not more:
                    writer.write(b"0\r\n\r\n")
            else:
                writer.write(body)
            if not more:
                state["done"] = True
            await writer.drain()

    try:
        await _target(scope, receive, send)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        if not state["started"]:
            _output.end(sink)
            return await _respond(writer, 500, b"Internal Server Error", "text/plain", keep_alive)
        raise
    finally:
        if not state["started"]:
            _output.end(sink)
    if not state["started"]:
        await _respond(writer, 500, b"ASGI app sent no response", "text/plain", keep_alive)
    elif not state["done"]:
        if state["chunked"]:
            writer.write(b"0\r\n\r\n")
        await writer.drain()


# ---------------------------------------------------------------- WebSocket (RFC 6455)

class WebSocketClosed(Exception):
    def __init__(self, code=1005):
        super().__init__(code)
        self.code = code


class WebSocket:
    """The server side of a WebSocket on an upgraded connection."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.closed = False
        self.close_sent = False

    @staticmethod
    def accept_key(key: str) -> str:
        return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()

    def _frame(self, opcode: int, payload: bytes) -> bytes:
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
        return head + payload

    async def send(self, data) -> None:
        if self.close_sent:
            raise WebSocketClosed(1006)
        if isinstance(data, str):
            self.writer.write(self._frame(0x1, data.encode()))
        else:
            self.writer.write(self._frame(0x2, bytes(data)))
        await self.writer.drain()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.close_sent:
            return
        self.close_sent = True
        try:
            self.writer.write(self._frame(0x8, struct.pack("!H", code) + reason.encode()[:120]))
            await self.writer.drain()
        except (ConnectionError, RuntimeError):
            pass

    async def _read_frame(self):
        b1, b2 = await self.reader.readexactly(2)
        fin, opcode = b1 & 0x80, b1 & 0x0F
        masked, n = b2 & 0x80, b2 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", await self.reader.readexactly(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
        if n > MAX_WS_MESSAGE:
            await self.close(1009)
            raise WebSocketClosed(1009)
        mask = await self.reader.readexactly(4) if masked else None
        payload = await self.reader.readexactly(n) if n else b""
        if mask:
            payload = bytes(c ^ mask[i & 3] for i, c in enumerate(payload)) if n < 4096 else _unmask(payload, mask)
        return bool(fin), opcode, payload

    async def receive(self):
        """The next message: str (text) or bytes (binary). Raises WebSocketClosed."""
        parts, kind = [], None
        while True:
            try:
                fin, opcode, payload = await self._read_frame()
            except (asyncio.IncompleteReadError, ConnectionError):
                self.closed = True
                raise WebSocketClosed(1006) from None
            if opcode == 0x8:  # close
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                self.closed = True
                await self.close(code if code not in (1005, 1006) else 1000)
                raise WebSocketClosed(code)
            if opcode == 0x9:  # ping
                if not self.close_sent:
                    self.writer.write(self._frame(0xA, payload))
                    await self.writer.drain()
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2):
                kind, parts = opcode, [payload]
            elif opcode == 0x0 and kind is not None:
                parts.append(payload)
            else:
                await self.close(1002)
                raise WebSocketClosed(1002)
            if sum(len(p) for p in parts) > MAX_WS_MESSAGE:
                await self.close(1009)
                raise WebSocketClosed(1009)
            if fin:
                data = b"".join(parts)
                if kind == 0x1:
                    try:
                        return data.decode()
                    except UnicodeDecodeError:
                        await self.close(1007)
                        raise WebSocketClosed(1007) from None
                return data


def _unmask(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ key).to_bytes(n, "big")


def _handshake(req, subprotocol=None, headers=()) -> bytes:
    lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: Upgrade",
             "Sec-WebSocket-Accept: " + WebSocket.accept_key(req.header("sec-websocket-key"))]
    if subprotocol:
        lines.append("Sec-WebSocket-Protocol: " + subprotocol)
    for k, v in headers:
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


async def _handle_asgi_websocket(req, reader, writer, client, server):
    await _run_late_hooks()
    if not req.header("sec-websocket-key") or req.header("sec-websocket-version") != "13":
        return await _respond(writer, 426, b"WebSocket version 13 required", "text/plain", False, [("Sec-WebSocket-Version", "13")])
    scope = _scope_base(req, client, server, "websocket")
    proto = req.header("x-forwarded-proto", "http")
    scope["scheme"] = "wss" if proto == "https" else "ws"
    scope["subprotocols"] = [p.strip() for p in req.header("sec-websocket-protocol").split(",") if p.strip()]
    ws = WebSocket(reader, writer)
    state = {"accepted": False, "connected": False, "denied": False}

    async def receive():
        if not state["connected"]:
            state["connected"] = True
            return {"type": "websocket.connect"}
        if not state["accepted"] or ws.closed or ws.close_sent:
            return {"type": "websocket.disconnect", "code": 1006}
        try:
            data = await ws.receive()
        except WebSocketClosed as e:
            return {"type": "websocket.disconnect", "code": e.code}
        if isinstance(data, str):
            return {"type": "websocket.receive", "text": data}
        return {"type": "websocket.receive", "bytes": data}

    async def send(message):
        t = message["type"]
        if t == "websocket.accept":
            if state["accepted"] or state["denied"]:
                raise RuntimeError("websocket.accept sent twice")
            hdrs = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in message.get("headers", [])]
            writer.write(_handshake(req, message.get("subprotocol"), hdrs))
            await writer.drain()
            state["accepted"] = True
        elif t == "websocket.send":
            if not state["accepted"]:
                raise RuntimeError("websocket.send before websocket.accept")
            if message.get("bytes") is not None:
                await ws.send(message["bytes"])
            else:
                await ws.send(message.get("text") or "")
        elif t == "websocket.close":
            if not state["accepted"]:
                if not state["denied"]:
                    state["denied"] = True
                    await _respond(writer, 403, b"Forbidden", "text/plain", False)
            else:
                await ws.close(message.get("code", 1000), message.get("reason") or "")
        elif t == "websocket.http.response.start":
            state["denied"] = True
            hdrs = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in message.get("headers", [])]
            writer.write(_head(message["status"], hdrs + [("Transfer-Encoding", "chunked")], False))
        elif t == "websocket.http.response.body":
            body = message.get("body", b"")
            if body:
                writer.write(b"%x\r\n%s\r\n" % (len(body), body))
            if not message.get("more_body"):
                writer.write(b"0\r\n\r\n")
            await writer.drain()

    try:
        await _target(scope, receive, send)
    except (ConnectionError, WebSocketClosed):
        pass
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        if state["accepted"]:
            await ws.close(1011)
        elif not state["denied"]:
            await _respond(writer, 500, b"Internal Server Error", "text/plain", False)
        return
    if state["accepted"]:
        await ws.close(1000)
    elif not state["denied"]:
        await _respond(writer, 403, b"Forbidden", "text/plain", False)


# ---------------------------------------------------------------- realtime (@tb.realtime)

def _message_in(data):
    """A WebSocket message or POST body as the handler sees it: JSON text decoded, other text
    as str, binary as bytes."""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    try:
        return json.loads(data)
    except ValueError:
        return data


def _message_out(v):
    """A handler's answer as a message: str as text, bytes as binary, anything else as JSON."""
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v)
    if isinstance(v, str):
        return v
    return json.dumps(_jsonable(v))


async def _realtime_call(msg, send):
    """Calls the handler with one message and sends each answer (a generator answers several
    times; None answers nothing)."""
    result, ctx = await _call(_target, [msg], {})
    if _is_gen(result):
        async for x in _items(result, ctx):
            if x is not None:
                await send(_message_out(x))
    elif result is not None:
        await send(_message_out(result))


async def _handle_realtime(req, reader, writer):
    """One WebSocket: messages are handled one at a time, in order. A handler error is sent as
    {"error": {"type", "message"}} and the connection stays open."""
    await _run_late_hooks()
    if not req.header("sec-websocket-key") or req.header("sec-websocket-version") != "13":
        return await _respond(writer, 426, b"WebSocket version 13 required", "text/plain", False, [("Sec-WebSocket-Version", "13")])
    protos = [p.strip() for p in req.header("sec-websocket-protocol").split(",") if p.strip()]
    writer.write(_handshake(req, protos[0] if protos else None))
    await writer.drain()
    ws = WebSocket(reader, writer)
    try:
        while True:
            try:
                data = await ws.receive()
            except WebSocketClosed:
                return
            try:
                await _realtime_call(_message_in(data), ws.send)
            except (ConnectionError, WebSocketClosed):
                return
            except Exception as e:  # noqa: BLE001 - report it and keep the connection
                traceback.print_exc()
                err = _error(e)
                await ws.send(json.dumps({"error": {"type": err["type"], "message": err["message"]}}))
    finally:
        await ws.close(1000)


async def _handle_realtime_http(req, writer, keep_alive):
    """POST: the body is one message and the answers are the response (several are NDJSON lines)."""
    if req.method != "POST":
        return await _respond(writer, 426, _json({"error": "connect with a WebSocket, or POST one message"}), keep_alive=keep_alive,
                              extra=[("Upgrade", "websocket")])
    await _run_late_hooks()
    out = []

    async def collect(m):
        out.append(m)
    try:
        await _realtime_call(_message_in(req.body if req.header("content-type").startswith("application/octet-stream")
                                         else req.body.decode("utf-8", "replace")), collect)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return await _respond(writer, 500, _json({"error": _error(e)["message"]}), keep_alive=keep_alive)
    if len(out) == 1 and isinstance(out[0], bytes):
        return await _respond(writer, 200, out[0], "application/octet-stream", keep_alive)
    if len(out) == 1:
        return await _respond(writer, 200, out[0].encode(), "application/json" if _is_json(out[0]) else "text/plain; charset=utf-8", keep_alive)
    body = b"".join((m if isinstance(m, bytes) else m.encode()) + b"\n" for m in out)
    await _respond(writer, 200 if out else 204, body, "application/x-ndjson", keep_alive)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- shell

async def _handle_shell(req, reader, writer):
    """A shell in a PTY over a WebSocket: binary frames are terminal bytes both ways, text frames
    are JSON control messages ({"resize": [cols, rows]} in, {"exit": code} out)."""
    import fcntl
    import pty
    import termios

    if not req.header("sec-websocket-key"):
        return await _respond(writer, 426, b"WebSocket required", "text/plain", False)
    q = urllib.parse.parse_qs(req.query)
    cols = int((q.get("cols") or ["80"])[0] or 80)
    rows = int((q.get("rows") or ["24"])[0] or 24)
    term = (q.get("term") or ["xterm-256color"])[0][:64]
    command = (q.get("command") or [""])[0]
    shell = next((s for s in ("/bin/bash", "/bin/sh") if os.path.exists(s)), "/bin/sh")
    argv = [shell, "-c", command] if command else [shell, "-l"]
    env = dict(os.environ, TERM=term, SHELL=shell)
    for k in ("TB_LISTEN", "TB_KIND", "TB_HANDLER"):
        env.pop(k, None)
    cwd = CODE_DIR if os.path.isdir(CODE_DIR) else "/"

    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)

    def set_size(c, r):
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(1, min(r, 1000)), max(1, min(c, 1000)), 0, 0))
        except OSError:
            pass

    set_size(cols, rows)
    writer.write(_handshake(req, "tensorbase.pty" if "tensorbase.pty" in req.header("sec-websocket-protocol") else None))
    await writer.drain()
    ws = WebSocket(reader, writer)
    loop = asyncio.get_running_loop()
    output: asyncio.Queue = asyncio.Queue(maxsize=64)

    def readable():
        try:
            data = os.read(fd, 65536)
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(fd)
            output.put_nowait(None)
            return
        try:
            output.put_nowait(data)
        except asyncio.QueueFull:
            loop.remove_reader(fd)  # back-pressure: resume after the pump catches up
            loop.create_task(_requeue(output, data, fd, readable))

    loop.add_reader(fd, readable)

    async def pump_out():
        while True:
            data = await output.get()
            if data is None:
                return
            await ws.send(data)

    async def pump_in():
        while True:
            msg = await ws.receive()
            if isinstance(msg, str):
                try:
                    ctl = json.loads(msg)
                except ValueError:
                    continue
                if isinstance(ctl, dict) and isinstance(ctl.get("resize"), list) and len(ctl["resize"]) == 2:
                    set_size(int(ctl["resize"][0]), int(ctl["resize"][1]))
                continue
            view = memoryview(msg)
            while view:
                n = await loop.run_in_executor(None, os.write, fd, view)
                view = view[n:]

    out_task = loop.create_task(pump_out())
    in_task = loop.create_task(pump_in())
    done, _ = await asyncio.wait({out_task, in_task}, return_when=asyncio.FIRST_COMPLETED)
    code = None
    if out_task in done:  # the shell closed its terminal
        in_task.cancel()
        code = await loop.run_in_executor(None, _wait_child, pid)
    else:  # the client went away
        out_task.cancel()
        try:
            os.kill(pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        await loop.run_in_executor(None, _wait_child, pid)
    try:
        loop.remove_reader(fd)
    except (ValueError, OSError):
        pass
    try:
        os.close(fd)
    except OSError:
        pass
    if code is not None:
        try:
            await ws.send(json.dumps({"exit": code}))
        except (WebSocketClosed, ConnectionError):
            pass
    await ws.close(1000)


async def _requeue(q, data, fd, cb):
    await q.put(data)
    asyncio.get_running_loop().add_reader(fd, cb)


def _wait_child(pid) -> int:
    deadline = time.monotonic() + 5
    while True:
        try:
            p, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return 0
        if p:
            return os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else status >> 8
        if time.monotonic() > deadline:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            deadline += 5
        time.sleep(0.05)


# ---------------------------------------------------------------- connections

async def _serve_conn(reader, writer):
    global _inflight
    peer = writer.get_extra_info("peername")
    client = list(peer[:2]) if isinstance(peer, tuple) else ["127.0.0.1", 0]
    server = ["tensorbase", 80]
    _conns.add(writer)
    try:
        while True:
            try:
                req = await _read_request(reader)
            except OverflowError:
                await _respond(writer, 413, _json({"error": "request body too large"}), keep_alive=False)
                break
            except (ValueError, asyncio.IncompleteReadError):
                break
            if req is None:
                break
            keep_alive = req.header("connection").lower() != "close"
            if req.path == "/__tb/health":
                status = 200 if _ready and not _snapshotting else 503
                await _respond(writer, status, _json({"ready": _ready, "error": _load_error}), keep_alive=keep_alive)
                continue
            if req.path == "/__tb/snapshot" and req.method == "POST":
                await _prepare_snapshot(writer)
                return
            if not _ready or _snapshotting:
                await _respond(writer, 503, _json({"error": _load_error or "starting"}), keep_alive=keep_alive)
                continue
            if req.path.startswith("/__tb/outputs/"):
                await _handle_outputs(req, writer, keep_alive)
                continue
            _inflight += 1
            try:
                if req.path == "/__tb/invoke" and req.method == "POST":
                    await _handle_invoke(req, writer, keep_alive)
                elif KIND == "shell" and req.path == "/__tb/shell":
                    await _handle_shell(req, reader, writer)
                    break
                elif _realtime and req.is_websocket():
                    await _handle_realtime(req, reader, writer)
                    break
                elif _realtime:
                    await _handle_realtime_http(req, writer, keep_alive)
                elif KIND == "asgi" and req.is_websocket():
                    await _handle_asgi_websocket(req, reader, writer, client, server)
                    break
                elif KIND == "asgi":
                    await _handle_asgi(req, writer, keep_alive, client, server)
                elif KIND == "endpoint":
                    await _handle_endpoint(req, writer, keep_alive)
                else:
                    await _respond(writer, 404, _json({"error": "not found"}), keep_alive=keep_alive)
            finally:
                _inflight -= 1
            if not keep_alive:
                break
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        _conns.discard(writer)
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- memory snapshots

async def _prepare_snapshot(writer):
    """Stops listening and closes every connection, so the snapshot holds no socket to the host.
    SIGUSR1 (sent after the checkpoint, and after each restore) listens again."""
    global _snapshotting, _server
    if _inflight > 0 or not _ready:
        await _respond(writer, 409, _json({"error": "busy" if _ready else "not ready"}), keep_alive=False)
        writer.close()
        return
    _snapshotting = True
    await _respond(writer, 200, _json({"ok": True}), keep_alive=False)
    srv, _server = _server, None
    if srv is not None:
        srv.close()
    for w in list(_conns):
        try:
            w.close()
        except Exception:  # noqa: BLE001
            pass
    _conns.clear()
    if LISTEN.startswith("unix:"):
        try:
            os.unlink(LISTEN[5:])
        except FileNotFoundError:
            pass
    _log("ready for a memory snapshot")


async def _resume_after_snapshot():
    global _snapshotting, _server, _late_done
    if not _snapshotting:
        return
    if _late_hooks:
        _late_done = False  # enter(snap=False) runs again in every restored copy
    _server = await _listen()
    _snapshotting = False
    _log("listening again after the memory snapshot")


async def _listen():
    scheme, _, addr = LISTEN.partition(":")
    if scheme == "unix":
        try:
            os.unlink(addr)
        except FileNotFoundError:
            pass
        return await asyncio.start_unix_server(_serve_conn, path=addr, limit=1 << 20)
    host, _, port = addr.rpartition(":")
    return await asyncio.start_server(_serve_conn, host=host or "0.0.0.0", port=int(port), limit=1 << 20)


# ---------------------------------------------------------------- lifecycle

async def _lifespan():
    if KIND != "asgi" or _realtime:
        return None
    queue: asyncio.Queue = asyncio.Queue()
    await queue.put({"type": "lifespan.startup"})
    done = asyncio.get_running_loop().create_future()

    async def receive():
        return await queue.get()

    async def send(message):
        if message["type"].startswith("lifespan.startup") and not done.done():
            done.set_result(message["type"])

    async def run():
        try:
            await _target({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        except Exception:  # noqa: BLE001 - apps without lifespan support raise here
            pass
        if not done.done():
            done.set_result("unsupported")

    asyncio.get_running_loop().create_task(run())
    try:
        await asyncio.wait_for(done, timeout=60)
    except asyncio.TimeoutError:
        _log("ASGI lifespan startup timed out")
    return queue if done.done() and done.result() == "lifespan.startup.complete" else None


async def _shutdown(lifespan_queue):
    """SIGTERM: run @tb.exit hooks and the ASGI lifespan shutdown, then exit."""
    _log("shutting down")
    if lifespan_queue is not None:
        await lifespan_queue.put({"type": "lifespan.shutdown"})
        await asyncio.sleep(0)
    for hook in _exit_hooks:
        try:
            await asyncio.wait_for(_run_hook(hook), timeout=8)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


async def main():
    global _load_error, _server, _late_lock
    loop = asyncio.get_running_loop()
    _late_lock = asyncio.Lock()
    _server = await _listen()
    _log(f"loading {HANDLER or KIND} ({KIND}, concurrency {CONCURRENCY}{', memory snapshot' if MEMORY_SNAPSHOT else ''})")
    try:
        await _load()
        lifespan_queue = await _lifespan()
        _log("ready")
    except BaseException as e:  # noqa: BLE001
        _load_error = f"{type(e).__name__}: {e}"
        traceback.print_exc()
        _log("handler failed to load")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(3)
    loop.add_signal_handler(signal.SIGTERM, lambda: loop.create_task(_shutdown(lifespan_queue)))
    loop.add_signal_handler(signal.SIGUSR1, lambda: loop.create_task(_resume_after_snapshot()))
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
