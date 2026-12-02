# Tensorbase SDK for Python

Serverless functions, HTTP endpoints, task queues and schedules on [Tensorbase](https://tensorbase.ai).

```sh
pip install tensorbase-sdk
```

```python
import tensorbase as tb

app = tb.App("hello")

@app.function(cpu=1, memory=512)
def square(x: int) -> int:
    return x * x

@app.endpoint(min_containers=0)
def greet(name: str = "world") -> dict:
    return {"hello": name}
```

Deploy with the `tb` CLI (`tb deploy hello.py`), then call it from anywhere:

```python
square = tb.Function.lookup("hello", "square")
square.remote(4)            # 16
square.map([1, 2, 3])       # [1, 4, 9]
task = square.spawn(7)      # runs in the background
task.result()               # 49
```

Run untrusted code in a sandbox (a Firecracker microVM with its own kernel):

```python
with tb.Sandbox.create(image="tensorbase/sandbox:python3.12", egress="none") as sbx:
    sbx.files.write("/work/solution.py", generated_code)
    result = sbx.exec("python /work/solution.py", timeout=30)
    print(result.exit_code, result.stdout)
```

Give an agent a desktop and drive it with the computer-use API:

```python
desk = tb.Desktop.create(name="research", look={"display_name": "Research agent", "color": "#7c5cff"})
desk.act([{"type": "browser_open", "url": "https://arxiv.org/list/cs.AI/recent"},
          {"type": "click", "x": 412, "y": 338}])
png = desk.screenshot()
desk.sleep()               # memory snapshot; billing stops until the next call wakes it
```

## Classes, setup hooks and memory snapshots

A class deploys as one function with one instance per container. Load a model once in an
`@tb.enter` hook, call its methods remotely, and clean up in `@tb.exit`:

```python
@app.cls(memory=8192, memory_snapshot=True)
class Model:
    @tb.enter(snap=True)          # runs once, before the memory snapshot
    def load(self):
        self.pipe = load_pipeline("/models/sd")

    @tb.enter(snap=False)         # runs after every start or restore
    def connect(self):
        self.db = connect_db()

    @tb.method()
    def predict(self, prompt):
        return self.pipe(prompt)

    @tb.exit()
    def close(self):
        self.db.close()

Model().predict.remote("a red fox")          # or tb.Cls.lookup("hello", "model")()
```

With `memory_snapshot=True`, the first container of a configuration on a node runs the
`snap=True` hooks and is checkpointed; later cold starts on that node restore the checkpoint
instead of importing and loading again. Functions can do the same with `on_start`: a handler that
takes `context` gets its return value as `context.on_start_value`.

```python
@app.function(on_start=lambda: load_pipeline("/models/sd"))
def generate(prompt, context=None):
    return context.on_start_value(prompt)
```

Arguments and results that JSON cannot carry (tuples, bytes, numpy arrays, dataclasses) are
pickled. Generators stream: `remote_gen` yields items as the function yields them.

```python
@app.function()
def tokens(prompt):
    for tok in llm.stream(prompt):
        yield tok

for tok in tokens.remote_gen("Hello"):
    print(tok, end="", flush=True)
```

ASGI apps (`@app.asgi`) serve WebSockets as well as HTTP.

## Realtime (WebSockets)

`@app.realtime` handles a WebSocket one message at a time: the function gets each message (JSON
text decoded, other text as `str`, binary as `bytes`) and what it returns goes back (a generator
sends one message per item, `None` sends nothing). Models load once per container with
`on_start`.

```python
def load():
    return load_model()

@app.realtime(on_start=load, concurrency=16)     # 16 open connections per container
def transcribe(chunk: bytes, context):
    for words in context.on_start_value.stream(chunk):
        yield {"text": words}
```

Connect to `wss://<deployment url>/` with `Authorization: Bearer tbk_…` (or deploy it with
`public=True`). A handler error is sent as `{"error": {"type", "message"}}` and the connection
stays open. A `POST` with one message gets the answer over HTTP.

## Input and output schemas

`inputs=` and `outputs=` take a dataclass or a pydantic model. The handler gets one validated
instance; what it returns is checked against `outputs` and sent as JSON.

```python
@dataclass
class Order:
    customer: str
    items: list[str]
    rush: bool = False

@dataclass
class Receipt:
    customer: str
    total: float

@app.endpoint(inputs=Order, outputs=Receipt)
def checkout(order: Order) -> Receipt:
    return Receipt(order.customer, price(order.items, order.rush))
```

An invalid body gets `422` with `{"error", "details": [{"loc": "items.0", "msg": "expected a string"}]}`.
Functions and task queues take the same options: `checkout.remote(Order(...))` (or the fields as
keywords) returns a `Receipt`, and a bad call raises `RemoteError` with `type == "ValidationError"`
and the same `details`.

## Local or remote

Packages an app needs often exist only in its image, not on the machine that deploys it. Import
them inside the function, or guard the imports: `tb.is_remote()` is true inside Tensorbase
(containers and sandboxes).

```python
if tb.is_remote():
    import torch
```

## Schedules

```python
@app.schedule("0 6 * * *")                       # every day at 06:00 UTC
def nightly_report(): ...

@app.schedule(when="@weekly", name="weekly-task")
def weekly(): ...

@app.schedule("@every 30m")
def poll(): ...
```

Five-field cron expressions, the shorthands `@yearly`, `@monthly`, `@weekly`, `@daily`
(`@midnight`) and `@hourly`, or `@every <duration>` (`90s`, `30m`, `1h30m`). All in UTC.

## Output files

`tb.Output.save` stores a file a call made and returns a public URL (one day by default,
`expires_in` up to seven days). Anyone with the URL can download it.

```python
@app.task_queue()
def render(prompt):
    path = draw(prompt)                          # e.g. /tmp/out.png
    return {"image": tb.Output.save(path)}       # https://files.tensorbase.run/out_…/out.png
```

Endpoints and ASGI apps must save outputs before their response starts.

## Private base images

Images can start from a private registry. The credentials name workspace secrets
(`tb secret set GHCR_TOKEN …`) and are used only while the image builds:

```python
image = tb.Image(base="ghcr.io/acme/base:2024",
                 registry_auth=tb.RegistryAuth(username="acme-bot", password_secret="GHCR_TOKEN"))
ecr = tb.Image(base="123456789012.dkr.ecr.eu-west-1.amazonaws.com/app:1",
               registry_auth=tb.RegistryAuth.aws("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"))

@app.function(image=image.add_python_packages("torch"))
def run(): ...

sbx = tb.Sandbox.create(image=ecr)                  # built once, then used by its img_ id
```

Docker Hub, GHCR, GitLab, Quay and Azure take a username and token; NGC uses the username
`$oauthtoken`, Google Artifact Registry `_json_key` with the key file as the secret.

## A shell in a deployment

`tb shell hello/model` opens a shell in a new container of the deployment, with its image, code
(`/code`), environment, secrets, volumes and buckets. `tb shell hello/model --cmd "nvidia-smi"`
runs one command. The container stops when the shell exits.

## Dev boxes, processes and SSH

```python
box = tb.Sandbox.create(image="ubuntu:24.04", persistent=True)   # the disk survives stop/start
box.spawn("python -m http.server 8000", name="web", service=True) # starts again on every boot
for stream, text in box.exec_stream("pip install -r requirements.txt"):
    if stream != "exit":
        print(text, end="")
box.search("/root/app", name="*.py", content="TODO")
copy = box.fork()           # a running copy, memory included, for something risky
box.stop(); box.start()     # stopped: nothing billed but storage
```

With `docker=True` the sandbox runs Docker (default image `tensorbase/sandbox:docker`): `docker`,
`docker build` and `docker compose` work as the sandbox user, and in a dev box images and volumes
survive `stop()`. From the CLI: `tb sandbox create --docker --persistent`.

```python
box = tb.Sandbox.create(docker=True, persistent=True)
box.exec("git clone https://github.com/acme/app && cd app && docker compose up -d")
print(box.expose(8080))
```

`tb ssh sbx_…` opens SSH into any VM sandbox (no `sshd` in the image needed; scp, SFTP and VS
Code Remote work with `tb ssh --config sbx_…`).

## Credentials an agent can use but not read

```python
sbx = tb.Sandbox.create(credentials=[{"secret": "OPENAI_KEY", "env": "OPENAI_API_KEY",
                                      "hosts": ["api.openai.com"]}])
```

`OPENAI_API_KEY` in the sandbox is a placeholder; the platform puts the real value into HTTPS
requests to api.openai.com only. Rotating the secret applies within 30 seconds.

## Queues and dicts

```python
q = tb.Queue.from_name("jobs")
q.put({"url": "https://…"})
job = q.get(timeout=30)

d = tb.Dict.from_name("cache")
d["model"] = {"version": 3}
d.incr("requests")
```

Functions and task queues use them with their own token; programs elsewhere with an API key.

Signals tell other apps that something happened, for example that a new model is ready:

```python
tb.Signal("reload-model").set({"version": 7}, ttl=600)          # in the trainer

def reload(value):                                               # in the inference app
    load_model(value["version"])

@app.endpoint(on_start=lambda: tb.Signal("reload-model", handler=reload))
def predict(x): ...
```

Every `set()` reaches each watcher once (they wait on the server; nothing polls). `wait()` blocks
until a signal is set, `watch()` yields every set and clear, and `clear()` resets it.

## GPUs

```python
@app.function(gpu="L40")                   # RTXA6000, RTXPRO5000, L40, RTX5090, A100, RTXPRO6000, H100
def embed(texts): ...

@app.function(gpu=["H100", "RTXPRO6000", "A100"])  # fallbacks: the first type with a free GPU is used
def generate(prompt): ...
```

GPUs scale to zero, so the first call after a quiet spell waits for a GPU to start (the console
and `GET /v1/gpus` show the typical wait). A function called again soon after reuses its warm
GPU. Give a priority list when any of several types will do: it starts sooner. `A100` is spot
capacity and can be interrupted; tasks retry by their policy.

```python
@app.function(gpu="RTX5090", cold_containers=1)   # keep one stopped container with its disk
def generate(prompt): ...
```

`cold_containers` keeps that many stopped containers after a function goes idle, with everything
on their disk (the image, installed packages, model weights it downloaded), so the next cold start
resumes one instead of starting from nothing. You pay only for the disk while they are stopped
(`storage.cold_container` per GB-hour). The GPU types that support it have `cold_containers: true`
in `GET /v1/gpus`. With `cold_containers=0` (the default) an idle container is deleted. A
stopped container can lose its GPU to someone else while it is stopped: then a fresh one starts
instead (no extra wait), and you are not billed for the stopped one while it cannot start. `RTX5090`, `RTXPRO5000` and
`RTXPRO6000` are Blackwell GPUs: use an image with CUDA 12.8 or newer (PyTorch 2.7+). GPU work that limits its network
(egress `none` or an allow list), uses credential placeholders, bucket mounts or memory snapshots
can run on fewer GPUs, and is refused at once with a clear message when none of its types can
take it.

## Cheaper capacity

```python
@app.task_queue(capacity="spot", retries=3)   # or "shared"; "performance" is the default
def crawl(url): ...

sbx = tb.Sandbox.create(capacity="spot")       # spot sandboxes too: 30 s notice before preemption
```

## MCP for agents

`tb mcp` is an MCP server on stdio (`claude mcp add tensorbase -- tb mcp`); remote clients can
use `https://gateway.tensorbase.ai/mcp` with `Authorization: Bearer tbk_…`.

## Volumes, sandboxes and desktops

```python
vol = tb.Volume.create("datasets")                    # durable files, shared by every workload
vol.put_directory("./data", "raw")
vol.listdir("raw")

with tb.Sandbox.create(volumes=[tb.Volume("datasets", "/data", read_only=True)]) as sbx:
    print(sbx.exec("ls /data/raw").stdout)

desk = tb.Desktop.create(name="research")
desk.act([{"type": "browser_open", "url": "https://example.com"}])
png = desk.screenshot()
```

## Networking, databases and S3 buckets

```python
sbx = tb.Sandbox.create(allow_list=["pypi.org", "*.pythonhosted.org"])   # only these hosts
sbx.update_network_permissions(block_network=True)                        # change it live

db = tb.Database.create("web", engine="postgres")                         # scales to zero
weights = tb.CloudBucket("my-models", "/weights",
                         config=tb.CloudBucketConfig(access_key="S3_ACCESS_KEY", secret_key="S3_SECRET_KEY", read_only=True))

@app.function(env={"DATABASE_URL": db.env_ref}, volumes=[weights], allow=["api.openai.com"])
def handler(): ...
```

Settings come from arguments, then the environment, then `tb login`:

| Setting | Environment | Default |
| --- | --- | --- |
| API key | `TB_API_KEY` (or `TB_TOKEN`) | from `tb login` |
| Workspace | `TB_WORKSPACE` | from `tb login` |
| API URL | `TB_API_URL` | `https://gateway.tensorbase.ai` |

Create API keys in the [Tensorbase Console](https://console.tensorbase.ai). Documentation:
https://docs.tensorbase.ai

## Task callbacks and webhooks

A task can POST its result to your server when it finishes, and a workspace webhook receives
events (task, deployment, image, sandbox, desktop and billing). Both are signed with the
[Standard Webhooks](https://www.standardwebhooks.com) scheme; check them with
`tensorbase.webhooks.verify` before trusting the body:

```python
@app.task_queue(callback_url="https://example.com/tensorbase/done")
def transcribe(url): ...

task = transcribe.spawn_with_callback("https://example.com/other", "https://…/audio.mp3")

# On your server, with the raw request body:
from tensorbase import webhooks
event = webhooks.verify(SECRET, request.headers, raw_body)   # raises WebhookVerificationError
if event["type"] == "task.succeeded":
    print(event["data"]["result"])
```

`SECRET` is the workspace callback secret (`tb webhook callback-secret`) for callbacks, or the
secret shown by `tb webhook create URL` for a webhook. Deliveries are retried for about 28 hours
and may arrive more than once: deduplicate on `event["id"]`.

Requires Python 3.9+. No dependencies.

> This repository is published from the Tensorbase backend, where the SDK lives next to the
> container runtime (`tensorbase/_runner.py`) it ships with. Issues are welcome here; code changes
> are made upstream and appear in the next release. `embed.go` is how the backend embeds this
> package and can be ignored.
>
> The previous generated client (`tensorbase-client` on PyPI) is on the `legacy` branch.
