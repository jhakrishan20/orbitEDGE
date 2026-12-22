# ADR 0003 — Downlink chunks are 60 KiB, not 64 KiB

- **Status:** proposed at M6 (for review)
- **Brief:** §6.10 "default chunk 64 KiB (UDP-friendly; configurable)"

## Context

A CHUNK packet is one CBOR map in one UDP datagram:
`{t, product_id, pass_id, idx, total, len, crc32c, data}`. The largest UDP payload is
65,507 bytes. A 65,536-byte `data` field alone exceeds it, before any framing.

## Decision

`downlink_protocol.chunk_bytes` defaults to 61,440 (60 KiB). This leaves 4 KiB for the CBOR
framing, which is about 80 bytes in practice. The value lives in `config/services/common.yaml`
so that both ends read the same number. `protocol.check_chunk_bytes` refuses any value whose
CHUNK cannot fit one datagram.

## Consequences

- The packet format is unchanged. Only the default value changes.
- A real link would use CCSDS framing, which is out of MVP scope (§14), so the number is a
  dev choice.
