"""Verify Tensorbase webhook and task callback deliveries.

Every delivery is signed with the Standard Webhooks scheme (https://www.standardwebhooks.com):

    from tensorbase import webhooks

    @app.post("/tensorbase")
    async def receive(request):
        body = await request.body()                 # the raw bytes, before any JSON parsing
        event = webhooks.verify(SECRET, request.headers, body)
        if event["type"] == "task.succeeded":
            ...

``SECRET`` is the ``whsec_…`` secret shown when the webhook was created (``tb webhook create``),
or, for task callbacks, the workspace callback secret (``tb webhook callback-secret``).
Deliveries are at least once: deduplicate on ``event["id"]`` (the ``webhook-id`` header).
"""

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Mapping, Optional, Union

__all__ = ["WebhookVerificationError", "sign", "verify"]

TOLERANCE_SECONDS = 5 * 60


class WebhookVerificationError(Exception):
    """The signature or timestamp of a delivery is not valid."""


def _key(secret: str) -> bytes:
    raw = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    try:
        return base64.b64decode(raw, validate=True)
    except ValueError as e:
        raise WebhookVerificationError("malformed signing secret") from e


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    """Return the ``v1,<base64>`` signature of a message (for tests of your receiver)."""
    mac = hmac.new(_key(secret), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256)
    return "v1," + base64.b64encode(mac.digest()).decode()


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    if name in headers:
        return headers[name]
    lower = name.lower()
    for k, v in headers.items():
        if k.lower() == lower:
            return v
    return None


def verify(secret: str, headers: Mapping[str, str], body: Union[bytes, str], *, now: Optional[float] = None) -> Any:
    """Check the ``webhook-id``, ``webhook-timestamp`` and ``webhook-signature`` headers against
    the raw body and return the parsed event. Raises :class:`WebhookVerificationError`."""
    if isinstance(body, str):
        body = body.encode()
    msg_id = _header(headers, "webhook-id")
    ts = _header(headers, "webhook-timestamp")
    sigs = _header(headers, "webhook-signature")
    if not msg_id or not ts or not sigs:
        raise WebhookVerificationError("missing webhook-id, webhook-timestamp or webhook-signature header")
    try:
        ts_int = int(ts)
    except ValueError as e:
        raise WebhookVerificationError("invalid webhook-timestamp") from e
    current = time.time() if now is None else now
    if abs(current - ts_int) > TOLERANCE_SECONDS:
        raise WebhookVerificationError("webhook-timestamp is too far from now")
    expected = sign(secret, msg_id, ts_int, body)
    if not any(hmac.compare_digest(expected, s) for s in sigs.split()):
        raise WebhookVerificationError("signature does not match")
    return json.loads(body)
