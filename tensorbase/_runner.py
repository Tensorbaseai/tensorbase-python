"""Tensorbase container runtime.

Runs inside every Python function, endpoint, ASGI app, task queue and schedule container. It
imports the user's handler and serves it over HTTP/1.1 on TB_LISTEN (``tcp:0.0.0.0:8000`` or
``unix:/tb/run/http.sock``). The worker agent connects to it; the container itself never connects
to the platform.

Routes:
  GET  /__tb/health   200 once the handler module is imported
  POST /__tb/invoke   {"args": [...], "kwargs": {...}} -> {"result": ...} | {"error": {...}}
  *    anything else  kind=endpoint: the function is called with the JSON body (or query) as kwargs
                      kind=asgi: the ASGI application

Only the standard library is used, so any Python 3.9+ image works.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

KIND = os.environ.get("TB_KIND", "function")
HANDLER = os.environ.get("TB_HANDLER", "")
LISTEN = os.environ.get("TB_LISTEN", "tcp:0.0.0.0:8000")
CONCURRENCY = max(1, int(os.environ.get("TB_CONCURRENCY", "1") or 1))
CODE_DIR = os.environ.get("TB_CODE_DIR", "/code")
MAX_BODY = 64 << 20

_pool = ThreadPoolExecutor(max_workers=max(CONCURRENCY, 1), thread_name_prefix="tb-call")
_target = None  # the user's callable or ASGI app
_ready = False
_load_error = None

STATUS_TEXT = {200: "OK", 201: "Created", 204: "No Content", 400: "Bad Request", 404: "Not Found",
               405: "Method Not Allowed", 413: "Payload Too Large", 500: "Internal Server Error",
               503: "Service Unavailable"}


def _log(msg: str) -> None:
    print(f"[tensorbase] {msg}", file=sys.stderr, flush=True)


def _load():
    global _target, _ready, _load_error
    if CODE_DIR and CODE_DIR not in sys.path:
        sys.path.insert(0, CODE_DIR)
    if CODE_DIR and os.path.isdir(CODE_DIR):
        os.chdir(CODE_DIR)
    mod_name, _, attr = HANDLER.partition(":")
    if not mod_name or not attr:
        raise RuntimeError(f"TB_HANDLER must be module:function, got {HANDLER!r}")
    if mod_name.endswith(".py"):
        mod_name = mod_name[:-3].replace("/", ".")
    module = importlib.import_module(mod_name)
    obj = module
    for part in attr.split("."):
        obj = getattr(obj, part)
    func = getattr(obj, "__tb_func__", obj)
    if KIND == "asgi":
        # @asgi decorates a factory that returns the app; a bare ASGI app is accepted too.
        if getattr(obj, "__tb_kind__", "") == "asgi" or _is_factory(func):
            func = func()
    _target = func
    _ready = True


def _is_factory(f) -> bool:
    try:
        params = [p for p in inspect.signature(f).parameters.values()
                  if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        return False
    return len(params) == 0


def _jsonable(v):
    try:
        json.dumps(v)
        return v
    except TypeError:
        if hasattr(v, "model_dump"):
            return v.model_dump()
        if hasattr(v, "__dict__"):
            return {k: x for k, x in vars(v).items() if not k.startswith("_")}
        return repr(v)


def _error(e: BaseException) -> dict:
    return {"type": type(e).__name__, "message": str(e),
            "traceback": "".join(traceback.format_exception(type(e), e, e.__traceback__))}


async def _call(args, kwargs):
    fn = _target
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(_pool, lambda: fn(*args, **kwargs))
    if inspect.isawaitable(res):
        res = await res
    return res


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


def _json(v) -> bytes:
    return json.dumps(v, default=repr).encode()


async def _handle_invoke(req, writer, keep_alive):
    try:
        payload = json.loads(req.body or b"{}")
    except ValueError as e:
        return await _respond(writer, 400, _json({"error": {"type": "BadRequest", "message": str(e)}}), keep_alive=keep_alive)
    args = payload.get("args") or []
    kwargs = payload.get("kwargs") or {}
    start = time.monotonic()
    try:
        result = await _call(args, kwargs)
        body = {"result": _jsonable(result)}
    except BaseException as e:  # noqa: BLE001 - user code may raise anything
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        traceback.print_exc()
        body = {"error": _error(e)}
    body["duration_ms"] = int((time.monotonic() - start) * 1000)
    await _respond(writer, 200, _json(body), keep_alive=keep_alive)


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
    try:
        result = await _call([], kwargs)
    except TypeError as e:
        traceback.print_exc()
        return await _respond(writer, 400, _json({"error": str(e)}), keep_alive=keep_alive)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        return await _respond(writer, 500, _json({"error": _error(e)["message"]}), keep_alive=keep_alive)
    if isinstance(result, bytes):
        return await _respond(writer, 200, result, "application/octet-stream", keep_alive)
    if isinstance(result, str):
        return await _respond(writer, 200, result.encode(), "text/plain; charset=utf-8", keep_alive)
    await _respond(writer, 200, _json(_jsonable(result)), keep_alive=keep_alive)


async def _handle_asgi(req, writer, keep_alive, client, server):
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": req.version.split("/")[-1] if "/" in req.version else "1.1",
        "method": req.method, "scheme": req.header("x-forwarded-proto", "http"),
        "path": req.path, "raw_path": req.raw_path.encode(), "query_string": req.query.encode(),
        "root_path": "", "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in req.headers],
        "client": client, "server": server,
    }
    body_sent = False
    state = {"started": False, "chunked": False, "done": False}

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
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        if not state["started"]:
            return await _respond(writer, 500, b"Internal Server Error", "text/plain", keep_alive)
        raise
    if not state["started"]:
        await _respond(writer, 500, b"ASGI app sent no response", "text/plain", keep_alive)
    elif not state["done"]:
        if state["chunked"]:
            writer.write(b"0\r\n\r\n")
        await writer.drain()


async def _serve_conn(reader, writer):
    peer = writer.get_extra_info("peername")
    client = list(peer[:2]) if isinstance(peer, tuple) else ["127.0.0.1", 0]
    server = ["tensorbase", 80]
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
                status = 200 if _ready else 503
                await _respond(writer, status, _json({"ready": _ready, "error": _load_error}), keep_alive=keep_alive)
            elif not _ready:
                await _respond(writer, 503, _json({"error": _load_error or "starting"}), keep_alive=keep_alive)
            elif req.path == "/__tb/invoke" and req.method == "POST":
                await _handle_invoke(req, writer, keep_alive)
            elif KIND == "asgi":
                await _handle_asgi(req, writer, keep_alive, client, server)
            elif KIND == "endpoint":
                await _handle_endpoint(req, writer, keep_alive)
            else:
                await _respond(writer, 404, _json({"error": "not found"}), keep_alive=keep_alive)
            if not keep_alive:
                break
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _lifespan():
    if KIND != "asgi":
        return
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


async def main():
    global _load_error
    scheme, _, addr = LISTEN.partition(":")
    if scheme == "unix":
        try:
            os.unlink(addr)
        except FileNotFoundError:
            pass
        server = await asyncio.start_unix_server(_serve_conn, path=addr, limit=1 << 20)
    else:
        host, _, port = addr.rpartition(":")
        server = await asyncio.start_server(_serve_conn, host=host or "0.0.0.0", port=int(port), limit=1 << 20)
    _log(f"loading {HANDLER} ({KIND}, concurrency {CONCURRENCY})")
    try:
        _load()
        await _lifespan()
        _log("ready")
    except BaseException as e:  # noqa: BLE001
        _load_error = f"{type(e).__name__}: {e}"
        traceback.print_exc()
        _log("handler failed to load")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(3)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
