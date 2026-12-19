// OrbitEdge frozen contract — C1 block header (BRIEF §6.2).
// First bytes of every ring slot. All fields little-endian, naturally aligned
// (both targets are 64-bit little-endian: x86-64 and aarch64 LP64).
// Mirrored in py/orbitedge/contracts/block.py.
#pragma once
#include <cstddef>
#include <cstdint>

#include "oe/ids.h"

namespace oe {

inline constexpr uint32_t OE_BLOCK_MAGIC = 0x4F45424Bu;  // "OEBK"
inline constexpr uint16_t OE_BLOCK_VERSION = 1;

struct oe_block_hdr_t {
  uint32_t magic;             // OE_BLOCK_MAGIC
  uint16_t version;           // OE_BLOCK_VERSION
  uint16_t stream_id;
  uint64_t seq;               // source sequence counter, +1 per block produced
  uint64_t fpga_time_ns;      // FPGA time tag (sim: FC mission time + offset/drift)
  uint32_t payload_len;       // bytes after this header
  uint32_t drops_since_last;
  uint16_t kind;              // BlockKind
  uint16_t flags;             // BlockFlags
  uint32_t lines;             // echo lines (SAR) or image lines (MSI)
  uint32_t samples_or_px;     // range samples (SAR) or pixels per line (MSI)
  uint32_t bands;             // MSI: 7, SAR: 1
  uint32_t first_line_index;  // index within the acquisition
  uint32_t crc32c;            // CRC32C of payload
  uint8_t reserved[16];
};

// NOTE (contract discrepancy, raised in docs/gates/M1.md): the BRIEF §6.2 comment
// says "80 bytes", but the listed fields with reserved[16] sum to 72 under natural
// alignment (no interior padding — every field is already aligned). We implement the
// fields exactly as written and assert the real size (72). Reaching 80 would need
// reserved[24]; awaiting the architect's decision.
static_assert(sizeof(oe_block_hdr_t) == 72, "oe_block_hdr_t must be 72 bytes");
static_assert(alignof(oe_block_hdr_t) == 8, "oe_block_hdr_t must be 8-byte aligned");
static_assert(offsetof(oe_block_hdr_t, magic) == 0, "");
static_assert(offsetof(oe_block_hdr_t, version) == 4, "");
static_assert(offsetof(oe_block_hdr_t, stream_id) == 6, "");
static_assert(offsetof(oe_block_hdr_t, seq) == 8, "");
static_assert(offsetof(oe_block_hdr_t, fpga_time_ns) == 16, "");
static_assert(offsetof(oe_block_hdr_t, payload_len) == 24, "");
static_assert(offsetof(oe_block_hdr_t, drops_since_last) == 28, "");
static_assert(offsetof(oe_block_hdr_t, kind) == 32, "");
static_assert(offsetof(oe_block_hdr_t, flags) == 34, "");
static_assert(offsetof(oe_block_hdr_t, lines) == 36, "");
static_assert(offsetof(oe_block_hdr_t, samples_or_px) == 40, "");
static_assert(offsetof(oe_block_hdr_t, bands) == 44, "");
static_assert(offsetof(oe_block_hdr_t, first_line_index) == 48, "");
static_assert(offsetof(oe_block_hdr_t, crc32c) == 52, "");
static_assert(offsetof(oe_block_hdr_t, reserved) == 56, "");

}  // namespace oe
