"""Answer the calls a device makes to its cloud.

A device is not only a publisher. Once it is connected it *asks* — the time, an upload URL, an
acknowledgement that its start-up was accepted — and it waits for the answer on its own result
topic. A proxy that only listens leaves the device connected but unconvinced: it keeps asking,
reconnects, and never declares itself in the cloud.

So this module is the other half of the conversation. It is deliberately small and free of any
device family: a responder is a *table* from method name to handler, and both arrive from
configuration. The handlers below are generic shapes (an ack, the current time, an upload URL);
which method name maps to which shape is the deployment's business, not this module's.

Two rules the handlers follow, learned the hard way from devices:

* never answer a call that carried no request id — the device cannot match the reply, and an
  unmatched reply is noise on a topic it is watching;
* never invent a reply for a method we have no handler for. Silence is recoverable; a wrong
  answer to a firmware question is not.

The wire shapes implemented here were derived from the public MOVA/Dreame cloud emulation
(``JustAnotherPU/mova-local-ha``, MIT) and confirmed against a real device's own requests.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from adapters.jsonmqtt.codec import Envelope, TopicSchema

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# One hour, matching what the vendor cloud grants for an upload target.
UPLOAD_TTL = 3600
# Object name prefixes the device is expected to see; they are only labels on a local URL.
MAP_PREFIX = "iot/tmp/000000"
LOG_PREFIX = "device-log/pack/000000"
MAX_UPLOAD_INDEX = 255
MAX_SUFFIX_LENGTH = 32


@dataclass(frozen=True)
class ReplyContext:
    """Everything a handler may need about one call."""

    device_id: str
    method: str
    params: dict[str, Any]
    request_id: Any
    topic: str
    fields: dict[str, str]


@dataclass(frozen=True)
class ResponderSettings:
    """Values the handlers need that are deployment-specific, not protocol-specific."""

    advertise_host: str = ""
    upload_http_port: int = 0
    result_topic_pattern: str = "/result/{device_id}/"

    @property
    def upload_base(self) -> str:
        if not self.advertise_host or not self.upload_http_port:
            return ""
        return f"http://{self.advertise_host}:{self.upload_http_port}"


def _reply_ack(_context: ReplyContext, _settings: ResponderSettings) -> dict[str, Any]:
    """The device asked to be acknowledged: an envelope with the id and nothing else."""
    return {}


def _reply_time(_context: ReplyContext, _settings: ResponderSettings) -> dict[str, Any]:
    """Epoch seconds, as the device expects for a clock sync."""
    return {"method": "local.time", "params": int(time.time())}


def _upload_entry(
    settings: ResponderSettings, prefix: str, obj: str, now: int, **extra: Any
) -> dict[str, Any]:
    expires = int(now) + UPLOAD_TTL
    base = settings.upload_base
    entry: dict[str, Any] = {
        "url": f"{base}/{prefix}/{obj}?Expires={expires}" if base else f"local://{prefix}/{obj}",
        "method": "PUT",
        "ok": True,
        "obj_name": obj,
        "expires_time": expires,
        "pwd": secrets.token_urlsafe(16),
    }
    entry.update(extra)
    return entry


def _reply_upload_urls(context: ReplyContext, settings: ResponderSettings) -> dict[str, Any] | None:
    """Upload targets for map backups: one entry per requested index, order preserved."""
    indexes = context.params.get("indexes")
    if (
        not isinstance(indexes, list)
        or not indexes
        or not all(isinstance(i, int) and 0 <= i <= MAX_UPLOAD_INDEX for i in indexes)
    ):
        return None
    uid = context.fields.get("uid") or ""
    now = int(time.time())
    return {
        "result": {
            "urls": [
                _upload_entry(
                    settings,
                    MAP_PREFIX,
                    f"device/{uid}/{context.device_id}/{index}",
                    now,
                    index=index,
                )
                for index in indexes
            ]
        }
    }


def _reply_upload_url(context: ReplyContext, settings: ResponderSettings) -> dict[str, Any] | None:
    """A single upload target, keyed by the suffix the device asked for (e.g. ``4676.bin``)."""
    suffix = context.params.get("suffix")
    if not isinstance(suffix, str) or not suffix or len(suffix) > MAX_SUFFIX_LENGTH:
        return None
    if not all(part.isalnum() for part in suffix.split(".")):
        return None
    uid = context.fields.get("uid") or ""
    now = int(time.time())
    stamp = time.strftime("%Y/%m/%d", time.gmtime(now))
    clock = time.strftime("%H%M%S", time.gmtime(now))
    obj = f"device/{stamp}/{uid}/{context.device_id}_{clock}.{suffix}"
    return {"result": {suffix: _upload_entry(settings, LOG_PREFIX, obj, now)}}


# Which generic shape answers which kind of request. The names on the left are what
# configuration writes; the keys are stable, the method names are not.
HANDLERS: dict[str, Callable[[ReplyContext, ResponderSettings], dict[str, Any] | None]] = {
    "ack": _reply_ack,
    "time": _reply_time,
    "upload_urls": _reply_upload_urls,
    "upload_url": _reply_upload_url,
}


class DeviceResponder:
    """Builds the reply to a device call, or decides there is none.

    ``methods`` maps a method name to a handler key; ``ignored`` lists methods that are known
    to need no reply. Anything else is ignored as well — with a log line, because a method we
    keep seeing and never answer is exactly the signal that a device is waiting on us.
    """

    def __init__(
        self,
        settings: ResponderSettings,
        methods: dict[str, str] | None = None,
        *,
        topic_schema: TopicSchema | None = None,
        envelope: Envelope | None = None,
    ) -> None:
        self.settings = settings
        self.methods = {str(k): str(v) for k, v in (methods or {}).items()}
        self.result_topic = TopicSchema(settings.result_topic_pattern)
        self.topic_schema = topic_schema or TopicSchema(
            "/{channel}/{device_id}/{uid}/{model}/{region}/"
        )
        self.envelope = envelope or Envelope()
        unknown = {handler for handler in self.methods.values() if handler not in HANDLERS}
        if unknown:
            logger.warning("Device responder: unknown handler(s) %s ignored", sorted(unknown))
            self.methods = {m: h for m, h in self.methods.items() if h in HANDLERS}

    def reply_for(
        self, *, topic: str, payload: Any, device_id: str | None = None
    ) -> tuple[str, dict[str, Any]] | None:
        """Return ``(result_topic, body)`` for a call that deserves an answer, else ``None``."""
        inner, request_id = self.envelope.unwrap(payload)
        if request_id is None:
            # No id: the device cannot correlate a reply, so there is nothing to send.
            return None
        method = self.envelope.method(inner)
        if not method:
            return None
        handler_key = self.methods.get(method)
        if handler_key is None:
            logger.debug("Device responder: no handler for method %r (no reply sent)", method)
            return None
        handler = HANDLERS[handler_key]

        fields = self.topic_schema.parse(topic) or {}
        if device_id and "device_id" not in fields:
            fields["device_id"] = device_id
        device = fields.get("device_id") or device_id or ""
        params = self.envelope.params(inner)
        context = ReplyContext(
            device_id=device,
            method=method,
            params=params if isinstance(params, dict) else {},
            request_id=request_id,
            topic=topic,
            fields=fields,
        )
        body = handler(context, self.settings)
        if body is None:
            logger.debug("Device responder: handler %r declined %r", handler_key, method)
            return None
        reply = {"id": request_id, **body}
        return self.result_topic.format(**{**fields, "device_id": device}), reply
