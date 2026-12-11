"""Builds the provider pool from the ``providers`` table (API tokens decrypted only in memory)."""
from __future__ import annotations

import logging
from typing import Any

from ...security.crypto import CryptoError, SecretBox, mask_secret
from ...security.redact import register_secret
from ...store.base import DuplicateError, Store
from ...store.models import ProviderRow
from .base import ProviderHandle, ProviderPool
from .tonapi import TonApiV2
from .toncenter import ToncenterV3

log = logging.getLogger(__name__)
KINDS = {"toncenter_v3": ToncenterV3, "tonapi_v2": TonApiV2}
DEFAULT_URLS = {"toncenter_v3": "https://toncenter.com", "tonapi_v2": "https://tonapi.io"}


def key_context(name: str) -> str:
    return f"provider-token:{name}"


def build_adapter(row: ProviderRow, box: SecretBox, transport: Any = None) -> Any:
    cls = KINDS.get(row.kind)
    if cls is None:
        raise ValueError(f"unknown provider kind {row.kind}")
    key = None
    if row.api_key_enc:
        key = box.decrypt(row.api_key_enc, key_context(row.name))
        register_secret(key)
    return cls(row.name, row.base_url, key, transport=transport)


async def build_pool(store: Store, box: SecretBox) -> ProviderPool:
    handles = []
    for row in await store.list_providers():
        if not row.enabled:
            continue
        try:
            adapter = build_adapter(row, box)
        except (CryptoError, ValueError) as exc:
            log.error("provider %s skipped: %s", row.name, exc)
            await store.add_system_event("ERROR", "providers", f"provider {row.name} skipped: {exc}")
            continue
        handles.append(ProviderHandle(adapter, db_id=row.id, rps=row.rps, role=row.role, priority=row.priority))

    async def sink(h: ProviderHandle, ok: bool, err: str | None) -> None:
        if h.db_id is not None:
            try:
                await store.provider_health(h.db_id, ok, err, bool(err and "429" in err))
            except Exception:  # noqa: BLE001 - health bookkeeping must never break verification
                log.debug("provider health update failed")

    return ProviderPool(handles, health_sink=sink)


async def add_provider(store: Store, box: SecretBox, *, name: str, kind: str, base_url: str | None,
                       api_key: str | None, role: str = "fallback", priority: int = 100, rps: float = 1.0
                       ) -> ProviderRow:
    if kind not in KINDS:
        raise ValueError("unknown provider kind")
    if not name or len(name) > 40 or not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("name must be 1-40 chars of letters, digits, - or _")
    url = (base_url or DEFAULT_URLS[kind]).rstrip("/")
    if not url.startswith("https://"):
        raise ValueError("provider URL must be https://")
    enc = box.encrypt(api_key, key_context(name)) if api_key else None
    row = ProviderRow(0, name, kind, url, enc, mask_secret(api_key) if api_key else None, role, priority, True, rps)
    return await store.add_provider(row)


async def set_provider_key(store: Store, box: SecretBox, row: ProviderRow, api_key: str | None) -> None:
    enc = box.encrypt(api_key, key_context(row.name)) if api_key else None
    await store.update_provider(row.id, api_key_enc=enc, api_key_hint=mask_secret(api_key) if api_key else None)


async def bootstrap_from_env(store: Store, box: SecretBox, settings: Any) -> None:
    """On first start, seed providers from TONCENTER_API_KEY / TONAPI_API_KEY (stored encrypted)."""
    if await store.list_providers():
        return
    try:
        await add_provider(store, box, name="toncenter", kind="toncenter_v3", base_url=settings.toncenter_base_url,
                           api_key=settings.toncenter_bootstrap_key, role="primary", priority=10,
                           rps=10.0 if settings.toncenter_bootstrap_key else 1.0)
        if settings.tonapi_bootstrap_key:
            await add_provider(store, box, name="tonapi", kind="tonapi_v2", base_url=settings.tonapi_base_url,
                               api_key=settings.tonapi_bootstrap_key, role="fallback", priority=20, rps=1.0)
    except DuplicateError:
        pass
