// OrbitEdge frozen contract — C2 frame header (adapter output, BRIEF §6.3).
// Little-endian, naturally aligned (LP64). Mirrored in py/orbitedge/contracts/frame.py.
#pragma once
#include <cstddef>
#include <cstdint>

#include "oe/ids.h"

namespace oe {

struct oe_frame_hdr_t {
  uint32_t stream_id;          // StreamId (sensor or split cal/noise)
  uint8_t kind;                // FrameKind
  uint8_t sample_fmt;          // SampleFmt
  uint16_t reserved;
  uint64_t t_start_ns;         // mission time, offset/drift corrected
  uint64_t t_end_ns;
  uint64_t seq_first;
  uint64_t seq_last;
  uint32_t dims[3];            // SAR: samples, lines, 1   MSI: px, lines, bands
  uint64_t acq_id;             // (4 bytes of padding precede this field)
  uint32_t quality_flags;      // QualityFlags
  uint32_t payload_bytes;
  uint32_t ring_slot;          // for refcount release
  uint64_t time_base_version;  // (4 bytes of padding precede this field)
};

// Natural alignment inserts 4 pad bytes before acq_id (after dims[3]) and 4 before
// time_base_version (after ring_slot); total size 88. The Python mirror reproduces
// these pads explicitly so bytes round-trip exactly.
static_assert(sizeof(oe_frame_hdr_t) == 88, "oe_frame_hdr_t must be 88 bytes");
static_assert(alignof(oe_frame_hdr_t) == 8, "oe_frame_hdr_t must be 8-byte aligned");
static_assert(offsetof(oe_frame_hdr_t, stream_id) == 0, "");
static_assert(offsetof(oe_frame_hdr_t, kind) == 4, "");
static_assert(offsetof(oe_frame_hdr_t, sample_fmt) == 5, "");
static_assert(offsetof(oe_frame_hdr_t, reserved) == 6, "");
static_assert(offsetof(oe_frame_hdr_t, t_start_ns) == 8, "");
static_assert(offsetof(oe_frame_hdr_t, t_end_ns) == 16, "");
static_assert(offsetof(oe_frame_hdr_t, seq_first) == 24, "");
static_assert(offsetof(oe_frame_hdr_t, seq_last) == 32, "");
static_assert(offsetof(oe_frame_hdr_t, dims) == 40, "");
static_assert(offsetof(oe_frame_hdr_t, acq_id) == 56, "");
static_assert(offsetof(oe_frame_hdr_t, quality_flags) == 64, "");
static_assert(offsetof(oe_frame_hdr_t, payload_bytes) == 68, "");
static_assert(offsetof(oe_frame_hdr_t, ring_slot) == 72, "");
static_assert(offsetof(oe_frame_hdr_t, time_base_version) == 80, "");

}  // namespace oe
