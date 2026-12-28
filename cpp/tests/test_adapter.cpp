// FC time model + C2 per-block classification (adapter duties, BRIEF §6.3).
#include <cstring>
#include <vector>

#include <gtest/gtest.h>

#include "oe/adapters/adapter.hpp"
#include "oe/crc32c.hpp"
#include "oe/ids.h"

namespace {
constexpr uint64_t kEpoch = 1735689600000000000ull;

oe::TimeModel model(int64_t offset, double drift) {
  oe::TimeModel tm;
  tm.epoch_ns = kEpoch;
  tm.on_time({{"t", "TIME"}, {"mission_time_ns", kEpoch + 1'000'000'000ull},
              {"time_base_version", 3}, {"fpga_offset_ns", offset}, {"fpga_drift_ppm", drift}},
             1000);
  return tm;
}

struct Blk {
  oe::oe_block_hdr_t h{};
  std::vector<uint8_t> payload;
};

Blk sar_block(uint64_t seq, uint16_t kind, uint32_t lines, uint64_t fpga_ns) {
  Blk b;
  b.h.magic = oe::OE_BLOCK_MAGIC;
  b.h.version = oe::OE_BLOCK_VERSION;
  b.h.stream_id = 1;
  b.h.seq = seq;
  b.h.kind = kind;
  b.h.lines = lines;
  b.h.samples_or_px = 256;
  b.h.bands = 1;
  b.h.fpga_time_ns = fpga_ns;
  b.payload.assign(lines * 2 * 130, static_cast<uint8_t>(seq));
  b.h.payload_len = static_cast<uint32_t>(b.payload.size());
  b.h.crc32c = oe::crc32c(b.payload.data(), b.payload.size());
  return b;
}
}  // namespace

TEST(TimeModel, FpgaMissionRoundTrip) {
  for (double drift : {0.0, 12.5, -40.0}) {
    auto tm = model(-500, drift);
    for (uint64_t el : {0ull, 1ull, 123'456'789ull, 86'400'000'000'000ull, 30ull * 86'400'000'000'000ull}) {
      const uint64_t m = kEpoch + el;
      const uint64_t f = tm.fpga_from_mission(m);
      const uint64_t back = tm.mission_from_fpga(f);
      EXPECT_LE(back > m ? back - m : m - back, 1u) << "drift=" << drift << " el=" << el;
    }
  }
  auto tm = model(1000, 0.0);
  EXPECT_EQ(tm.fpga_from_mission(kEpoch + 5000), 6000u);  // offset only
}

TEST(TimeModel, RateFromConsecutiveTimes) {
  oe::TimeModel tm;
  tm.epoch_ns = kEpoch;
  auto t = [&](uint64_t m, uint64_t mono) {
    tm.on_time({{"mission_time_ns", m}, {"time_base_version", 1}, {"fpga_offset_ns", 0},
                {"fpga_drift_ppm", 0.0}},
               mono);
  };
  t(kEpoch, 1'000'000'000ull);
  t(kEpoch + 20'000'000'000ull, 2'000'000'000ull);  // 20x
  EXPECT_NEAR(tm.rate, 20.0, 1e-9);
  EXPECT_EQ(tm.mission_now(2'500'000'000ull), kEpoch + 30'000'000'000ull);
  tm.on_acq_cmd();  // ICD: 1x from ACQ_CMD to the end of the window
  EXPECT_EQ(tm.mission_now(2'500'000'000ull), kEpoch + 20'500'000'000ull);
}

TEST(Classifier, CleanBlockIsTimedRoutedAndInAcquisition) {
  auto tm = model(-500, 12.5);
  oe::BlockClassifier c;
  c.sensor_stream_id = 1;
  c.line_ns = 800'000.0;  // 5000 Hz at rate_scale 0.25
  const uint64_t start = kEpoch + 2'000'000'000ull;
  std::vector<oe::AcqCmd> acqs{{77, "SAR", "x", start, start + 10'000'000'000ull}};
  auto b = sar_block(5, oe::OE_BK_SAR_ECHO, 4, tm.fpga_from_mission(start + 1000));
  auto r = c.classify(b.h, b.payload.data(), b.h.payload_len, tm, acqs);
  EXPECT_EQ(r.frame.quality_flags, 0u);
  EXPECT_EQ(r.frame.stream_id, 1u);
  EXPECT_EQ(r.frame.kind, oe::OE_FK_SAR_ECHO_BLOCK);
  EXPECT_EQ(r.frame.sample_fmt, oe::OE_SF_BAQ4);
  EXPECT_EQ(r.frame.acq_id, 77u);
  EXPECT_LE(r.frame.t_start_ns - (start + 1000), 1u);
  EXPECT_EQ(r.frame.t_end_ns - r.frame.t_start_ns, 3'200'000u);
  EXPECT_EQ(r.frame.dims[0], 256u);
  EXPECT_EQ(r.frame.dims[1], 4u);
  EXPECT_EQ(r.frame.dims[2], 1u);
  EXPECT_EQ(r.frame.time_base_version, 3u);
  EXPECT_EQ(r.frame.payload_bytes, b.h.payload_len);
}

TEST(Classifier, CalNoiseRoutedToOwnStreams) {
  auto tm = model(0, 0);
  oe::BlockClassifier c;
  c.sensor_stream_id = 1;
  c.line_ns = 1;
  auto cal = sar_block(0, oe::OE_BK_SAR_CAL, 1, 0);
  auto noise = sar_block(1, oe::OE_BK_SAR_NOISE, 1, 0);
  EXPECT_EQ(c.classify(cal.h, cal.payload.data(), cal.h.payload_len, tm, {}).frame.stream_id,
            uint32_t{oe::OE_STREAM_SAR0_CAL});
  EXPECT_EQ(c.classify(noise.h, noise.payload.data(), noise.h.payload_len, tm, {}).frame.stream_id,
            uint32_t{oe::OE_STREAM_SAR0_NOISE});
}

TEST(Classifier, SeqGapFlaggedAndCountsMissing) {
  auto tm = model(0, 0);
  oe::BlockClassifier c;
  c.sensor_stream_id = 1;
  c.line_ns = 1;
  auto a = sar_block(10, oe::OE_BK_SAR_ECHO, 2, 0);
  auto b = sar_block(14, oe::OE_BK_SAR_ECHO, 2, 0);
  b.h.drops_since_last = 3;
  EXPECT_FALSE(c.classify(a.h, a.payload.data(), a.h.payload_len, tm, {}).gap);
  auto r = c.classify(b.h, b.payload.data(), b.h.payload_len, tm, {});
  EXPECT_TRUE(r.gap);
  EXPECT_EQ(r.missing, 3u);
  EXPECT_TRUE(r.frame.quality_flags & oe::OE_QF_GAP_BEFORE);
}

TEST(Classifier, CrcErrorIsFlaggedNotDropped) {
  auto tm = model(0, 0);
  oe::BlockClassifier c;
  c.sensor_stream_id = 1;
  c.line_ns = 1;
  auto b = sar_block(0, oe::OE_BK_SAR_ECHO, 2, 0);
  b.payload[17] ^= 0x5A;
  auto r = c.classify(b.h, b.payload.data(), b.h.payload_len, tm, {});
  EXPECT_TRUE(r.crc_error);
  EXPECT_TRUE(r.frame.quality_flags & oe::OE_QF_CRC_ERROR);
  EXPECT_EQ(r.frame.payload_bytes, b.h.payload_len);  // still delivered in full
}

TEST(Classifier, OrphanAndTruncated) {
  auto tm = model(0, 0);
  oe::BlockClassifier c;
  c.sensor_stream_id = 1;
  c.line_ns = 1;
  auto b = sar_block(0, oe::OE_BK_SAR_ECHO, 2, 0);
  std::vector<oe::AcqCmd> acqs{{9, "SAR", "x", kEpoch + 100, kEpoch + 200}};
  auto r = c.classify(b.h, b.payload.data(), b.h.payload_len - 10, tm, acqs);  // short slot
  EXPECT_TRUE(r.orphan);
  EXPECT_EQ(r.frame.acq_id, 0u);
  EXPECT_TRUE(r.truncated);
  EXPECT_TRUE(r.crc_error);  // CRC over the bytes present cannot match
  EXPECT_EQ(r.frame.quality_flags,
            uint32_t{oe::OE_QF_ORPHAN | oe::OE_QF_TRUNCATED | oe::OE_QF_CRC_ERROR});
}
