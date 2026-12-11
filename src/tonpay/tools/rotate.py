"""Re-encrypt all provider tokens with the current MASTER_KEY.

Procedure: set the new key as MASTER_KEY/MASTER_KEY_ID and keep the previous one in
MASTER_KEYS_OLD="oldid=base64key"; run ``python -m tonpay rotate-master-key``; then remove MASTER_KEYS_OLD.
"""
from __future__ import annotations

from ..config import Settings
from ..security.crypto import SecretBox
from ..store.pg import PgStore
from ..ton.providers.registry import key_context


async def rotate(settings: Settings) -> str:
    box = SecretBox(settings.master_key, settings.master_key_id, settings.old_master_keys)
    store = await PgStore.connect(settings.database_url, min_size=1, max_size=2)
    n = 0
    try:
        for row in await store.list_providers():
            if not row.api_key_enc or box.key_id_of(row.api_key_enc) == settings.master_key_id:
                continue
            plain = box.decrypt(row.api_key_enc, key_context(row.name))
            await store.update_provider(row.id, api_key_enc=box.encrypt(plain, key_context(row.name)))
            await store.audit(None, "master_key.rotate", "provider", str(row.id))
            n += 1
    finally:
        await store.close()
    return f"re-encrypted {n} provider token(s) with key id {settings.master_key_id}"
