"""Encrypted backups: pg_dump (custom format) streamed through AES-256-GCM.

File format ``TPBK1``: magic(5) | salt(16) | frames...; each frame = len:uint32be | nonce(12) | ciphertext+tag.
Key = scrypt(BACKUP_PASSPHRASE, salt). AAD = frame index (uint64be) | final flag, which detects truncation,
reordering and tampering. Restore: ``python -m tonpay backup restore FILE`` (pipes into pg_restore).
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import struct
import time
from pathlib import Path
from typing import AsyncIterator, BinaryIO, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"TPBK1"
CHUNK = 1 << 20


class BackupError(Exception):
    pass


def derive_key(passphrase: str, salt: bytes) -> bytes:
    if not passphrase or len(passphrase) < 16:
        raise BackupError("BACKUP_PASSPHRASE must be at least 16 characters")
    return Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(passphrase.encode("utf-8"))


def _aad(index: int, final: bool) -> bytes:
    return struct.pack(">QB", index, 1 if final else 0)


class Encryptor:
    def __init__(self, passphrase: str, out: BinaryIO) -> None:
        self.salt = os.urandom(16)
        self.aes = AESGCM(derive_key(passphrase, self.salt))
        self.out = out
        self.index = 0
        self.buf = b""
        self.hash = hashlib.sha256()
        self._write(MAGIC + self.salt)

    def _write(self, b: bytes) -> None:
        self.out.write(b)
        self.hash.update(b)

    def _frame(self, data: bytes, final: bool) -> None:
        nonce = os.urandom(12)
        ct = self.aes.encrypt(nonce, data, _aad(self.index, final))
        self._write(struct.pack(">I", len(ct)) + nonce + ct)
        self.index += 1

    def update(self, data: bytes) -> None:
        self.buf += data
        while len(self.buf) > CHUNK:
            self._frame(self.buf[:CHUNK], False)
            self.buf = self.buf[CHUNK:]

    def finish(self) -> str:
        self._frame(self.buf, True)
        self.buf = b""
        return self.hash.hexdigest()


def decrypt_stream(passphrase: str, src: BinaryIO) -> Iterator[bytes]:
    head = src.read(len(MAGIC) + 16)
    if len(head) != len(MAGIC) + 16 or not head.startswith(MAGIC):
        raise BackupError("not a TonPay backup file")
    aes = AESGCM(derive_key(passphrase, head[len(MAGIC):]))
    index = 0
    while True:
        hdr = src.read(4)
        if len(hdr) < 4:
            raise BackupError("backup is truncated (final frame missing)")
        (n,) = struct.unpack(">I", hdr)
        if n > CHUNK + 64:
            raise BackupError("corrupt frame length")
        nonce = src.read(12)
        ct = src.read(n)
        if len(nonce) != 12 or len(ct) != n:
            raise BackupError("backup is truncated")
        for final in (False, True):
            try:
                data = aes.decrypt(nonce, ct, _aad(index, final))
            except InvalidTag:
                continue
            yield data
            if final:
                if src.read(1):
                    raise BackupError("trailing data after final frame")
                return
            break
        else:
            raise BackupError("authentication failed: wrong passphrase or tampered file")
        index += 1


async def create_backup(database_url: str, passphrase: str, backup_dir: str) -> str:
    await asyncio.to_thread(Path(backup_dir).mkdir, parents=True, exist_ok=True)
    name = Path(backup_dir) / f"tonpay-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.dump.enc"
    tmp = name.with_suffix(".tmp")
    proc = await asyncio.create_subprocess_exec("pg_dump", "--format=custom", "--no-owner", f"--dbname={database_url}",
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    if proc.stdout is None or proc.stderr is None:
        raise BackupError("pg_dump pipes unavailable")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        enc = Encryptor(passphrase, f)
        while True:
            chunk = await proc.stdout.read(CHUNK)
            if not chunk:
                break
            enc.update(chunk)
        digest = enc.finish()
    err = (await proc.stderr.read()).decode("utf-8", "replace")
    if await proc.wait() != 0:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"pg_dump failed: {err[-300:]}")
    os.replace(tmp, name)
    return f"{name} sha256={digest}"


async def _aiter_file(path: str, passphrase: str) -> AsyncIterator[bytes]:
    with open(path, "rb") as f:
        for part in decrypt_stream(passphrase, f):
            yield part


async def restore_backup(database_url: str, passphrase: str, path: str) -> None:
    proc = await asyncio.create_subprocess_exec("pg_restore", "--clean", "--if-exists", "--no-owner",
                                                "--exit-on-error", f"--dbname={database_url}",
                                                stdin=asyncio.subprocess.PIPE)
    if proc.stdin is None:
        raise BackupError("pg_restore stdin unavailable")
    async for part in _aiter_file(path, passphrase):
        proc.stdin.write(part)
        await proc.stdin.drain()
    proc.stdin.close()
    if await proc.wait() != 0:
        raise BackupError("pg_restore failed")
