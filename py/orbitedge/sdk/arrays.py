"""OEA1: the array container used by onboard products (L1 rasters, masks, quick-looks).

Layout (little-endian):

    b"OEA1" | u32 header_len | canonical CBOR header | zero pad to a 64-byte boundary | data

header = {dtype: str, shape: [int], order: "C", meta: map}. The data are the raw C-order
array bytes, so a reader can view them in place (np.frombuffer over an mmap, no copy).
The format is self-describing so the ground gateway (M6) can decode products without
knowing which plugin wrote them.
"""
from __future__ import annotations

import struct
from typing import Any, BinaryIO

import cbor2
import numpy as np

MAGIC = b"OEA1"
ALIGN = 64
_DTYPES = {"uint8", "uint16", "int16", "uint32", "int32", "float32", "float64", "complex64"}


def header_bytes(dtype: np.dtype[Any] | str, shape: tuple[int, ...],
                 meta: dict[str, Any] | None = None) -> bytes:
    name = np.dtype(dtype).name
    if name not in _DTYPES:
        raise ValueError(f"dtype {name} not supported by OEA1")
    hdr = cbor2.dumps({"dtype": name, "shape": [int(s) for s in shape], "order": "C",
                       "meta": meta or {}}, canonical=True)
    head = MAGIC + struct.pack("<I", len(hdr)) + hdr
    pad = (-len(head)) % ALIGN
    return head + b"\0" * pad


def encode(arr: np.ndarray, meta: dict[str, Any] | None = None) -> bytes:
    a = np.ascontiguousarray(arr)
    return header_bytes(a.dtype, a.shape, meta) + a.tobytes()


def write(fh: BinaryIO, arr: np.ndarray, meta: dict[str, Any] | None = None) -> int:
    a = np.ascontiguousarray(arr)
    head = header_bytes(a.dtype, a.shape, meta)
    fh.write(head)
    fh.write(a.data.cast("B"))
    return len(head) + a.nbytes


def decode(buf: bytes | bytearray | memoryview | Any) -> tuple[np.ndarray, dict[str, Any]]:
    """View an OEA1 buffer (bytes or mmap) as (array, meta). No copy for mmaps/bytes."""
    mv = memoryview(buf)
    if bytes(mv[:4]) != MAGIC:
        raise ValueError("not an OEA1 array product")
    (hlen,) = struct.unpack("<I", mv[4:8])
    hdr = cbor2.loads(bytes(mv[8:8 + hlen]))
    off = 8 + hlen
    off += (-off) % ALIGN
    dtype = np.dtype(str(hdr["dtype"]))
    shape = tuple(int(s) for s in hdr["shape"])
    count = int(np.prod(shape)) if shape else 1
    if off + count * dtype.itemsize > len(mv):
        raise ValueError("OEA1 data shorter than its header says")
    arr = np.frombuffer(mv, dtype=dtype, count=count, offset=off).reshape(shape)
    return arr, dict(hdr.get("meta", {}))
