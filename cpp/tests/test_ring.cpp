// C1 ring (shm_ring) — SPSC queues, never-blocking producer, cross-thread integrity.
#include <unistd.h>

#include <atomic>
#include <cstring>
#include <thread>
#include <vector>

#include <gtest/gtest.h>

#include "oe/shm_ring.hpp"

namespace {
oe::RingGeometry geom(uint32_t n, uint64_t size = 4096) {
  oe::RingGeometry g;
  g.stream_id = 1;
  g.slot_count = n;
  g.slot_size = size;
  return g;
}
}  // namespace

TEST(Ring, StartsWithAllSlotsFree) {
  auto r = oe::ShmRing::create_anonymous(geom(8));
  EXPECT_EQ(r->outstanding(), 0u);
  EXPECT_EQ(r->ctrl()->magic, oe::OE_RING_MAGIC);
  EXPECT_EQ(r->ctrl()->slots_offset % 4096, 0u);
  for (uint32_t i = 0; i < 8; ++i) {
    auto s = r->take_free();
    ASSERT_TRUE(s.has_value());
    EXPECT_EQ(*s, i);
  }
  EXPECT_EQ(r->outstanding(), 8u);
  EXPECT_FALSE(r->take_free().has_value()) << "no free slot -> producer must drop, not wait";
}

TEST(Ring, CompletionQueueIsFifoAndReleaseRecyclesSlots) {
  auto r = oe::ShmRing::create_anonymous(geom(4));
  for (int round = 0; round < 200; ++round) {  // wraps the OE_MAX_SLOTS index space
    auto s = r->take_free();
    ASSERT_TRUE(s);
    r->post(*s, 100u + static_cast<uint32_t>(round), 0);
    auto e = r->poll_cq();
    ASSERT_TRUE(e);
    EXPECT_EQ(e->slot, *s);
    EXPECT_EQ(e->length, 100u + static_cast<uint32_t>(round));
    EXPECT_FALSE(r->poll_cq());
    r->release(e->slot);
  }
  EXPECT_EQ(r->outstanding(), 0u);
}

TEST(Ring, RejectsBadGeometry) {
  EXPECT_THROW(oe::ShmRing::create_anonymous(geom(0)), std::runtime_error);
  EXPECT_THROW(oe::ShmRing::create_anonymous(geom(oe::OE_MAX_SLOTS + 1)), std::runtime_error);
  EXPECT_THROW(oe::ShmRing::create_anonymous(geom(4, 100)), std::runtime_error);
}

// Producer thread never blocks; a slow consumer causes counted drops, and every
// produced block arrives intact, in order.
TEST(Ring, ProducerDropsWhenConsumerIsSlowAndNothingIsLost) {
  auto r = oe::ShmRing::create_anonymous(geom(8, 256));
  constexpr uint64_t kBlocks = 20000;
  std::atomic<bool> done{false};
  uint64_t produced = 0, dropped = 0;

  std::thread producer([&] {
    for (uint64_t seq = 0; seq < kBlocks; ++seq) {
      auto s = r->take_free();
      if (!s) {
        ++dropped;
        continue;
      }
      uint8_t* p = r->slot(*s);
      std::memcpy(p, &seq, sizeof(seq));
      std::memset(p + 8, static_cast<int>(seq & 0xFF), 120);
      r->post(*s, 128, 0);
      ++produced;
    }
    done = true;
  });

  uint64_t received = 0, last = 0;
  bool first = true, corrupt = false, out_of_order = false;
  while (!done.load() || r->ctrl()->cq_head.load() != r->ctrl()->cq_tail.load()) {
    auto e = r->poll_cq();
    if (!e) continue;
    const uint8_t* p = r->slot(e->slot);
    uint64_t seq;
    std::memcpy(&seq, p, 8);
    for (int i = 0; i < 120; ++i) corrupt |= (p[8 + i] != static_cast<uint8_t>(seq & 0xFF));
    if (!first && seq <= last) out_of_order = true;
    first = false;
    last = seq;
    ++received;
    if (received % 7 == 0) ::usleep(50);  // a deliberately slow consumer
    r->release(e->slot);
  }
  producer.join();
  EXPECT_EQ(produced + dropped, kBlocks);  // I8
  EXPECT_EQ(received, produced);
  EXPECT_GT(dropped, 0u) << "slow consumer should have forced drops";
  EXPECT_FALSE(corrupt);
  EXPECT_FALSE(out_of_order);
}

TEST(Ring, ShmCreateAttachShareState) {
  const std::string name = "/oe_ring_gtest_" + std::to_string(::getpid());
  auto prod = oe::ShmRing::create(name, geom(4, 1024));
  auto cons = oe::ShmRing::attach(name);
  ASSERT_TRUE(cons);
  EXPECT_EQ(cons->slot_count(), 4u);
  EXPECT_EQ(cons->slot_size(), 1024u);
  auto s = prod->take_free();
  ASSERT_TRUE(s);
  std::memcpy(prod->slot(*s), "hello", 6);
  prod->post(*s, 6, 0);
  auto e = cons->poll_cq();
  ASSERT_TRUE(e);
  EXPECT_STREQ(reinterpret_cast<const char*>(cons->slot(e->slot)), "hello");
  cons->release(e->slot);
  EXPECT_EQ(prod->outstanding(), 0u);
  prod->unlink();
  EXPECT_EQ(oe::ShmRing::attach(name), nullptr);
}
