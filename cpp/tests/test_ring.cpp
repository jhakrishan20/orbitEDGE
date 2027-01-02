// C1 ring (shm_ring) — SPSC queues, never-blocking producer, cross-thread integrity.
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>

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

// Fault handling: which slots a restarted consumer can prove nobody else holds.
TEST(Ring, UnaccountedIsHeldByConsumerOrBeingWritten) {
  auto r = oe::ShmRing::create_anonymous(geom(8));
  EXPECT_TRUE(r->unaccounted().empty()) << "fresh ring: every slot is free";
  auto a = r->take_free(), b = r->take_free(), c = r->take_free();
  ASSERT_TRUE(a && b && c);
  r->post(*a, 10, 0);
  r->post(*b, 10, 0);
  auto e = r->poll_cq();  // consumer holds a; b waits in the CQ; producer still writes c
  ASSERT_TRUE(e);
  EXPECT_EQ(r->unaccounted(), (std::vector<uint32_t>{*a, *c}));
  r->release(*a);
  EXPECT_EQ(r->unaccounted(), (std::vector<uint32_t>{*c}));
  r->post(*c, 10, 0);
  EXPECT_TRUE(r->unaccounted().empty());
}

// A consumer that dies holding slots leaks them; a new consumer on the same shm finds
// exactly those slots and returning them restores the ring's full capacity.
TEST(Ring, RestartedConsumerReclaimsSlotsLeakedByACrash) {
  const std::string name = "/oe_ring_gtest_leak_" + std::to_string(::getpid());
  auto prod = oe::ShmRing::create(name, geom(6, 1024));
  std::vector<uint32_t> held;
  {
    auto dead = oe::ShmRing::attach(name);
    ASSERT_TRUE(dead);
    for (int i = 0; i < 4; ++i) {
      auto s = prod->take_free();
      ASSERT_TRUE(s);
      prod->post(*s, 8, 0);
    }
    for (int i = 0; i < 3; ++i) held.push_back(dead->poll_cq()->slot);  // then it "crashes"
  }
  auto fresh = oe::ShmRing::attach(name);
  ASSERT_TRUE(fresh);
  EXPECT_EQ(fresh->unaccounted(), held) << "the one block still in the CQ is not leaked";
  for (auto s : fresh->unaccounted()) fresh->release(s);
  auto last = fresh->poll_cq();  // the queued block is still delivered
  ASSERT_TRUE(last);
  fresh->release(last->slot);
  EXPECT_EQ(prod->outstanding(), 0u) << "full capacity after reclaim";
  int taken = 0;
  while (prod->take_free()) ++taken;
  EXPECT_EQ(taken, 6);
  prod->unlink();
}

TEST(Ring, NameStateSeesARecreatedOrRemovedRing) {
  const std::string name = "/oe_ring_gtest_name_" + std::to_string(::getpid());
  auto prod = oe::ShmRing::create(name, geom(4, 1024));
  auto cons = oe::ShmRing::attach(name);
  ASSERT_TRUE(cons);
  EXPECT_EQ(cons->name_state(), 1);
  auto prod2 = oe::ShmRing::create(name, geom(4, 1024));  // producer restarted
  EXPECT_EQ(cons->name_state(), 0) << "consumer still maps the old, unlinked object";
  auto cons2 = oe::ShmRing::attach(name);
  ASSERT_TRUE(cons2);
  EXPECT_EQ(cons2->name_state(), 1);
  prod2->unlink();
  EXPECT_EQ(cons2->name_state(), -1);
  EXPECT_EQ(oe::ShmRing::create_anonymous(geom(2))->name_state(), 1);
}

TEST(Ring, CreateReservesEveryPageAndLockIsBestEffort) {
  const std::string name = "/oe_ring_gtest_lock_" + std::to_string(::getpid());
  auto prod = oe::ShmRing::create(name, geom(4, 65536));
  struct stat st {};
  ASSERT_EQ(::fstat(prod->fd(), &st), 0);
  EXPECT_GE(static_cast<uint64_t>(st.st_blocks) * 512, prod->map_size())
      << "posix_fallocate: the pages exist now, not at the first write";
  const int e = prod->lock_in_ram();
  EXPECT_TRUE(e == 0 || e == ENOMEM || e == EPERM || e == EAGAIN) << e;
  prod->unlink();
}
