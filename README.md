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

## Cheaper capacity and your own servers

```python
@app.task_queue(capacity="spot", retries=3)   # or "shared"; "performance" is the default
def crawl(url): ...

@app.function(pool="my-gpus")                  # your own servers: tb pool create / tb pool join
def train(): ...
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
