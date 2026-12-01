"""Tensorbase Python SDK.

    import tensorbase as tb

    app = tb.App("demo")

    @app.function(cpu=1, memory=512)
    def square(x):
        return x * x

    # tb deploy app.py
    square.remote(4)          # 16
    square.map([1, 2, 3])     # [1, 4, 9]

    @app.cls(gpu="L4", memory_snapshot=True)
    class Model:
        @tb.enter(snap=True)
        def load(self):
            self.weights = load_weights()

        @tb.method()
        def predict(self, x):
            return self.weights(x)

    Model().predict.remote(x)

Inside a Tensorbase container the decorators only register functions; nothing calls the API.
"""

from ._app import (App, Cls, Function, Image, RemoteError, Secret, Task, Volume, asgi, cls, endpoint, enter, exit,
                   function, functions_in, method, schedule, task_queue)
from ._buckets import CloudBucket, CloudBucketConfig
from ._client import Client, TensorbaseError
from ._databases import Database
from ._machines import Desktop, ExecResult, Process, Sandbox
from ._output import Output
from ._kv import Dict, Queue
from . import webhooks

__version__ = "0.1.0"

__all__ = ["App", "Client", "Cls", "Dict", "Queue", "CloudBucket", "CloudBucketConfig", "Database", "Desktop", "ExecResult", "Function", "Image", "Output", "Process",
           "RemoteError", "Sandbox", "Secret", "Task", "TensorbaseError", "Volume",
           "asgi", "cls", "endpoint", "enter", "exit", "function", "functions_in", "method", "schedule", "task_queue", "webhooks"]
