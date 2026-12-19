"""Unit tests for scenegen building blocks (fast; no full-scene generation)."""
import io

import numpy as np
import pytest

from orbitedge.contracts import ids
from orbitedge.contracts.block import BlockHeader
from orbitedge.tools.scenegen import msi, sar
from orbitedge.tools.scenegen.baq import decode_block, encode_block
from orbitedge.tools.scenegen.oescene import SceneWriter, iter_blocks, read_header


def _sqnr_db(x: np.ndarray, y: np.ndarray) -> float:
    return float(10 * np.log10(np.sum(np.abs(x) ** 2) / np.sum(np.abs(x - y) ** 2)))


def test_baq_roundtrip_quality_and_size():
    rng = np.random.default_rng(0)
    x = ((rng.standard_normal((8, 1024)) + 1j * rng.standard_normal((8, 1024))) / np.sqrt(2))
    data = encode_block(x)
    assert len(data) == 8 * (1024 // 128) * 130  # float16 scale + 128 packed bytes
    y = decode_block(data, 8, 1024)
    assert y.shape == x.shape and y.dtype == np.complex64
    assert _sqnr_db(x, y) > 15.0  # 4-bit BAQ on Gaussian data


def test_baq_exact_levels_and_zero():
    # Values on the quantiser grid (k * scale, |k| <= 7) must decode exactly.
    levels = np.arange(-7, 8, dtype=np.float32)
    x = np.tile(levels, 128 // 15 + 1)[:128].astype(np.complex64) * (1 + 1j)
    y = decode_block(encode_block(x.reshape(1, 128)), 1, 128)[0]
    assert np.allclose(x, y, atol=1e-6)
    z = np.zeros((1, 128), np.complex64)
    assert np.all(decode_block(encode_block(z), 1, 128) == 0)


def test_baq_rejects_non_multiple_of_128():
    with pytest.raises(ValueError):
        encode_block(np.zeros((1, 100), np.complex64))


def test_oescene_roundtrip_and_crc_detection():
    buf = io.BytesIO()
    w = SceneWriter(buf, {"scene": "t", "n_blocks": 2})
    payloads = [b"\x01\x02\x03\x04", b"hello oescene"]
    for i, p in enumerate(payloads):
        w.add_block(BlockHeader(stream_id=ids.OE_STREAM_SAR0, seq=i), p)

    buf.seek(0)
    assert read_header(buf) == {"scene": "t", "n_blocks": 2}
    got = list(iter_blocks(buf))
    assert [p for _, p in got] == payloads
    assert [h.seq for h, _ in got] == [0, 1]
    assert all(h.payload_len == len(p) for h, p in got)

    # Flip one payload byte: reading must fail, not silently replay corrupt data.
    raw = bytearray(buf.getvalue())
    raw[-1] ^= 0xFF
    bad = io.BytesIO(bytes(raw))
    read_header(bad)
    with pytest.raises(ValueError, match="CRC32C mismatch"):
        list(iter_blocks(bad))


def test_sar_chirp_is_baseband_centred():
    """Regression: the chirp band must sit inside +-FS/2 (no Nyquist wrap)."""
    rep = sar._replica()
    spec = np.abs(np.fft.fft(rep)) ** 2
    f = np.fft.fftfreq(rep.size, d=1 / sar.FS)
    in_band = np.abs(f) <= sar.BW / 2 * 1.08
    assert spec[in_band].sum() / spec.sum() > 0.99
    # Up-chirp: instantaneous frequency increases across the pulse.
    ph = np.unwrap(np.angle(rep[: sar.TP_SAMPLES]))
    inst_f = np.diff(ph) * sar.FS / (2 * np.pi)
    assert inst_f[10] < 0 < inst_f[-10]


def test_sar_targets_deterministic_and_central():
    a = sar.maritime_targets(1001)
    b = sar.maritime_targets(1001)
    assert a == b and len(a) == 12
    for t in a:
        assert sar.N_RANGE // 4 <= t.range_bin < 3 * sar.N_RANGE // 4
        assert sar.N_PULSES // 4 <= t.az_bin < 3 * sar.N_PULSES // 4
        assert 0.5 <= t.rcs <= 3.0


def test_msi_cloud_model_hits_target_fraction():
    field = msi._cloud_field(2001)
    assert field.shape == (msi.N_LINES, msi.N_PX)
    assert np.array_equal(field, msi._cloud_field(2001))  # deterministic
    for target in (0.85, 0.10):
        thr = np.quantile(field, 1 - target)
        assert abs(float((field > thr).mean()) - target) < 0.005
