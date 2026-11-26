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

Settings come from arguments, then the environment, then `tb login`:

| Setting | Environment | Default |
| --- | --- | --- |
| API key | `TB_API_KEY` (or `TB_TOKEN`) | from `tb login` |
| Workspace | `TB_WORKSPACE` | from `tb login` |
| API URL | `TB_API_URL` | `https://gateway.tensorbase.ai` |

Create API keys in the [Tensorbase Console](https://console.tensorbase.ai). Documentation:
https://docs.tensorbase.ai

Requires Python 3.9+. No dependencies.

> This repository is published from the Tensorbase backend, where the SDK lives next to the
> container runtime (`tensorbase/_runner.py`) it ships with. Issues are welcome here; code changes
> are made upstream and appear in the next release. `embed.go` is how the backend embeds this
> package and can be ignored.
>
> The previous generated client (`tensorbase-client` on PyPI) is on the `legacy` branch.
