"""Tensorbase Python SDK.

    import tensorbase as tb

    app = tb.App("demo")

    @app.function(cpu=1, memory=512)
    def square(x):
        return x * x

    # tb deploy app.py
    square.remote(4)          # 16
    square.map([1, 2, 3])     # [1, 4, 9]

Inside a Tensorbase container the decorators only register functions; nothing calls the API.
"""

from ._app import (App, Function, Image, RemoteError, Secret, Task, Volume, asgi, endpoint, function,
                   functions_in, schedule, task_queue)
from ._buckets import CloudBucket, CloudBucketConfig
from ._client import Client, TensorbaseError
from ._databases import Database
from ._machines import Desktop, ExecResult, Sandbox
from . import webhooks

__version__ = "0.1.0"

__all__ = ["App", "Client", "CloudBucket", "CloudBucketConfig", "Database", "Desktop", "ExecResult", "Function", "Image", "RemoteError", "Sandbox", "Secret", "Task",
           "TensorbaseError", "Volume",
           "asgi", "endpoint", "function", "functions_in", "schedule", "task_queue", "webhooks"]
