// OrbitEdge frozen contract — C1 DMA ring control block (BRIEF §6.1).
// One POSIX shm object per stream (/oe_ring_<stream>). This is the layout a real
// PCIe DMA driver would expose to user space. Used C++<->C++ (sim FPGA producer,
// adapter consumer). Mirrored (constants + field offsets) in
// py/orbitedge/contracts/ring.py.
#pragma once
#include <atomic>
#include <cstddef>
#include <cstdint>

namespace oe {

inline constexpr uint32_t OE_RING_MAGIC = 0x4F45524Eu;  // "OERN"
inline constexpr uint32_t OE_RING_VERSION = 1;
inline constexpr uint32_t OE_MAX_SLOTS = 256;  // upper bound; slot_count is <= this

struct oe_cq_entry_t {
  uint32_t slot;
  uint32_t length;
  uint32_t status;
  uint32_t reserved;
};
static_assert(sizeof(oe_cq_entry_t) == 16, "oe_cq_entry_t must be 16 bytes");

using oe_atomic_u64 = std::atomic<uint64_t>;
static_assert(oe_atomic_u64::is_always_lock_free,
              "atomic<uint64_t> must be lock-free for cross-process shm");
static_assert(sizeof(oe_atomic_u64) == 8, "atomic<uint64_t> must be 8 bytes");

struct oe_ring_ctrl_t {
  uint32_t magic;         // OE_RING_MAGIC
  uint32_t version;       // OE_RING_VERSION
  uint32_t stream_id;
  uint32_t slot_count;    // e.g. 64
  uint64_t slot_size;     // bytes, e.g. 1 MiB
  uint64_t slots_offset;  // offset of slot[0] from start of shm

  // Free list: consumer posts free slot indices; producer (FPGA) takes them.
  alignas(64) oe_atomic_u64 free_head;  // written by consumer
  alignas(64) oe_atomic_u64 free_tail;  // written by producer
  uint32_t free_q[OE_MAX_SLOTS];

  // Completion queue: producer posts filled slots; consumer takes them.
  alignas(64) oe_atomic_u64 cq_head;  // written by producer
  alignas(64) oe_atomic_u64 cq_tail;  // written by consumer
  oe_cq_entry_t cq[OE_MAX_SLOTS];

  // Producer counters (monotonic).
  alignas(64) oe_atomic_u64 blocks_produced;
  oe_atomic_u64 blocks_dropped;
  oe_atomic_u64 bytes_produced;
  oe_atomic_u64 producer_heartbeat_ns;
};

// The single-writer atomics must each sit on their own cache line (BRIEF §6.1).
static_assert(offsetof(oe_ring_ctrl_t, free_head) % 64 == 0, "free_head must be 64-aligned");
static_assert(offsetof(oe_ring_ctrl_t, free_tail) % 64 == 0, "free_tail must be 64-aligned");
static_assert(offsetof(oe_ring_ctrl_t, cq_head) % 64 == 0, "cq_head must be 64-aligned");
static_assert(offsetof(oe_ring_ctrl_t, cq_tail) % 64 == 0, "cq_tail must be 64-aligned");
static_assert(offsetof(oe_ring_ctrl_t, blocks_produced) % 64 == 0,
              "blocks_produced must be 64-aligned");
static_assert(offsetof(oe_ring_ctrl_t, magic) == 0, "");
static_assert(offsetof(oe_ring_ctrl_t, slot_size) == 16, "");

}  // namespace oe
