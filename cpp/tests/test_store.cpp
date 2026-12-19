// oe-stored core: canonical CBOR (vs cbor2), journal replay/truncation, segment recovery,
// commit protocol and boot recovery (BRIEF §6.5–6.6, invariants I1–I5 in miniature).
#include <fcntl.h>
#include <unistd.h>

#include <filesystem>
#include <fstream>
#include <random>
#include <string>
#include <vector>

#include <gtest/gtest.h>

#include "fsutil.hpp"
#include "journal.hpp"
#include "oe/cbor_canon.hpp"
#include "oe/crypto.hpp"
#include "oe/ids.h"
#include "segment.hpp"
#include "store.hpp"

namespace fs = std::filesystem;
using nlohmann::json;
using namespace oe::store;

namespace {

std::string hex(const std::vector<uint8_t>& v) { return oe::to_hex(v.data(), v.size()); }

struct TmpDir {
  fs::path p;
  TmpDir() {
    static std::mt19937_64 rng(std::random_device{}());
    p = fs::temp_directory_path() / ("oe_store_test_" + std::to_string(rng()));
    fs::create_directories(p);
  }
  ~TmpDir() { fs::remove_all(p); }
  std::string s() const { return p.string(); }
};

StoreConfig test_config(const std::string& root) {
  StoreConfig c;
  c.root = root + "/store";
  c.signing_key = root + "/key";
  c.dev_keygen = true;
  c.sat_id = 1;
  c.segment_max_bytes = 64 * 1024;  // small: forces rolls in tests
  c.journal_max_bytes = 4096;       // small: forces rotation
  c.writeback_chunk_bytes = 0;
  c.o_direct = false;
  c.capacity_bytes = 1ull << 30;
  c.version = "test";
  c.image_hash = "test";
  c.default_priority = {{"R2", 10.0}, {"R3", 50.0}, {"R1", 100.0}};
  c.pressure_amber = 0.7;
  c.pressure_red = 0.85;
  c.pressure_black = 0.95;
  return c;
}

oe::oe_frame_hdr_t frame(uint32_t stream, uint64_t acq, uint64_t seq, uint32_t len) {
  oe::oe_frame_hdr_t h{};
  h.stream_id = stream;
  h.kind = 1;
  h.sample_fmt = 1;
  h.t_start_ns = 1000 + seq * 10;
  h.t_end_ns = h.t_start_ns + 9;
  h.seq_first = h.seq_last = seq;
  h.acq_id = acq;
  h.payload_bytes = len;
  h.time_base_version = 1;
  return h;
}

std::vector<uint8_t> payload(uint64_t seq, uint32_t len) {
  std::vector<uint8_t> p(len);
  for (uint32_t i = 0; i < len; ++i) p[i] = static_cast<uint8_t>(seq * 31 + i);
  return p;
}

bool manifest_verifies(const std::vector<uint8_t>& cbor, const std::string& pub_path) {
  json m = json::from_cbor(cbor);
  const auto sig = m.at("signature").get_binary();
  m.erase("signature");
  const auto pk = read_file(pub_path);
  return oe::ed25519_verify(pk.data(), oe::cbor_canonical(m), sig.data()) &&
         oe::cbor_canonical(json::from_cbor(cbor)) == cbor;  // stored bytes are canonical
}

}  // namespace

// ---------------------------------------------------------------- canonical CBOR

TEST(CborCanonical, MatchesCbor2Vectors) {
  // Expected bytes produced by cbor2.dumps(x, canonical=True) (Python, BRIEF §10.2).
  EXPECT_EQ(hex(oe::cbor_canonical(0.0)), "f90000");
  EXPECT_EQ(hex(oe::cbor_canonical(1.5)), "f93e00");
  EXPECT_EQ(hex(oe::cbor_canonical(0.1)), "fb3fb999999999999a");
  EXPECT_EQ(hex(oe::cbor_canonical(1e10)), "fa501502f9");
  EXPECT_EQ(hex(oe::cbor_canonical(std::numeric_limits<double>::infinity())), "f97c00");
  EXPECT_EQ(hex(oe::cbor_canonical(5.960464477539063e-08)), "f90001");
  EXPECT_EQ(hex(oe::cbor_canonical(10.0)), "f94900");
  EXPECT_EQ(hex(oe::cbor_canonical(65504.0)), "f97bff");
  EXPECT_EQ(hex(oe::cbor_canonical(65536.0)), "fa47800000");
  EXPECT_EQ(hex(oe::cbor_canonical(-1)), "20");
  EXPECT_EQ(hex(oe::cbor_canonical(-1000)), "3903e7");
  EXPECT_EQ(hex(oe::cbor_canonical(UINT64_MAX)), "1bffffffffffffffff");
  EXPECT_EQ(hex(oe::cbor_canonical(23)), "17");
  EXPECT_EQ(hex(oe::cbor_canonical(24)), "1818");
  EXPECT_EQ(hex(oe::cbor_canonical(255)), "18ff");
  EXPECT_EQ(hex(oe::cbor_canonical(256)), "190100");
  EXPECT_EQ(hex(oe::cbor_canonical(json{{"b", 1}, {"aa", 2}, {"a", 3}, {"c", {1, 2}}})),
            "a4616103616201616382010262616102");
  EXPECT_EQ(hex(oe::cbor_canonical(json{{"sha256", json::binary({0, 1, 2, 3})},
                                        {"x", {{"zz", true}, {"y", nullptr}}}})),
            "a26178a26179f6627a7af5667368613235364400010203");
  EXPECT_EQ(hex(oe::cbor_canonical("h\xc3\xa9llo")), "6668c3a96c6c6f");
  EXPECT_EQ(hex(oe::cbor_canonical(json::array())), "80");
}

// ---------------------------------------------------------------- journal

TEST(Journal, ReplayRotationAndTornTail) {
  TmpDir t;
  {
    Journal j(t.s() + "/j", 256);
    j.open_and_replay([](const json&) {});
    for (int i = 0; i < 40; ++i) j.append({{"r", "BOOT"}, {"boot_count", i}});
    EXPECT_GT(j.current_file_index(), 1);  // rotated
  }
  std::vector<int> seen;
  {
    Journal j(t.s() + "/j", 256);
    const auto st = j.open_and_replay([&](const json& r) { seen.push_back(r["boot_count"]); });
    EXPECT_EQ(st.records, 40u);
    EXPECT_FALSE(st.truncated_tail);
  }
  ASSERT_EQ(seen.size(), 40u);
  for (int i = 0; i < 40; ++i) EXPECT_EQ(seen[static_cast<size_t>(i)], i);

  // Tear the last record of the last file: replay stops there and cuts it.
  std::vector<fs::path> files;
  for (const auto& e : fs::directory_iterator(t.s() + "/j")) files.push_back(e.path());
  std::sort(files.begin(), files.end());
  const auto last = files.back();
  fs::resize_file(last, fs::file_size(last) - 3);
  seen.clear();
  {
    Journal j(t.s() + "/j", 256);
    const auto st = j.open_and_replay([&](const json& r) { seen.push_back(r["boot_count"]); });
    EXPECT_TRUE(st.truncated_tail);
    EXPECT_EQ(st.records, 39u);
    j.append({{"r", "BOOT"}, {"boot_count", 99}});  // appends after the cut, not after garbage
  }
  seen.clear();
  Journal j(t.s() + "/j", 256);
  const auto st = j.open_and_replay([&](const json& r) { seen.push_back(r["boot_count"]); });
  EXPECT_FALSE(st.truncated_tail);
  ASSERT_EQ(seen.size(), 40u);
  EXPECT_EQ(seen.back(), 99);
}

TEST(Journal, CorruptMiddleDropsEverythingAfter) {
  TmpDir t;
  {
    Journal j(t.s() + "/j", 1 << 20);
    j.open_and_replay([](const json&) {});
    for (int i = 0; i < 10; ++i) j.append({{"r", "BOOT"}, {"boot_count", i}});
  }
  const auto path = t.s() + "/j/wal-000001.log";
  auto data = read_file(path);
  data[data.size() / 2] ^= 0xFF;
  {
    std::ofstream f(path, std::ios::binary | std::ios::trunc);
    f.write(reinterpret_cast<const char*>(data.data()), static_cast<std::streamsize>(data.size()));
  }
  Journal j(t.s() + "/j", 1 << 20);
  uint64_t n = 0;
  const auto st = j.open_and_replay([&](const json&) { ++n; });
  EXPECT_TRUE(st.truncated_tail);
  EXPECT_LT(n, 10u);
  EXPECT_EQ(fs::file_size(path) < data.size(), true);
}

// ---------------------------------------------------------------- segments

TEST(Segment, AppendSealAndRecoverTornRecord) {
  TmpDir t;
  const auto bin = t.s() + "/seg-1.bin", idx = t.s() + "/seg-1.idx";
  oe::Sha256Digest full{};
  {
    SegmentWriter w(bin, idx, /*o_direct=*/true);  // falls back on tmpfs
    for (uint64_t s = 1; s <= 5; ++s) {
      const auto p = payload(s, 5000);
      ASSERT_TRUE(w.append(frame(1, 7, s, 5000), p.data(), 5000));
    }
    const auto p = payload(3, 5000);
    EXPECT_FALSE(w.append(frame(1, 7, 3, 5000), p.data(), 5000));  // duplicate
    EXPECT_EQ(w.duplicates(), 1u);
    full = w.seal();
    EXPECT_EQ(w.stats().frames, 5u);
    EXPECT_EQ(w.stats().bytes, 5 * record_size(5000));
  }
  EXPECT_EQ(fs::file_size(bin), 5 * record_size(5000));
  EXPECT_EQ(fs::file_size(idx), 5 * sizeof(IdxEntry));
  const auto all = read_file(bin);
  EXPECT_EQ(oe::sha256(all.data(), all.size()), full);

  // Clean recovery keeps everything and hashes identically.
  auto r = SegmentWriter::recover(bin, idx);
  EXPECT_EQ(r.kept, 5u);
  EXPECT_EQ(r.sha256, full);

  // Tear the last record (bin cut mid-record): recovery keeps 4, truncates both files.
  fs::resize_file(bin, 4 * record_size(5000) + 100);
  r = SegmentWriter::recover(bin, idx);
  EXPECT_EQ(r.kept, 4u);
  EXPECT_EQ(r.dropped_entries, 1u);
  EXPECT_EQ(fs::file_size(bin), 4 * record_size(5000));
  EXPECT_EQ(fs::file_size(idx), 4 * sizeof(IdxEntry));
  EXPECT_EQ(r.stats.seq_last, 4u);

  // Flip a payload byte of record 3: recovery keeps only the first 2.
  {
    const int fd = ::open(bin.c_str(), O_RDWR);
    uint8_t b = 0;
    const off_t off = static_cast<off_t>(2 * record_size(5000) + sizeof(oe::oe_frame_hdr_t) + 10);
    ASSERT_EQ(::pread(fd, &b, 1, off), 1);
    b ^= 0x55;
    ASSERT_EQ(::pwrite(fd, &b, 1, off), 1);
    ::close(fd);
  }
  r = SegmentWriter::recover(bin, idx);
  EXPECT_EQ(r.kept, 2u);
}

// ---------------------------------------------------------------- store

TEST(Store, L0CommitQueryOpenAndReboot) {
  TmpDir t;
  oe::Logger log("test");
  const auto cfg = test_config(t.s());
  uint64_t pid_seg = 0, pid_staged = 0;
  {
    Store s(cfg, log);
    const auto rep = s.boot();
    EXPECT_EQ(rep.boot_count, 1u);
    std::vector<json> events;
    s.on_event = [&](const json& e) { events.push_back(e); };

    const uint64_t sid = s.open_segment(oe::OE_STREAM_SAR0, 42);
    EXPECT_EQ(s.open_segment(oe::OE_STREAM_SAR0, 42), sid);  // idempotent
    for (uint64_t q = 1; q <= 10; ++q) {
      const auto p = payload(q, 3000);
      EXPECT_TRUE(s.append_frame(sid, frame(oe::OE_STREAM_SAR0, 42, q, 3000), p.data()));
    }
    const auto p = payload(4, 3000);
    EXPECT_FALSE(s.append_frame(sid, frame(oe::OE_STREAM_SAR0, 42, 4, 3000), p.data()));
    EXPECT_THROW(s.append_frame(sid, frame(oe::OE_STREAM_SAR0, 43, 11, 3000), p.data()), StoreError);
    const auto last = s.seal_segment(sid, "eoa");
    ASSERT_TRUE(last.has_value());
    pid_seg = *last;
    // 10 x 4 KiB records with a 64 KiB max: rolled into several L0 products, no frame lost.
    QueryFilter f;
    f.acq_id = 42;
    const auto rows = s.query(f);
    ASSERT_GE(rows.size(), 1u);
    uint64_t frames = 0;
    for (const auto& r : rows) {
      EXPECT_EQ(r.type, "sar.l0.echo");
      EXPECT_EQ(r.level, "L0");
      EXPECT_EQ(r.retention_class, "R2");
      const auto o = s.open(r.product_id);
      frames += o.manifest["extra"]["frames"].get<uint64_t>();
      EXPECT_TRUE(manifest_verifies(o.manifest_cbor, cfg.signing_key + ".pub"));
      const auto obj = read_file(o.object_path);
      EXPECT_EQ(oe::to_hex(oe::sha256(obj.data(), obj.size())), r.sha256_hex);
    }
    EXPECT_EQ(frames, 10u);
    EXPECT_EQ(events.size(), rows.size());

    // Staged product: wrong hash -> E_HASH and no residue; right hash -> committed.
    auto st = s.begin_product("det.ships", "DERIVED", 42, json{{"requires", {pid_seg}}}, "test");
    { std::ofstream(st.path, std::ios::binary) << "hello ships"; }
    try {
      s.commit(st.handle, std::vector<uint8_t>(32, 0), json::object());
      FAIL() << "expected E_HASH";
    } catch (const StoreError& e) {
      EXPECT_EQ(e.code, "E_HASH");
    }
    EXPECT_FALSE(fs::exists(st.path));
    st = s.begin_product("det.ships", "DERIVED", 42, json{{"requires", {pid_seg}}}, "test");
    { std::ofstream(st.path, std::ios::binary) << "hello ships"; }
    const std::string body = "hello ships";
    const auto sha = oe::sha256(body.data(), body.size());
    pid_staged = s.commit(st.handle, std::vector<uint8_t>(sha.begin(), sha.end()),
                          json{{"priority", 7}, {"extra", {{"n_detections", 3}}},
                               {"time", {{"start_ns", 5}, {"end_ns", 6}}}});
    const auto o = s.open(pid_staged);
    EXPECT_EQ(o.manifest["retention_class"], "R0");
    EXPECT_EQ(o.manifest["priority_initial"].get<double>(), 7.0);
    EXPECT_EQ(o.manifest["parents"]["requires"][0].get<uint64_t>(), pid_seg);
    EXPECT_TRUE(manifest_verifies(o.manifest_cbor, cfg.signing_key + ".pub"));
    // Missing required parent -> E_NOENT (I7).
    EXPECT_THROW(s.begin_product("x.y", "L1", 42, json{{"requires", {12345}}}, "t"), StoreError);
    // Ancillary.
    const auto anc = s.put_ancillary(42, "anc.orbit",
                                     json::array({{{"mission_time_ns", 10}}, {{"mission_time_ns", 20}}}), "t");
    EXPECT_EQ(s.open(anc).manifest["time"]["end_ns"].get<uint64_t>(), 20u);
    s.shutdown();
  }
  // Reboot: boot_count increases, ids carry the new boot, everything is still there.
  Store s(cfg, log);
  const auto rep = s.boot();
  EXPECT_EQ(rep.boot_count, 2u);
  EXPECT_EQ(rep.quarantined, 0u);
  EXPECT_EQ(rep.orphans_deleted, 0u);
  EXPECT_EQ(rep.index_rows_fixed, 0u);
  EXPECT_NO_THROW(s.open(pid_staged));
  EXPECT_NO_THROW(s.open(pid_seg));
  const uint64_t sid = s.open_segment(oe::OE_STREAM_MSI0, 43);
  EXPECT_EQ((sid >> 32) & 0xFFFF, 2u);
  EXPECT_EQ(sid >> 48, 1u);
}

TEST(Store, CrashRecoverySealsDedupesAndRepairs) {
  TmpDir t;
  oe::Logger log("test");
  auto cfg = test_config(t.s());
  cfg.segment_max_bytes = 1 << 30;
  {
    Store s(cfg, log);
    s.boot();
    const uint64_t sid = s.open_segment(oe::OE_STREAM_MSI0, 9);
    for (uint64_t q = 1; q <= 6; ++q) {
      const auto p = payload(q, 2000);
      s.append_frame(sid, frame(oe::OE_STREAM_MSI0, 9, q, 2000), p.data());
    }
    // No seal, no shutdown: the process "dies" here.
  }
  // Leftovers a crash can leave: an object without COMMIT, a staging file.
  fs::create_directories(t.s() + "/store/objects/L1/0000000000000009");
  { std::ofstream(t.s() + "/store/objects/L1/0000000000000009/dead.bin") << "x"; }
  { std::ofstream(t.s() + "/store/staging/junk.bin") << "x"; }
  // A torn last frame record.
  std::string bin;
  for (const auto& e : fs::recursive_directory_iterator(t.s() + "/store/segments")) {
    if (e.path().extension() == ".bin") bin = e.path().string();
  }
  ASSERT_FALSE(bin.empty());
  fs::resize_file(bin, fs::file_size(bin) - 1000);

  {
    Store s(cfg, log);
    const auto rep = s.boot();
    EXPECT_EQ(rep.segments_recovered, 1u);
    EXPECT_EQ(rep.frames_dropped, 1u);
    EXPECT_EQ(rep.orphans_deleted, 1u);
    EXPECT_FALSE(fs::exists(t.s() + "/store/staging/junk.bin"));
    QueryFilter f;
    f.acq_id = 9;
    const auto rows = s.query(f);
    ASSERT_EQ(rows.size(), 1u);
    const auto o = s.open(rows[0].product_id);
    EXPECT_EQ(o.manifest["extra"]["frames"], 5);
    EXPECT_EQ(o.manifest["extra"]["seal_reason"], "recovery");
    EXPECT_EQ(o.manifest["quality_flags"], json::array({"truncated"}));
    // The adapter re-sends after reconnecting: seq <= 5 is a duplicate, 6 is new.
    const uint64_t sid = s.open_segment(oe::OE_STREAM_MSI0, 9);
    for (uint64_t q = 1; q <= 7; ++q) {
      const auto p = payload(q, 2000);
      EXPECT_EQ(s.append_frame(sid, frame(oe::OE_STREAM_MSI0, 9, q, 2000), p.data()), q >= 6) << q;
    }
    s.seal_segment(sid, "eoa");
    EXPECT_EQ(s.query(f).size(), 2u);
    s.shutdown();
  }
  // Corrupt index.db: rebuilt from manifests + journal (I3).
  { std::ofstream(t.s() + "/store/index/index.db", std::ios::trunc) << "not a database at all"; }
  fs::remove(t.s() + "/store/index/index.db-wal");
  {
    Store s(cfg, log);
    const auto rep = s.boot();
    EXPECT_TRUE(rep.index_rebuilt);
    EXPECT_EQ(rep.index_rows_fixed, 2u);
    QueryFilter f;
    f.acq_id = 9;
    EXPECT_EQ(s.query(f).size(), 2u);
    s.shutdown();
  }
  // A committed object that lost bytes is quarantined at boot.
  {
    Store s(cfg, log);
    s.boot();
    QueryFilter f;
    f.acq_id = 9;
    const auto rows = s.query(f);
    const auto path = s.open(rows[0].product_id).object_path;
    s.shutdown();
    fs::resize_file(path, 4096);
  }
  Store s(cfg, log);
  const auto rep = s.boot();
  EXPECT_EQ(rep.quarantined, 1u);
  QueryFilter f;
  f.acq_id = 9;
  EXPECT_EQ(s.query(f).size(), 1u);
  EXPECT_EQ(rep.boot_count, 5u);
}
