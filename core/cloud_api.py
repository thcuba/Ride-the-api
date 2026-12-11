"""The vendor HTTP cloud API, as far as Home Assistant's integration can tell.

The Tasshack ``dreame_vacuum`` integration expects two things from the vendor cloud, and they are
different in kind:

* **HTTP** for setup and commands — login, device list, device info, ``sendCommand``, ``props``;
* **MQTT** for state — it connects to the ``bindDomain`` it is given and subscribes to
  ``/status/<did>/<uid>/<model>/<region>/``, which is the topic the device already publishes on.
  So state needs no translation: it is our broker, and the device's own words.

That is why this module only builds the HTTP half. It answers in the vendor's shape, relays
commands to the device through the channel that already works, and stays silent about everything
it does not implement instead of inventing answers.

Two details decide whether an integration stays alive against a local cloud:

* the client re-POSTs an identical body with the same ``id`` when it times out — so a command is
  keyed by ``id`` and sent to the hardware **once**;
* ``masterUid`` must match the ``uid`` the device puts in its topics, or the integration
  subscribes to a topic nobody writes to.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

try:
    import paho.mqtt.client as mqtt

    HAS_PAHO = True
except ImportError:  # pragma: no cover - import-time only
    HAS_PAHO = False

# Results are kept this long so a retried request never reaches the hardware twice.
REPLAY_WINDOW = 60.0


@dataclass
class CloudApiDevice:
    """One device, as the integration will see it."""

    device_id: str
    uid: str = ""
    model: str = ""
    region: str = "eu"
    name: str = "Robot"
    ver: str = ""
    mac: str = "00:00:00:00:00:00"

    @property
    def numeric_id(self) -> Any:
        try:
            return int(self.device_id)
        except (TypeError, ValueError):
            return self.device_id

    @property
    def status_topic(self) -> str:
        return f"/status/{self.device_id}/{self.uid}/{self.model}/{self.region}/"

    @property
    def control_topic(self) -> str:
        return f"/ctrl/{self.device_id}/"

    @property
    def reply_topic(self) -> str:
        return f"/recv/{self.device_id}/{self.uid}/{self.model}/{self.region}/"


@dataclass
class CloudApiSettings:
    host: str = "0.0.0.0"
    port: int = 13267
    cert_file: str = ""
    key_file: str = ""
    # The name the integration uses (after DNS override), only for logs.
    api_host: str = ""
    # What device/info returns as bindDomain: our broker, as seen by the integration.
    broker_host: str = ""
    broker_port: int = 1883
    # Our own connection to that broker.
    relay_host: str = "127.0.0.1"
    relay_port: int = 1883
    command_timeout: float = 30.0
    poll_interval: int = 0
    devices: list[CloudApiDevice] = field(default_factory=list)


class PropertyCache:
    """Last values the device reported, keyed by ``(siid, piid)``."""

    def __init__(self) -> None:
        self._values: dict[tuple[int, int], tuple[Any, float]] = {}
        self._lock = threading.Lock()

    def update(self, siid: Any, piid: Any, value: Any) -> None:
        try:
            key = (int(siid), int(piid))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._values[key] = (value, time.time())

    def get(self, siid: int, piid: int) -> Any:
        with self._lock:
            entry = self._values.get((siid, piid))
        return None if entry is None else entry[0]

    def items(self) -> list[dict[str, Any]]:
        with self._lock:
            snapshot = list(self._values.items())
        return [
            {"siid": siid, "piid": piid, "value": value, "code": 0, "updateDate": int(ts * 1000)}
            for (siid, piid), (value, ts) in snapshot
        ]

    def absorb_payload(self, payload: Any) -> None:
        """Take whatever a device message carries: a reply, a change, a props dump."""
        if not isinstance(payload, dict):
            return
        data = payload.get("data")
        inner: dict[Any, Any] = data if isinstance(data, dict) else payload
        for items in (inner.get("result"), inner.get("params")):
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        self.update(item.get("siid"), item.get("piid"), item.get("value"))


class DeviceRelay:
    """Sends a call to the device and waits for its reply, once per request id."""

    def __init__(self, settings: CloudApiSettings, device: CloudApiDevice) -> None:
        self.settings = settings
        self.device = device
        self.cache = PropertyCache()
        self._client: Any = None
        self._pending: dict[Any, dict[str, Any]] = {}
        self._results: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._sequence = 0
        self._messages = 0
        # Un mid che riparte da 1 a ogni processo collide con quello degli altri publisher:
        # il dispositivo scarta i duplicati e il comando sparisce senza errore.
        self._mid_base = int(time.time()) * 1000
        self._connected = threading.Event()

    # ── connection ───────────────────────────────────────────────────────────────────────

    def start(self) -> bool:
        if not HAS_PAHO:
            logger.warning("Vendor cloud API needs paho-mqtt")
            return False
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"cloudapi-{self.device.device_id}",
        )
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        try:
            self._client.connect_async(
                self.settings.relay_host, self.settings.relay_port, keepalive=30
            )
            threading.Thread(
                target=self._client.loop_forever, name="cloudapi-relay", daemon=True
            ).start()
        except Exception as exc:  # noqa: BLE001 - a relay must not take the API down
            logger.warning("Vendor cloud API: relay connection failed: %s", exc)
            return False
        return True

    def _on_connect(
        self, client: Any, _userdata: Any, _flags: Any, rc: Any, _props: Any = None
    ) -> None:
        if getattr(rc, "value", rc) != 0:
            logger.warning("Vendor cloud API: relay refused by the broker (%s)", rc)
            return
        client.subscribe(f"/status/{self.device.device_id}/#", qos=1)
        client.subscribe(f"/recv/{self.device.device_id}/#", qos=1)
        self._connected.set()
        logger.info("Vendor cloud API: relay listening for %s", self.device.device_id)

    def _on_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        try:
            payload = json.loads(msg.payload)
        except (ValueError, TypeError):
            return
        self.cache.absorb_payload(payload)
        if not isinstance(payload, dict):
            return
        request_id = payload.get("id")
        data = payload.get("data")
        inner: dict[Any, Any] = data if isinstance(data, dict) else payload
        with self._lock:
            waiter = self._pending.get(request_id)
            pending = list(self._pending)
        logger.info(
            "Vendor cloud API: reply id=%r matched=%s in-flight=%s",
            request_id,
            waiter is not None,
            pending,
        )
        if waiter is not None:
            waiter["result"] = inner.get("result", inner)
            waiter["event"].set()

    # ── calls ────────────────────────────────────────────────────────────────────────────

    def call(
        self, method: str, params: Any, request_id: Any = None, timeout: float | None = None
    ) -> Any:
        """Relay one call. Returns the device's ``result``, or raises ``TimeoutError``.

        ``request_id`` is the integration's id: the same id twice must not reach the hardware
        twice, because its HTTP client retries on timeout.
        """
        if self._client is None:
            raise TimeoutError("relay not started")
        if not self._connected.wait(timeout=5.0):
            raise TimeoutError("relay not connected to the broker")

        with self._lock:
            if request_id is not None:
                cached = self._results.get(request_id)
                if cached is not None and time.time() - cached[0] < REPLAY_WINDOW:
                    logger.debug("Vendor cloud API: replaying result for id=%s", request_id)
                    return cached[1]
                # A retry of an in-flight id waits on that call instead of sending a second one.
                waiter = self._pending.get(request_id)
            else:
                waiter = None

        if waiter is None:
            self._sequence += 1
            rid = request_id if request_id is not None else self._sequence
            # created matters: a waiter outlives its own timeout on purpose
            waiter = {"event": threading.Event(), "result": None, "created": time.time()}
            with self._lock:
                self._pending[rid] = waiter
            try:
                self._publish_call(method, params, rid)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._pending.pop(rid, None)
                raise TimeoutError(f"publish failed: {exc}") from exc
            finished = waiter["event"].wait(timeout=timeout or self.settings.command_timeout)
            if not finished:
                # Keep the call in flight. The device may answer just after we gave up, and the
                # integration retries the *same* id when its own client times out: that retry
                # must attach to this call, not send the command to the hardware a second time.
                raise TimeoutError(
                    f"no reply to {method} within {timeout or self.settings.command_timeout}s"
                )
            result = waiter["result"]
            with self._lock:
                self._pending.pop(rid, None)
                self._results[rid] = (time.time(), result)
                self._prune()
            return result

        finished = waiter["event"].wait(timeout=timeout or self.settings.command_timeout)
        if not finished:
            raise TimeoutError("the in-flight call did not finish")
        result = waiter["result"]
        with self._lock:
            self._pending.pop(request_id, None)
            self._results[request_id] = (time.time(), result)
            self._prune()
        return result

    def _prune(self) -> None:
        now = time.time()
        for key in [
            key for key, (ts, _value) in self._results.items() if now - ts >= REPLAY_WINDOW
        ]:
            self._results.pop(key, None)

    def _publish_call(self, method: str, params: Any, request_id: Any) -> None:
        """The device expects a flat envelope: ``data`` is for the other direction."""
        self._messages += 1
        envelope = {
            "mid": self._mid_base + self._messages,
            "did": self.device.numeric_id,
            "id": request_id,
            "method": method,
            "params": params,
            "from": "userIot",
        }
        logger.info(
            "Vendor cloud API: relay %s (id=%s) to %s",
            method,
            request_id,
            self.device.control_topic,
        )
        self._client.publish(
            self.device.control_topic, json.dumps(envelope, separators=(",", ":")), qos=1
        )

    def stop(self) -> None:
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.disconnect()


# ── HTTP: the vendor's shapes ───────────────────────────────────────────────────────────


def _ok(data: Any = None) -> dict[str, Any]:
    return {"code": 0, "success": True, "msg": None, "data": data}


def _fail(reason: str) -> dict[str, Any]:
    return {"code": -1, "success": False, "msg": reason, "data": None}


def _pair(item: Any) -> tuple[int, int] | None:
    if isinstance(item, dict):
        siid, piid = item.get("siid"), item.get("piid")
    else:
        siid, piid = (None, None)
    if siid is None or piid is None:
        return None
    try:
        return (int(siid), int(piid))
    except (TypeError, ValueError):
        return None


def _missing_keys(
    requested: list[dict[str, Any]], answered: list[dict[str, Any]], cache: PropertyCache
) -> list[dict[str, Any]]:
    """Properties the device did not answer, filled from the cache.

    The integration keeps exactly what it is given, so a partial answer means a partial entity.
    """
    have = {pair for item in answered if (pair := _pair(item)) is not None}
    extra: list[dict[str, Any]] = []
    for item in requested:
        pair = _pair(item)
        if pair is None or pair in have:
            continue
        value = cache.get(*pair)
        if value is not None:
            extra.append(
                {
                    "siid": pair[0],
                    "piid": pair[1],
                    "value": value,
                    "code": 0,
                    "did": item.get("did"),
                }
            )
    return extra


class CloudApiRoutes:
    """The endpoints, as methods, so each one stays small and testable on its own."""

    def __init__(self, settings: CloudApiSettings, relay: DeviceRelay | None) -> None:
        self.settings = settings
        self.relay = relay
        self.device = settings.devices[0] if settings.devices else None

    # ── auth ─────────────────────────────────────────────────────────────────────────────

    async def oauth_token(self, _request: Request) -> JSONResponse:
        # Any credentials are accepted: a local cloud has no secret to check them against.
        device = self.device
        return JSONResponse(
            {
                "access_token": f"local-{int(time.time())}",
                "refresh_token": "local-refresh",
                "expires_in": 86400,
                "token_type": "bearer",
                "scope": "all",
                "uid": device.uid if device else "",
                "region": device.region if device else "eu",
                "country": "it",
                "lang": "it",
                "tenant_id": "000002",
            }
        )

    # ── discovery ────────────────────────────────────────────────────────────────────────

    def _device_record(self) -> dict[str, Any]:
        device = self.device
        assert device is not None
        return {
            "did": device.numeric_id,
            "model": device.model,
            "subModel": device.model,
            "masterUid": device.uid,
            "bindDomain": f"{self.settings.broker_host}:{self.settings.broker_port}",
            "property": json.dumps({"iotId": f"{device.device_id}-local"}),
            "mac": device.mac,
            "ver": device.ver,
            "name": device.name,
            "customName": device.name,
            "deviceInfo": {"model": device.model, "displayName": device.name},
        }

    async def device_list(self, _request: Request) -> JSONResponse:
        if self.device is None:
            return JSONResponse(
                _ok({"page": {"records": [], "total": 0, "size": 20, "current": 1}})
            )
        page = {"records": [self._device_record()], "total": 1, "size": 20, "current": 1}
        return JSONResponse(_ok({"page": page}))

    async def device_info(self, _request: Request) -> JSONResponse:
        if self.device is None:
            return JSONResponse(_fail("no device configured"))
        return JSONResponse(_ok(self._device_record()))

    async def dev_otc_info(self, _request: Request) -> JSONResponse:
        device = self.device
        if device is None:
            return JSONResponse(_fail("no device configured"))
        params = {"fw_ver": device.ver, "model": device.model}
        return JSONResponse(_ok({"otcInfo": {"params": params}}))

    # ── state ────────────────────────────────────────────────────────────────────────────

    async def props(self, request: Request) -> JSONResponse:
        body = await _json_body(request)
        keys = body.get("keys") if isinstance(body, dict) else None
        wanted: list[dict[str, Any]] = []
        for key in [keys] if isinstance(keys, str) else (keys or []):
            siid, _, piid = str(key).partition(".")
            pair = _pair({"siid": siid, "piid": piid})
            if pair is not None:
                wanted.append({"siid": pair[0], "piid": pair[1]})
        if self.relay is None or not wanted:
            return JSONResponse(_ok([]))
        did = self.device.numeric_id if self.device else None
        params = [{**item, "did": did} for item in wanted]
        try:
            # to_thread: il relay aspetta con un Event, e aspettarlo nell'event loop
            # fermerebbe tutto il resto — responder compreso.
            result = await asyncio.to_thread(self.relay.call, "get_properties", params)
        except TimeoutError:
            result = []
        answered = (
            [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []
        )
        return JSONResponse(_ok(answered + _missing_keys(wanted, answered, self.relay.cache)))

    async def history(self, _request: Request) -> JSONResponse:
        # The event store is a later step; an empty history is honest, an invented one is not.
        return JSONResponse(_ok({"list": []}))

    async def get_kv(self, _request: Request) -> JSONResponse:
        return JSONResponse(_ok({"prop.s_ai_config": json.dumps({"privacyAuthed": True})}))

    async def set_kv(self, _request: Request) -> JSONResponse:
        # The integration requires a top-level `result` on this one.
        return JSONResponse({"code": 0, "success": True, "msg": None, "result": True, "data": True})

    async def download_url(self, _request: Request) -> JSONResponse:
        # No file server yet. An empty string is the documented "nothing found": never fall back
        # to a guess, it once served the wrong blob as a map.
        return JSONResponse(_ok(""))

    # ── commands ─────────────────────────────────────────────────────────────────────────

    async def send_command(self, prefix: str, request: Request) -> JSONResponse:
        if not prefix.startswith("dreame-iot-com"):
            return JSONResponse(_ok({}))
        body = await _json_body(request)
        inner = body.get("data") if isinstance(body, dict) else None
        inner = inner if isinstance(inner, dict) else body
        if not isinstance(inner, dict):
            return JSONResponse(_fail("malformed command"))
        method = inner.get("method")
        if not method:
            return JSONResponse(_fail("no method"))
        if self.relay is None:
            return JSONResponse(_fail("device relay not configured"))
        request_id = inner.get("id", body.get("id") if isinstance(body, dict) else None)
        params = inner.get("params") or {}
        try:
            result = await asyncio.to_thread(self.relay.call, method, params, request_id)
        except TimeoutError as exc:
            logger.warning("Vendor cloud API: command %s failed: %s", method, exc)
            # Il messaggio dell'eccezione resta nel log; al dispositivo basta la categoria.
            return JSONResponse(_fail("command timed out"))
        if method == "get_properties":
            requested = params if isinstance(params, list) else []
            answered = result if isinstance(result, list) else []
            extra = _missing_keys(requested, answered, self.relay.cache)
            if extra and isinstance(result, list):
                result = answered + extra
        return JSONResponse(_ok({"id": request_id, "result": result}))

    async def fallback(self, path: str, _request: Request) -> Response:
        logger.debug("Vendor cloud API: unhandled %s", path)
        if path.startswith("files/"):
            return Response(status_code=404)
        return JSONResponse(_ok({}))

    # ── wiring ───────────────────────────────────────────────────────────────────────────

    def build(self) -> FastAPI:
        app = FastAPI(title="vendor cloud", docs_url=None, redoc_url=None, openapi_url=None)
        routes = self

        app.post("/dreame-auth/oauth/token")(routes.oauth_token)
        app.post("/dreame-auth/oauth/refresh")(routes.oauth_token)
        app.post("/dreame-user-iot/iotuserbind/device/listV2")(routes.device_list)
        app.post("/dreame-user-iot/iotuserbind/device/getDeviceListByHomeV2")(routes.device_list)
        app.post("/dreame-user-iot/iotuserbind/device/info")(routes.device_info)
        app.post("/dreame-user-iot/iotstatus/devOTCInfo")(routes.dev_otc_info)
        app.post("/dreame-user-iot/iotstatus/props")(routes.props)
        app.post("/dreame-user-iot/iotstatus/history")(routes.history)
        app.post("/dreame-user-iot/iotstatus/getDeviceData")(routes.get_kv)
        app.post("/dreame-user-iot/iotuserdata/getDeviceData")(routes.get_kv)
        app.post("/dreame-user-iot/iotuserdata/setDeviceData")(routes.set_kv)
        app.post("/dreame-user-iot/iotfile/getDownloadUrl")(routes.download_url)
        app.post("/dreame-user-iot/iotfile/getOss1dDownloadUrl")(routes.download_url)
        app.post("/{prefix:path}/device/sendCommand")(routes.send_command)
        app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])(routes.fallback)
        return app


async def _json_body(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:  # noqa: BLE001 - a malformed body is not a reason to crash
        return {}


def build_app(settings: CloudApiSettings, relay: DeviceRelay | None) -> FastAPI:
    return CloudApiRoutes(settings, relay).build()


async def start_cloud_api(settings: CloudApiSettings) -> Any:
    """Run the API with uvicorn on its own port, TLS if a certificate is configured."""
    relay = None
    if settings.devices:
        relay = DeviceRelay(settings, settings.devices[0])
        if not relay.start():
            relay = None
    app = build_app(settings, relay)
    config_kwargs: dict[str, Any] = {
        "host": settings.host,
        "port": settings.port,
        "log_level": "warning",
        "access_log": False,
    }
    if settings.cert_file and settings.key_file:
        config_kwargs["ssl_certfile"] = settings.cert_file
        config_kwargs["ssl_keyfile"] = settings.key_file
    server = uvicorn.Server(uvicorn.Config(app, **config_kwargs))
    logger.info(
        "Vendor cloud API: listening on %s:%d%s (%d device(s))",
        settings.host,
        settings.port,
        " (TLS)" if "ssl_certfile" in config_kwargs else "",
        len(settings.devices),
    )
    return server
