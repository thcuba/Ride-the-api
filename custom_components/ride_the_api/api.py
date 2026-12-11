"""Client for the ride-the-api catalog.

Small on purpose: the integration is a *consumer* of ``/api/ha/*``, so everything it knows about
devices comes from that contract and nothing is hard-coded per brand.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

TIMEOUT = ClientTimeout(total=30)


class RideApiError(Exception):
    """The API answered, and said no."""


class RideApiConnectionError(RideApiError):
    """The API did not answer at all."""


class RideApiClient:
    def __init__(self, session: ClientSession, base_url: str, api_key: str) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    @property
    def base_url(self) -> str:
        return self._base_url

    async def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self._base_url}{path}"
        headers = {"X-API-Key": self._api_key}
        try:
            async with self._session.request(
                method, url, json=payload, headers=headers, timeout=TIMEOUT
            ) as response:
                body = await response.text()
                if response.status >= 400:
                    raise RideApiError(f"{path} answered {response.status}: {body[:200]}")
                return await asyncio.sleep(0) or _loads(body)
        except (ClientError, TimeoutError) as exc:
            raise RideApiConnectionError(f"{path}: {exc}") from exc

    async def async_get_devices(self) -> dict[str, Any]:
        """The catalog. Never contains credentials: the API is built that way."""
        return await self._request("GET", "/api/ha/devices")

    async def async_get_events(self, limit: int = 50) -> dict[str, Any]:
        """Gli ultimi fatti puntuali. Lo stato dice com'e' adesso, questo dice cos'e' successo."""
        return await self._request("GET", f"/api/ha/events?limit={limit}")

    async def async_send_command(
        self, device_id: str, command: str, value: object | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"command": command}
        if value is not None:
            payload["value"] = value
        return await self._request("POST", f"/api/ha/devices/{device_id}/command", payload)


def _loads(body: str) -> Any:
    try:
        return json.loads(body)
    except ValueError as exc:
        raise RideApiError(f"answer is not JSON: {body[:200]}") from exc
