"""A long-running container that serves HTTP on a port (``kind: service``)."""

from __future__ import annotations

from typing import Iterable, List, Optional, Union

from ._app import App, Image, Secret, _gpu, _mib
from ._buckets import without_buckets as _without_buckets
from ._client import Client, default_client
from ._volumes import mounts as _mounts


class Service:
    """A container image that serves HTTP on ``port``, started on requests and stopped when idle.

    There is no code bundle and no Python runtime of ours: the image's entrypoint runs, or
    ``command``. ``command`` may be a list or one shell line (run with ``sh -c``, so secrets in
    the environment expand)::

        svc = tb.Service(
            "qwen", app="llm",
            image="vllm/vllm-openai:v0.34.0",
            command="exec vllm serve Qwen/Qwen3-8B-FP8 --port 8000 --api-key \\"$VLLM_API_KEY\\"",
            port=8000, gpu="RTXPRO6000", memory="8Gi",
            volumes=[tb.Volume("qwen-hf", "/models")], env={"HF_HOME": "/models"},
            secrets=["VLLM_API_KEY"], keep_warm_seconds=60, max_containers=1,
        )
        svc.deploy()                    # builds the image, then deploys
        print(svc.url)

    ``image`` is a :class:`tb.Image` (built and pushed first) or a public registry reference.
    ``public=False`` requires the workspace API key on the URL; a ``public=True`` service
    authenticates requests itself, e.g. vLLM's ``--api-key``.
    """

    def __init__(self, name: str, *, image: Union[str, Image], command: Union[str, List[str], None] = None,
                 port: int = 8000, app: Union[str, App, None] = None, cpu: float = 1, memory: Union[int, str] = 1024,
                 gpu: Union[str, List[str], None] = None, gpu_count: int = 1,
                 volumes: Iterable = (), env: Optional[dict] = None, secrets: Iterable = (),
                 keep_warm_seconds: int = 60, min_containers: int = 0, max_containers: int = 1,
                 public: bool = True, client: Optional[Client] = None):
        self.name = name
        self.image = image
        self.command = command
        self.port = int(port)
        self.app = app if isinstance(app, App) else App(app or name)
        self.cpu = cpu
        self.memory = memory
        self.gpu = gpu
        self.gpu_count = gpu_count
        self.volumes = list(volumes)
        self.env = dict(env or {})
        self.secrets = list(secrets)
        self.keep_warm_seconds = keep_warm_seconds
        self.min_containers = min_containers
        self.max_containers = max_containers
        self.public = public
        self.client = client or self.app.client or default_client()
        self._id: Optional[str] = None

    def __repr__(self) -> str:
        return f"Service({self.name!r}, port={self.port})"

    def manifest(self) -> dict:
        """The deployment body, without the image id."""
        resources = {"cpu_millicores": int(float(self.cpu) * 1000), "memory_mib": _mib(self.memory)}
        if self.gpu:
            resources.update(_gpu(self.gpu))
            resources["gpu_count"] = int(self.gpu_count)
        command = self.command
        if isinstance(command, str):
            command = ["sh", "-c", command]
        m = {
            "app": self.app.name, "name": self.name, "kind": "service", "port": self.port,
            "resources": resources,
            "autoscaling": {"min_containers": int(self.min_containers), "max_containers": int(self.max_containers),
                            "keep_warm_seconds": int(self.keep_warm_seconds)},
            "env": self.env,
            "secrets": [s.name if isinstance(s, Secret) else str(s) for s in self.secrets],
            "volumes": _mounts(_without_buckets(self.volumes, "services")) or [],
            "auth": "public" if self.public else "api_key",
        }
        if command:
            m["command"] = list(command)
        return m

    def deploy(self, *, quiet: bool = False) -> dict:
        """Builds the image (unless it is already a registry reference) and deploys."""
        from ._deploy import ensure_app

        app_id = ensure_app(self.client, self.app.name)
        image = self.image if isinstance(self.image, Image) else Image(base=str(self.image))
        if not quiet:
            print(f"Building the image of {self.name}…", flush=True)
        body = {k: v for k, v in self.manifest().items() if k != "app"}
        body["image_id"] = image.build(client=self.client)
        d = self.client.request("POST", f"/v1/apps/{app_id}/deployments", body)
        self._id = d["id"]
        if not quiet:
            print(f"✓ service    {self.name:<20} v{d.get('version', '?')}  {d.get('url') or d['id']}", flush=True)
        return d

    @property
    def url(self) -> Optional[str]:
        if not self._id:
            raise RuntimeError("deploy the service first: svc.deploy()")
        return self.client.request("GET", f"/v1/deployments/{self._id}").get("url")
