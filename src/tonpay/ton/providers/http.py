"""Shared HTTP helper for blockchain providers (httpx)."""
from __future__ import annotations

from typing import Any

import httpx

from .base import ProviderError


async def request_json(client: httpx.AsyncClient, method: str, url: str, *, params: Any = None,
                       json_body: Any = None, headers: dict[str, str] | None = None,
                       not_found_ok: bool = False) -> Any:
    try:
        resp = await client.request(method, url, params=params, json=json_body, headers=headers)
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise ProviderError(f"network error: {type(exc).__name__}") from None
    if resp.status_code == 429:
        ra = resp.headers.get("Retry-After")
        try:
            retry_after = float(ra) if ra else 1.0
        except ValueError:
            retry_after = 1.0
        raise ProviderError("rate limited (429)", status=429, rate_limited=True, retry_after=retry_after)
    if resp.status_code == 404 and not_found_ok:
        return None
    if resp.status_code in (401, 403):
        raise ProviderError(f"unauthorized ({resp.status_code}) - check API token", status=resp.status_code,
                            retryable=False)
    if resp.status_code >= 500:
        raise ProviderError(f"server error {resp.status_code}", status=resp.status_code)
    if resp.status_code >= 400:
        raise ProviderError(f"client error {resp.status_code}", status=resp.status_code, retryable=False)
    try:
        return resp.json()
    except ValueError:
        raise ProviderError("invalid JSON from provider") from None
