"""CLI: python -m tonpay {bot|worker|migrate|healthcheck|backup|gen-secrets|rotate-master-key}"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import secrets
import sys


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tonpay")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bot")
    sub.add_parser("worker")
    m = sub.add_parser("migrate")
    m.add_argument("--check", action="store_true", help="only list pending migrations; exit 1 if any")
    h = sub.add_parser("healthcheck")
    h.add_argument("what", choices=["bot", "worker"])
    b = sub.add_parser("backup")
    b.add_argument("action", choices=["create", "restore", "verify"])
    b.add_argument("file", nargs="?")
    sm = sub.add_parser("provider-smoke", help="read-only live provider check")
    sm.add_argument("--account", required=True)
    vt = sub.add_parser("verify-tx", help="read-only verification of a real widget payment")
    vt.add_argument("--msg-hash", required=True)
    vt.add_argument("--wallet", required=True)
    vt.add_argument("--recipient", required=True)
    vt.add_argument("--amount-nano", required=True, type=int)
    vt.add_argument("--comment", required=True)
    sub.add_parser("gen-secrets")
    sub.add_parser("rotate-master-key")
    args = p.parse_args(argv)

    if args.cmd == "gen-secrets":
        print(f"MASTER_KEY={base64.b64encode(os.urandom(32)).decode()}")
        print(f"WEBHOOK_SECRET={secrets.token_urlsafe(48)[:64]}")
        print(f"BACKUP_PASSPHRASE={secrets.token_urlsafe(32)}")
        print(f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}")
        return 0
    if args.cmd in ("provider-smoke", "verify-tx"):
        from .tools import verify as V
        if args.cmd == "provider-smoke":
            out = asyncio.run(V.provider_smoke(args.account))
            print(V.dump(out))
            return 0 if out.get("parsed") is not None and out.get("all_final") is not None else 1
        out = asyncio.run(V.verify_tx(msg_hash=args.msg_hash, wallet=args.wallet, recipient=args.recipient,
                                      amount_nano=args.amount_nano, comment=args.comment))
        print(V.dump(out))
        return 0 if out.get("result") == "confirmed" else 1
    if args.cmd == "migrate":
        from .db.migrate import migrate
        dsn = os.environ.get("DATABASE_URL", "")
        if not dsn:
            print("DATABASE_URL is required", file=sys.stderr)
            return 2
        pending = asyncio.run(migrate(dsn, check_only=args.check))
        print(("pending: " if args.check else "applied: ") + (", ".join(pending) or "none"))
        return 1 if args.check and pending else 0
    if args.cmd == "backup" and args.action == "verify":
        from .tools.backup import decrypt_stream
        n = 0
        with open(args.file, "rb") as f:
            for part in decrypt_stream(os.environ["BACKUP_PASSPHRASE"], f):
                n += len(part)
        print(f"backup OK, {n} bytes of pg_dump data")
        return 0

    from .config import Settings
    settings = Settings.from_env()
    if args.cmd == "bot":
        from .app import run_bot
        asyncio.run(run_bot(settings))
    elif args.cmd == "worker":
        from .app import run_worker
        asyncio.run(run_worker(settings))
    elif args.cmd == "healthcheck":
        from .app import healthcheck
        return asyncio.run(healthcheck(settings, args.what))
    elif args.cmd == "backup":
        from .tools.backup import create_backup, restore_backup
        if not settings.backup_passphrase:
            print("BACKUP_PASSPHRASE is required", file=sys.stderr)
            return 2
        if args.action == "create":
            print(asyncio.run(create_backup(settings.database_url, settings.backup_passphrase, settings.backup_dir)))
        else:
            asyncio.run(restore_backup(settings.database_url, settings.backup_passphrase, args.file))
            print("restore complete")
    elif args.cmd == "rotate-master-key":
        from .tools.rotate import rotate
        print(asyncio.run(rotate(settings)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
