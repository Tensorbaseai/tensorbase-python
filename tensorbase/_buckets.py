"""S3 bucket mounts: an existing bucket at a provider, mounted as a directory."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class CloudBucketConfig:
    """How to reach a bucket. ``access_key`` and ``secret_key`` are names of workspace secrets
    (``tb secrets set S3_ACCESS_KEY …``), not the keys themselves; leave both out for a public
    bucket. ``endpoint`` is the https URL of an S3-compatible service (default Amazon S3)."""

    access_key: Optional[str] = None
    secret_key: Optional[str] = None
    endpoint: Optional[str] = None
    region: Optional[str] = None
    read_only: bool = False
    path_style: bool = False


class CloudBucket:
    """An S3 bucket (or a ``prefix`` of one) mounted into functions, endpoints, task queues,
    schedules and services::

        weights = tb.CloudBucket("my-models", "/weights",
                                 config=tb.CloudBucketConfig(access_key="S3_ACCESS_KEY", secret_key="S3_SECRET_KEY",
                                                             read_only=True))

        @app.function(volumes=[weights])
        def predict(prompt):
            model = load(f"{weights.mount_path}/llama.safetensors")

    Reads stream with read-ahead. New files are uploaded when they are closed; an existing
    object can be replaced but not appended to or edited in place.
    """

    def __init__(self, name: str, mount_path: str, config: Optional[CloudBucketConfig] = None, *, prefix: Optional[str] = None):
        self.name = name
        self.mount_path = mount_path
        self.config = config or CloudBucketConfig()
        self.prefix = prefix

    def mount(self) -> Dict[str, Any]:
        c = self.config
        if bool(c.access_key) != bool(c.secret_key):
            raise ValueError("CloudBucketConfig needs both access_key and secret_key (secret names), or neither for a public bucket")
        m: Dict[str, Any] = {"bucket": self.name, "mount_path": self.mount_path}
        for k, v in (("prefix", self.prefix), ("endpoint", c.endpoint), ("region", c.region),
                     ("access_key_secret", c.access_key), ("secret_key_secret", c.secret_key)):
            if v:
                m[k] = v
        if c.read_only:
            m["read_only"] = True
        if c.path_style:
            m["path_style"] = True
        return m

    def __repr__(self) -> str:
        return f"CloudBucket({self.name!r}, {self.mount_path!r})"


def bucket_mounts(volumes) -> Optional[List[dict]]:
    """The BucketMounts in a ``volumes=`` argument."""
    if not volumes or isinstance(volumes, dict):
        return None
    out = [v.mount() for v in volumes if isinstance(v, CloudBucket)]
    return out or None


def without_buckets(volumes, where: Optional[str] = None):
    """``volumes`` without CloudBuckets; with ``where``, a CloudBucket is an error."""
    if not volumes or isinstance(volumes, dict):
        return volumes
    if where and any(isinstance(v, CloudBucket) for v in volumes):
        raise ValueError(f"bucket mounts are not available to {where} yet; mount the bucket in a function, or use an S3 client")
    return [v for v in volumes if not isinstance(v, CloudBucket)]
