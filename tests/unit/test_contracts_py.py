"""Pure-Python contract checks: CRC32C vectors, header self round-trip, manifest signing."""
from nacl.signing import SigningKey

from orbitedge.contracts import block, frame
from orbitedge.contracts.crc32c import crc32c
from orbitedge.contracts.manifest import Manifest


def test_crc32c_vectors():
    assert crc32c(b"") == 0x00000000
    assert crc32c(b"123456789") == 0xE3069283  # CRC-32C check value


def test_crc32c_continuable():
    assert crc32c(b"3456789", crc32c(b"12")) == crc32c(b"123456789")


def test_block_header_self_roundtrip():
    b = block.BlockHeader(
        stream_id=1, seq=42, fpga_time_ns=123456789, payload_len=4096,
        drops_since_last=3, kind=1, flags=1, lines=256, samples_or_px=4096, bands=1,
        first_line_index=512, crc32c=0xDEADBEEF, reserved=bytes(range(16)),
    )
    assert len(b.pack()) == block.SIZE == 72
    assert block.BlockHeader.unpack(b.pack()) == b


def test_frame_header_self_roundtrip():
    f = frame.FrameHeader(
        stream_id=2, kind=4, sample_fmt=2, t_start_ns=1000, t_end_ns=2000, seq_first=10,
        seq_last=20, dims=(2048, 128, 7), acq_id=0xAABBCCDD, quality_flags=2,
        payload_bytes=65536, ring_slot=7, time_base_version=1,
    )
    assert len(f.pack()) == frame.SIZE == 88
    assert frame.FrameHeader.unpack(f.pack()) == f


def test_manifest_sign_verify_and_tamper():
    sk = SigningKey.generate()
    vk = sk.verify_key
    m = Manifest(product_id=1, acq_id=2, type="sar.l0.echo", level="L0",
                 size=1024, priority_initial=10.0, retention_class="R2")
    m.sign(sk)
    assert m.verify(vk)

    # Tampering with any signed field must break verification.
    m.size = 2048
    assert not m.verify(vk)


def test_manifest_cbor_roundtrip_preserves_signature():
    sk = SigningKey.generate()
    m = Manifest(product_id=7, acq_id=9, type="alert.ship", level="DERIVED",
                 retention_class="R0", priority_initial=1500.0,
                 footprint=[[12.9, 77.6], [13.0, 77.7]], extra={"n_detections": 12})
    m.sign(sk)
    m2 = Manifest.from_cbor(m.to_cbor())
    assert m2 == m
    assert m2.verify(sk.verify_key)
