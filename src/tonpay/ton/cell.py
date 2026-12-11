"""Minimal TON Cell and Bag-of-Cells (BoC) implementation.

Supports ordinary cells and level-0 library cells (enough for comments, StateInit and wallet
code). Pruned-branch / Merkle cells are rejected (CellError), so any verification that
depends on them fails closed.
"""
from __future__ import annotations

import base64
import hashlib

BOC_MAGIC = bytes.fromhex("b5ee9c72")
MAX_BITS = 1023
MAX_REFS = 4


class CellError(ValueError):
    pass


def _crc32c_table() -> list[int]:
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table.append(c)
    return table


_CRC_TABLE = _crc32c_table()


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc = _CRC_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


class Cell:
    __slots__ = ("data", "bit_len", "refs", "exotic", "_hash", "_depth")

    def __init__(self, data: bytes = b"", bit_len: int = 0, refs: list["Cell"] | None = None,
                 exotic: bool = False) -> None:
        self.data = bytes(data)
        self.bit_len = bit_len
        self.refs = list(refs or [])
        self.exotic = exotic
        self._hash: bytes | None = None
        self._depth: int | None = None
        if bit_len > MAX_BITS:
            raise CellError("cell has too many bits")
        if len(self.refs) > MAX_REFS:
            raise CellError("cell has too many refs")
        if len(self.data) != (bit_len + 7) // 8:
            raise CellError("cell data length does not match bit length")
        if exotic:
            if bit_len < 8:
                raise CellError("exotic cell without type")
            if self.data[0] != 2:  # only library cells (level 0)
                raise CellError(f"unsupported exotic cell type {self.data[0]}")

    def d1(self) -> int:
        return len(self.refs) + 8 * int(self.exotic)

    def d2(self) -> int:
        return self.bit_len // 8 + (self.bit_len + 7) // 8

    def padded_data(self) -> bytes:
        rem = self.bit_len % 8
        if rem == 0:
            return self.data
        last = self.data[-1]
        mask = (0xFF << (8 - rem)) & 0xFF
        last = (last & mask) | (1 << (7 - rem))
        return self.data[:-1] + bytes([last])

    def depth(self) -> int:
        if self._depth is None:
            self._depth = 0 if not self.refs else max(r.depth() for r in self.refs) + 1
        return self._depth

    def hash(self) -> bytes:
        if self._hash is None:
            h = hashlib.sha256()
            h.update(bytes([self.d1(), self.d2()]))
            h.update(self.padded_data())
            for r in self.refs:
                h.update(r.depth().to_bytes(2, "big"))
            for r in self.refs:
                h.update(r.hash())
            self._hash = h.digest()
        return self._hash

    def reader(self) -> "BitReader":
        return BitReader(self)


class BitReader:
    def __init__(self, cell: Cell):
        self.cell = cell
        self.pos = 0
        self.ref_pos = 0

    @property
    def remaining_bits(self) -> int:
        return self.cell.bit_len - self.pos

    def read_bit(self) -> int:
        if self.pos >= self.cell.bit_len:
            raise CellError("cell underflow")
        byte = self.cell.data[self.pos // 8]
        bit = (byte >> (7 - self.pos % 8)) & 1
        self.pos += 1
        return bit

    def read_uint(self, n: int) -> int:
        v = 0
        for _ in range(n):
            v = (v << 1) | self.read_bit()
        return v

    def read_bytes(self, n: int) -> bytes:
        return bytes(self.read_uint(8) for _ in range(n))

    def read_ref(self) -> Cell:
        if self.ref_pos >= len(self.cell.refs):
            raise CellError("no more refs")
        r = self.cell.refs[self.ref_pos]
        self.ref_pos += 1
        return r


class CellBuilder:
    def __init__(self) -> None:
        self.bits: list[int] = []
        self.refs: list[Cell] = []

    def store_uint(self, value: int, n: int) -> "CellBuilder":
        if value < 0 or value >= (1 << n):
            raise CellError("value out of range")
        self.bits.extend((value >> (n - 1 - i)) & 1 for i in range(n))
        return self

    def store_bit(self, bit: int) -> "CellBuilder":
        return self.store_uint(1 if bit else 0, 1)

    def store_bytes(self, data: bytes) -> "CellBuilder":
        for b in data:
            self.store_uint(b, 8)
        return self

    def store_ref(self, cell: Cell) -> "CellBuilder":
        self.refs.append(cell)
        return self

    def end(self) -> Cell:
        n = len(self.bits)
        data = bytearray((n + 7) // 8)
        for i, bit in enumerate(self.bits):
            if bit:
                data[i // 8] |= 1 << (7 - i % 8)
        return Cell(bytes(data), n, list(self.refs))


def decode_b64(value: str) -> bytes:
    s = value.strip()
    pad = "=" * (-len(s) % 4)
    if "-" in s or "_" in s:
        return base64.urlsafe_b64decode(s + pad)
    return base64.b64decode(s + pad, validate=True)


def boc_from_base64(value: str) -> Cell:
    try:
        raw = decode_b64(value)
    except ValueError as exc:
        raise CellError("BoC is not valid base64") from exc
    return parse_boc(raw)


def parse_boc(data: bytes, *, max_cells: int = 4096) -> Cell:
    """Parse a BoC with exactly one root and return the root cell."""
    if len(data) < 6 or data[:4] != BOC_MAGIC:
        raise CellError("bad BoC magic")
    pos = 4
    flags = data[pos]
    pos += 1
    has_idx = bool(flags & 0x80)
    has_crc = bool(flags & 0x40)
    size = flags & 0x07
    if size < 1 or size > 4:
        raise CellError("bad ref size")
    off_bytes = data[pos]
    pos += 1
    if off_bytes < 1 or off_bytes > 8:
        raise CellError("bad offset size")

    def rd(n: int) -> int:
        nonlocal pos
        if pos + n > len(data):
            raise CellError("BoC truncated")
        v = int.from_bytes(data[pos:pos + n], "big")
        pos += n
        return v

    cells_n = rd(size)
    roots_n = rd(size)
    absent = rd(size)
    total_size = rd(off_bytes)
    if cells_n == 0 or cells_n > max_cells:
        raise CellError("bad cell count")
    if roots_n != 1:
        raise CellError("exactly one root is supported")
    if absent != 0:
        raise CellError("absent cells are not supported")
    root_idx = rd(size)
    if has_idx:
        pos += cells_n * off_bytes
    cells_start = pos
    end = cells_start + total_size
    if end + (4 if has_crc else 0) > len(data):
        raise CellError("BoC truncated")
    if has_crc:
        expected = int.from_bytes(data[end:end + 4], "little")
        if crc32c(data[:end]) != expected:
            raise CellError("BoC crc32c mismatch")
    raw: list[tuple[bool, bytes, int, list[int]]] = []
    for _ in range(cells_n):
        d1 = rd(1)
        d2 = rd(1)
        refs_n = d1 & 7
        if d1 & 16:
            raise CellError("cells with stored hashes are not supported")
        if (d1 >> 5) != 0 or refs_n > 4:
            raise CellError("unsupported cell level or refs")
        nbytes = (d2 + 1) // 2
        if pos + nbytes > end:
            raise CellError("BoC truncated")
        payload = data[pos:pos + nbytes]
        pos += nbytes
        if d2 % 2:
            last = payload[-1]
            if last == 0:
                raise CellError("bad completion tag")
            trailing = (last & -last).bit_length() - 1
            bit_len = (nbytes - 1) * 8 + (7 - trailing)
            rem = bit_len % 8
            if rem:
                payload = payload[:-1] + bytes([last & ((0xFF << (8 - rem)) & 0xFF)])
            else:
                payload = payload[:-1]
        else:
            bit_len = nbytes * 8
        refs = [rd(size) for _ in range(refs_n)]
        raw.append((bool(d1 & 8), payload, bit_len, refs))
    if pos != end:
        raise CellError("BoC size mismatch")
    built: list[Cell | None] = [None] * cells_n
    for i in range(cells_n - 1, -1, -1):
        exotic, payload, bit_len, refs = raw[i]
        children: list[Cell] = []
        for r in refs:
            if r <= i or r >= cells_n:
                raise CellError("bad ref order")
            child = built[r]
            if child is None:
                raise CellError("unresolved cell reference")
            children.append(child)
        built[i] = Cell(payload, bit_len, children, exotic=exotic)
    if root_idx >= cells_n:
        raise CellError("bad root index")
    root = built[root_idx]
    if root is None:
        raise CellError("unresolved root cell")
    return root


def _topo(root: Cell) -> list[Cell]:
    done: set[bytes] = set()
    result: list[Cell] = []

    def dfs(c: Cell) -> None:
        h = c.hash()
        if h in done:
            return
        for r in c.refs:
            dfs(r)
        done.add(h)
        result.append(c)

    dfs(root)
    result.reverse()
    return result


def serialize_boc(root: Cell, *, with_crc: bool = True) -> bytes:
    order = _topo(root)
    index = {c.hash(): i for i, c in enumerate(order)}
    n = len(order)
    size = max(1, (n.bit_length() + 7) // 8)
    body = bytearray()
    for c in order:
        body.append(c.d1())
        body.append(c.d2())
        body += c.padded_data()
        for r in c.refs:
            body += index[r.hash()].to_bytes(size, "big")
    off_bytes = max(1, (len(body).bit_length() + 7) // 8)
    out = bytearray(BOC_MAGIC)
    out.append((0x40 if with_crc else 0) | size)
    out.append(off_bytes)
    out += n.to_bytes(size, "big") + (1).to_bytes(size, "big") + (0).to_bytes(size, "big")
    out += len(body).to_bytes(off_bytes, "big")
    out += (0).to_bytes(size, "big")
    out += body
    if with_crc:
        out += crc32c(bytes(out)).to_bytes(4, "little")
    return bytes(out)


def boc_to_base64(root: Cell, *, with_crc: bool = True) -> str:
    return base64.b64encode(serialize_boc(root, with_crc=with_crc)).decode("ascii")
