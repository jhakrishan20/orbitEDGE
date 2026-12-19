// Contract layout (compile-time static_asserts in the headers) + CRC32C vectors.
#include <array>
#include <cstdint>
#include <random>

#include <gtest/gtest.h>

#include "oe/block.h"
#include "oe/crc32c.hpp"
#include "oe/frame.h"
#include "oe/ids.h"
#include "oe/ring.h"

TEST(Crc32c, KnownVectors) {
  EXPECT_EQ(oe::crc32c_sw("", 0), 0u);
  EXPECT_EQ(oe::crc32c_sw("123456789", 9), 0xE3069283u);  // CRC-32C check value
}

TEST(Crc32c, SlicingBy8MatchesBytewise) {
  std::mt19937 rng(777);
  std::array<uint8_t, 4099> buf{};
  for (auto& b : buf) b = static_cast<uint8_t>(rng());
  for (size_t off = 0; off < 8; ++off) {  // unaligned starts
    for (size_t len = 0; len + off <= buf.size(); len += 13) {
      ASSERT_EQ(oe::crc32c_bytewise(buf.data() + off, len), oe::crc32c_sw(buf.data() + off, len))
          << "off=" << off << " len=" << len;
    }
  }
  // Continuation: crc(a+b) == crc(b, crc(a)).
  const uint32_t whole = oe::crc32c_sw(buf.data(), buf.size());
  const uint32_t part = oe::crc32c_sw(buf.data(), 1000);
  EXPECT_EQ(whole, oe::crc32c_sw(buf.data() + 1000, buf.size() - 1000, part));
}

TEST(Crc32c, HardwareMatchesSoftware) {
#if defined(__ARM_FEATURE_CRC32)
  std::mt19937 rng(12345);
  std::array<uint8_t, 1031> buf{};
  for (auto& b : buf) b = static_cast<uint8_t>(rng());
  for (size_t len = 0; len <= buf.size(); len += 7) {
    EXPECT_EQ(oe::crc32c_sw(buf.data(), len), oe::crc32c_hw(buf.data(), len)) << "len=" << len;
  }
#else
  GTEST_SKIP() << "ARMv8 CRC32 not available on this target; software path only.";
#endif
}

TEST(Contracts, HeaderSizes) {
  EXPECT_EQ(sizeof(oe::oe_block_hdr_t), 72u);
  EXPECT_EQ(sizeof(oe::oe_frame_hdr_t), 88u);
  EXPECT_EQ(sizeof(oe::oe_cq_entry_t), 16u);
  EXPECT_EQ(oe::OE_BLOCK_MAGIC, 0x4F45424Bu);
  EXPECT_EQ(oe::OE_RING_MAGIC, 0x4F45524Eu);
}
