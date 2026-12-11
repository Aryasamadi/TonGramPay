"""Versioned SQL migrations with checksums and an advisory lock (safe with concurrent starters)."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)
LOCK_ID = 727_001
DEFAULT_DIR = Path(os.environ.get("MIGRATIONS_DIR", Path(__file__).resolve().parents[3] / "migrations"))


def discover(directory: Path = DEFAULT_DIR) -> list[tuple[str, str, str]]:
    out = []
    for f in sorted(directory.glob("*.sql")):
        sql = f.read_text(encoding="utf-8")
        out.append((f.stem, sql, hashlib.sha256(sql.encode()).hexdigest()))
    return out


async def migrate(dsn: str, *, directory: Path = DEFAULT_DIR, check_only: bool = False) -> list[str]:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_ID)
        await conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        applied = {r["version"]: r["checksum"] for r in await conn.fetch("SELECT version, checksum FROM schema_migrations")}
        pending = []
        for version, sql, checksum in discover(directory):
            if version in applied:
                if applied[version] != checksum:
                    raise RuntimeError(f"migration {version} was modified after being applied (checksum mismatch)")
                continue
            pending.append(version)
            if check_only:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migrations(version, checksum) VALUES ($1,$2)", version, checksum)
            log.info("applied migration %s", version)
        return pending
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_ID)
        finally:
            await conn.close()
