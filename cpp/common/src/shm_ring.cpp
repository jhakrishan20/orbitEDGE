#include "oe/shm_ring.hpp"

#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <algorithm>
#include <cstring>
#include <new>
#include <stdexcept>

namespace oe {

namespace {
constexpr uint64_t kPage = 4096;

std::runtime_error sys_error(const std::string& what) {
  return std::runtime_error(what + ": " + std::strerror(errno));
}

void validate_geometry(const RingGeometry& g) {
  if (g.slot_count == 0 || g.slot_count > OE_MAX_SLOTS) {
    throw std::runtime_error("ring: slot_count must be 1.." + std::to_string(OE_MAX_SLOTS));
  }
  if (g.slot_size < 128 || g.slot_size % 64 != 0) {
    throw std::runtime_error("ring: slot_size must be a multiple of 64 and >= 128");
  }
}

void init_ctrl(uint8_t* base, const RingGeometry& g) {
  auto* c = new (base) oe_ring_ctrl_t{};
  c->version = OE_RING_VERSION;
  c->stream_id = g.stream_id;
  c->slot_count = g.slot_count;
  c->slot_size = g.slot_size;
  c->slots_offset = ShmRing::slots_offset_for();
  for (uint32_t i = 0; i < g.slot_count; ++i) c->free_q[i] = i;
  c->free_tail.store(0, std::memory_order_relaxed);
  c->cq_head.store(0, std::memory_order_relaxed);
  c->cq_tail.store(0, std::memory_order_relaxed);
  c->blocks_produced.store(0, std::memory_order_relaxed);
  c->blocks_dropped.store(0, std::memory_order_relaxed);
  c->bytes_produced.store(0, std::memory_order_relaxed);
  c->producer_heartbeat_ns.store(0, std::memory_order_relaxed);
  c->free_head.store(g.slot_count, std::memory_order_relaxed);  // every slot is free
  // Magic last: an attaching consumer that sees it sees a fully initialised ring.
  std::atomic_thread_fence(std::memory_order_release);
  reinterpret_cast<std::atomic<uint32_t>*>(&c->magic)->store(OE_RING_MAGIC,
                                                             std::memory_order_release);
}
}  // namespace

uint64_t ShmRing::slots_offset_for() noexcept {
  return (sizeof(oe_ring_ctrl_t) + kPage - 1) / kPage * kPage;
}

uint64_t ShmRing::map_size_for(const RingGeometry& g) noexcept {
  return slots_offset_for() + uint64_t{g.slot_count} * g.slot_size;
}

std::unique_ptr<ShmRing> ShmRing::create(const std::string& name, const RingGeometry& g) {
  validate_geometry(g);
  ::shm_unlink(name.c_str());  // replace a stale object from a previous run
  const int fd = ::shm_open(name.c_str(), O_CREAT | O_EXCL | O_RDWR, 0660);
  if (fd < 0) throw sys_error("shm_open(create " + name + ")");
  const uint64_t size = map_size_for(g);
  if (::ftruncate(fd, static_cast<off_t>(size)) != 0) {
    ::close(fd);
    ::shm_unlink(name.c_str());
    throw sys_error("ftruncate(" + name + ")");
  }
  // Reserve every page now: ftruncate alone leaves a sparse object, and a full /dev/shm
  // would then SIGBUS the producer on its first write instead of failing here.
  if (const int e = ::posix_fallocate(fd, 0, static_cast<off_t>(size)); e != 0) {
    ::close(fd);
    ::shm_unlink(name.c_str());
    throw std::runtime_error("posix_fallocate(" + name + ", " + std::to_string(size) +
                             " B): " + std::strerror(e) + " (is /dev/shm large enough?)");
  }
  void* p = ::mmap(nullptr, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  if (p == MAP_FAILED) {
    ::close(fd);
    ::shm_unlink(name.c_str());
    throw sys_error("mmap(" + name + ")");
  }
  std::unique_ptr<ShmRing> r(new ShmRing());
  r->name_ = name;
  r->fd_ = fd;
  r->base_ = static_cast<uint8_t*>(p);
  r->map_size_ = size;
  init_ctrl(r->base_, g);
  r->ctrl_ = std::launder(reinterpret_cast<oe_ring_ctrl_t*>(r->base_));
  return r;
}

std::unique_ptr<ShmRing> ShmRing::attach(const std::string& name) {
  const int fd = ::shm_open(name.c_str(), O_RDWR, 0);
  if (fd < 0) {
    if (errno == ENOENT) return nullptr;
    throw sys_error("shm_open(attach " + name + ")");
  }
  struct stat st {};
  if (::fstat(fd, &st) != 0) {
    ::close(fd);
    throw sys_error("fstat(" + name + ")");
  }
  const auto size = static_cast<uint64_t>(st.st_size);
  if (size < sizeof(oe_ring_ctrl_t)) {
    ::close(fd);
    return nullptr;  // producer still sizing it; caller retries
  }
  void* p = ::mmap(nullptr, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  if (p == MAP_FAILED) {
    ::close(fd);
    throw sys_error("mmap(" + name + ")");
  }
  std::unique_ptr<ShmRing> r(new ShmRing());
  r->name_ = name;
  r->fd_ = fd;
  r->base_ = static_cast<uint8_t*>(p);
  r->map_size_ = size;
  r->ctrl_ = std::launder(reinterpret_cast<oe_ring_ctrl_t*>(r->base_));
  const auto* c = r->ctrl_;
  const uint32_t magic = reinterpret_cast<const std::atomic<uint32_t>*>(&c->magic)->load(
      std::memory_order_acquire);
  if (magic != OE_RING_MAGIC || c->version != OE_RING_VERSION) {
    // Possibly mid-initialisation (magic is written by placement-new before geometry);
    // let the caller retry rather than accept a half-built ring.
    return nullptr;
  }
  if (c->slot_count == 0 || c->slot_count > OE_MAX_SLOTS ||
      size < c->slots_offset + uint64_t{c->slot_count} * c->slot_size) {
    throw std::runtime_error("ring " + name + ": geometry does not fit the mapping");
  }
  return r;
}

std::unique_ptr<ShmRing> ShmRing::create_anonymous(const RingGeometry& g) {
  validate_geometry(g);
  const uint64_t size = map_size_for(g);
  void* p = ::mmap(nullptr, size, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
  if (p == MAP_FAILED) throw sys_error("mmap(anonymous ring)");
  std::unique_ptr<ShmRing> r(new ShmRing());
  r->name_ = "<anonymous>";
  r->base_ = static_cast<uint8_t*>(p);
  r->map_size_ = size;
  init_ctrl(r->base_, g);
  r->ctrl_ = std::launder(reinterpret_cast<oe_ring_ctrl_t*>(r->base_));
  return r;
}

ShmRing::~ShmRing() {
  if (base_) ::munmap(base_, map_size_);
  if (fd_ >= 0) ::close(fd_);
}

void ShmRing::unlink() noexcept {
  if (fd_ >= 0) ::shm_unlink(name_.c_str());
}

std::vector<uint32_t> ShmRing::unaccounted() const {
  const uint32_t n = ctrl_->slot_count;
  std::vector<bool> seen(n, false);
  // Free list: [free_tail, free_head). free_head is the consumer's (ours, stable); the
  // producer only advances free_tail, and only the consumer writes free_q entries.
  const uint64_t fh = ctrl_->free_head.load(std::memory_order_acquire);
  const uint64_t ft = ctrl_->free_tail.load(std::memory_order_acquire);
  for (uint64_t i = ft; i < fh; ++i) {
    const uint32_t s = ctrl_->free_q[i % OE_MAX_SLOTS];
    if (s < n) seen[s] = true;
  }
  // Completion queue: [cq_tail, cq_head). cq_tail is ours; entries below cq_head are
  // published (release) before cq_head moves.
  const uint64_t ct = ctrl_->cq_tail.load(std::memory_order_acquire);
  const uint64_t ch = ctrl_->cq_head.load(std::memory_order_acquire);
  for (uint64_t i = ct; i < ch; ++i) {
    const uint32_t s = ctrl_->cq[i % OE_MAX_SLOTS].slot;
    if (s < n) seen[s] = true;
  }
  std::vector<uint32_t> out;
  for (uint32_t s = 0; s < n; ++s) {
    if (!seen[s]) out.push_back(s);
  }
  return out;
}

int ShmRing::lock_in_ram() noexcept {
  return ::mlock(base_, map_size_) == 0 ? 0 : errno;
}

int ShmRing::name_state() const noexcept {
  if (fd_ < 0) return 1;  // anonymous ring: no name to lose
  const int fd = ::shm_open(name_.c_str(), O_RDONLY, 0);
  if (fd < 0) return errno == ENOENT ? -1 : 1;  // other errors: assume unchanged
  struct stat a {}, b {};
  const bool ok = ::fstat(fd, &a) == 0 && ::fstat(fd_, &b) == 0;
  ::close(fd);
  if (!ok) return 1;
  return (a.st_dev == b.st_dev && a.st_ino == b.st_ino) ? 1 : 0;
}

std::optional<uint32_t> ShmRing::take_free() noexcept {
  const uint64_t tail = ctrl_->free_tail.load(std::memory_order_relaxed);
  const uint64_t head = ctrl_->free_head.load(std::memory_order_acquire);
  if (tail == head) return std::nullopt;
  const uint32_t s = ctrl_->free_q[tail % OE_MAX_SLOTS];
  ctrl_->free_tail.store(tail + 1, std::memory_order_release);
  return s;
}

void ShmRing::post(uint32_t s, uint32_t length, uint32_t status) noexcept {
  const uint64_t head = ctrl_->cq_head.load(std::memory_order_relaxed);
  ctrl_->cq[head % OE_MAX_SLOTS] = oe_cq_entry_t{s, length, status, 0};
  ctrl_->cq_head.store(head + 1, std::memory_order_release);
}

uint32_t ShmRing::outstanding() const noexcept {
  const uint64_t head = ctrl_->free_head.load(std::memory_order_acquire);
  const uint64_t tail = ctrl_->free_tail.load(std::memory_order_acquire);
  return ctrl_->slot_count - static_cast<uint32_t>(head - tail);
}

std::optional<oe_cq_entry_t> ShmRing::poll_cq() noexcept {
  const uint64_t tail = ctrl_->cq_tail.load(std::memory_order_relaxed);
  const uint64_t head = ctrl_->cq_head.load(std::memory_order_acquire);
  if (tail == head) return std::nullopt;
  const oe_cq_entry_t e = ctrl_->cq[tail % OE_MAX_SLOTS];
  ctrl_->cq_tail.store(tail + 1, std::memory_order_release);
  return e;
}

void ShmRing::release(uint32_t s) noexcept {
  const uint64_t head = ctrl_->free_head.load(std::memory_order_relaxed);
  ctrl_->free_q[head % OE_MAX_SLOTS] = s;
  ctrl_->free_head.store(head + 1, std::memory_order_release);
}

}  // namespace oe
