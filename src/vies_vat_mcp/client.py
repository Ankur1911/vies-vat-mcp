"""Small async client for the public VIES REST API (no authentication needed)."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger("vies_vat_mcp")

DEFAULT_BASE_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api"
RETRY_STATUSES = {429, 502, 503, 504}
# VIES reports these inside a normal HTTP 200 answer (field `userError`) or in an error wrapper.
TRANSIENT_ERRORS = {
    "MS_UNAVAILABLE", "MS_MAX_CONCURRENT_REQ", "GLOBAL_MAX_CONCURRENT_REQ", "TIMEOUT", "SERVICE_UNAVAILABLE",
}


class ViesError(Exception):
    """An API or network failure with a message that is safe to show a model."""


def enc(value: str) -> str:
    return quote(str(value), safe="")


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _error_code(payload: Any) -> str | None:
    """Pull an error code out of a VIES error body (`errorWrappers`) when there is one."""
    if isinstance(payload, dict):
        wrappers = payload.get("errorWrappers")
        if isinstance(wrappers, list) and wrappers and isinstance(wrappers[0], dict):
            return str(wrappers[0].get("error") or "") or None
    return None


class ViesClient:
    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def base_url(self) -> str:
        return os.environ.get("VIES_BASE_URL", DEFAULT_BASE_URL).rstrip("/")

    def _http(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._loop is not loop:
            self._loop = loop
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(_float_env("VIES_TIMEOUT", 30.0), connect=10.0),
                headers={"Accept": "application/json", "User-Agent": "vies-vat-mcp/0.1"},
                follow_redirects=True,
            )
        return self._client

    async def _request(self, method: str, path: str, body: Any = None) -> Any:
        """Return the decoded JSON body. Transient VIES conditions are retried; the last answer is returned."""
        url = self.base_url + path
        retries = int(_float_env("VIES_RETRIES", 2))
        delay = _float_env("VIES_RETRY_DELAY", 1.0)
        payload: Any = None
        for attempt in range(retries + 1):
            try:
                resp = await self._http().request(method, url, json=body)
            except httpx.TimeoutException as exc:
                if attempt < retries:
                    await asyncio.sleep(delay * 2**attempt)
                    continue
                raise ViesError(f"{method} {path} timed out ({type(exc).__name__}). VIES may be slow; retry later.") from exc
            except httpx.HTTPError as exc:
                raise ViesError(f"{method} {path} failed: {type(exc).__name__}: {exc}") from exc
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            transient = resp.status_code in RETRY_STATUSES or (
                isinstance(payload, dict)
                and (payload.get("userError") in TRANSIENT_ERRORS or _error_code(payload) in TRANSIENT_ERRORS)
            )
            if transient and attempt < retries:
                wait = delay * 2**attempt
                retry_after = resp.headers.get("retry-after")
                if retry_after and retry_after.isdigit():
                    wait = min(float(retry_after), 10.0)
                await asyncio.sleep(wait)
                continue
            if payload is None:
                raise ViesError(f"VIES returned HTTP {resp.status_code} without JSON for {path}. {resp.text[:200].strip()}".strip())
            if resp.status_code >= 400 and not isinstance(payload, dict):
                raise ViesError(f"VIES returned HTTP {resp.status_code} for {path}.")
            return payload
        raise ViesError(f"{method} {path} kept failing; retry later.")  # pragma: no cover

    async def check_number(self, country: str, number: str) -> dict[str, Any]:
        """Plain check: GET /ms/{country}/vat/{number}."""
        return await self._request("GET", f"/ms/{enc(country)}/vat/{enc(number)}")

    async def check_with_details(self, body: dict[str, Any]) -> dict[str, Any]:
        """Check with trader details and/or the requester's own VAT number: POST /check-vat-number."""
        return await self._request("POST", "/check-vat-number", body=body)

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/check-status")
