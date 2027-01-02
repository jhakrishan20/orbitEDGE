// OrbitEdge common: C1 DMA ring over POSIX shared memory (BRIEF §6.1).
//
// Two single-producer/single-consumer queues live in the control block:
//   free list  — consumer posts free slot indices at free_head; producer takes at free_tail.
//   completion — producer posts filled slots at cq_head; consumer takes at cq_tail.
// Indices are monotonic uint64 counters; array position = index % OE_MAX_SLOTS. At most
// slot_count entries are ever outstanding in either queue, so neither can overflow.
//
// The producer (sim FPGA, i.e. the "DMA driver") creates the object; the consumer
// (adapter) attaches. The producer never blocks: no free slot means the caller drops the
// block and counts it.
#pragma once
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <vector>

#include "oe/ring.h"

namespace oe {

struct RingGeometry {
  uint32_t stream_id = 0;
  uint32_t slot_count = 0;  // <= OE_MAX_SLOTS
  uint64_t slot_size = 0;   // bytes, multiple of 64, >= block header + max payload
};

class ShmRing {
 public:
  // Producer: create (replacing any stale object of the same name) and initialise with
  // every slot on the free list. Throws std::runtime_error on failure.
  static std::unique_ptr<ShmRing> create(const std::string& name, const RingGeometry& g);
  // Consumer: attach to an existing ring. Returns nullptr if it doesn't exist yet;
  // throws if it exists but is invalid (bad magic/version/geometry).
  static std::unique_ptr<ShmRing> attach(const std::string& name);
  // In-process ring on an anonymous mapping (unit tests).
  static std::unique_ptr<ShmRing> create_anonymous(const RingGeometry& g);

  ~ShmRing();
  ShmRing(const ShmRing&) = delete;
  ShmRing& operator=(const ShmRing&) = delete;

  static uint64_t slots_offset_for() noexcept;
  static uint64_t map_size_for(const RingGeometry& g) noexcept;

  oe_ring_ctrl_t* ctrl() noexcept { return ctrl_; }
  const oe_ring_ctrl_t* ctrl() const noexcept { return ctrl_; }
  uint8_t* slot(uint32_t idx) noexcept { return base_ + ctrl_->slots_offset + idx * ctrl_->slot_size; }
  uint64_t slot_offset(uint32_t idx) const noexcept {
    return ctrl_->slots_offset + idx * ctrl_->slot_size;
  }
  uint32_t slot_count() const noexcept { return ctrl_->slot_count; }
  uint64_t slot_size() const noexcept { return ctrl_->slot_size; }
  size_t map_size() const noexcept { return map_size_; }
  int fd() const noexcept { return fd_; }
  const std::string& name() const noexcept { return name_; }

  // --- producer side ---
  std::optional<uint32_t> take_free() noexcept;
  void post(uint32_t slot, uint32_t length, uint32_t status) noexcept;
  // Slots not on the free list (in flight or held by the consumer).
  uint32_t outstanding() const noexcept;

  // --- consumer side ---
  std::optional<oe_cq_entry_t> poll_cq() noexcept;
  void release(uint32_t slot) noexcept;

  // Remove the shm name (producer, on shutdown). Existing mappings stay valid.
  void unlink() noexcept;

  // --- fault handling (see docs/memory_utilization.md §8) ---
  // Consumer: slots in neither the free list nor the completion queue, i.e. held by the
  // consumer or being written by the producer. Only meaningful from the single consumer
  // while it is not polling or releasing. Reads the free list before the completion
  // queue: slots only move free -> producer -> cq, so a slot is missed only if the
  // producer holds it across the whole scan.
  std::vector<uint32_t> unaccounted() const;
  // Lock the mapping in RAM (no swap, no page faults on the fast path). 0 or an errno.
  int lock_in_ram() noexcept;
  // Whether the shm name still refers to the object this ring maps: 1 same, 0 the name
  // now refers to another object (the producer re-created the ring), -1 the name is gone.
  int name_state() const noexcept;

 private:
  ShmRing() = default;
  std::string name_;
  int fd_ = -1;
  uint8_t* base_ = nullptr;
  size_t map_size_ = 0;
  oe_ring_ctrl_t* ctrl_ = nullptr;
};

}  // namespace oe
