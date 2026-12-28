// oe-stored: L0 segments (BRIEF §6.6).
//
// seg-<n>.bin  append-only records, each 4 KiB aligned:
//                [C2 frame header (88 B)][payload][zero padding to a 4096 multiple]
//              written with O_DIRECT when the filesystem supports it (bounce-buffered,
//              since ring payloads are not page aligned), else buffered.
// seg-<n>.idx  one 56-byte entry per frame: {offset, seq_first, seq_last, t_start, t_end,
//              len, flags, crc32c(payload), entry_crc}; entry_crc = CRC32C of the first 52 B.
// The product's SHA-256 covers the .bin bytes exactly as stored.
// Recovery keeps records up to the last one whose idx entry and payload CRC both verify.
#pragma once
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "oe/crypto.hpp"
#include "oe/frame.h"

namespace oe::store {

struct IdxEntry {
  uint64_t offset;
  uint64_t seq_first;
  uint64_t seq_last;
  uint64_t t_start;
  uint64_t t_end;
  uint32_t len;
  uint32_t flags;
  uint32_t crc32c;
  uint32_t entry_crc;
};
static_assert(sizeof(IdxEntry) == 56, "IdxEntry must be 56 bytes");

inline constexpr uint64_t kRecordAlign = 4096;
inline uint64_t record_size(uint32_t payload_len) {
  return (sizeof(oe_frame_hdr_t) + payload_len + kRecordAlign - 1) / kRecordAlign * kRecordAlign;
}

struct SegmentStats {
  uint64_t frames = 0;
  uint64_t bytes = 0;  // .bin size
  uint64_t seq_first = 0, seq_last = 0;
  uint64_t t_start = 0, t_end = 0;
  uint32_t flags = 0;  // union of frame quality flags
  uint64_t gaps = 0, crc_errors = 0;
  uint64_t time_base_version = 0;
  void add(const IdxEntry& e, uint64_t tbv);
};

class SegmentWriter {
 public:
  // Create new, empty files (absolute paths). o_direct is attempted, then dropped if the
  // filesystem refuses it.
  SegmentWriter(std::string bin_path, std::string idx_path, bool o_direct);
  ~SegmentWriter();

  // Append one frame; returns false if seq_first is not past the last one (a re-sent
  // duplicate after an adapter reconnect: acknowledged, not written).
  bool append(const oe_frame_hdr_t& f, const uint8_t* payload, uint32_t len);
  // fsync both files; returns the SHA-256 of the .bin.
  Sha256Digest seal();
  // Start writeback of dirty pages (sync_file_range WRITE); does not wait.
  void start_writeback();
  const SegmentStats& stats() const { return stats_; }
  bool o_direct() const { return o_direct_; }
  uint64_t duplicates() const { return dups_; }

  struct Recovered {
    SegmentStats stats;
    Sha256Digest sha256{};
    uint64_t kept = 0, dropped_entries = 0, dropped_bytes = 0;
  };
  // Rescan an unsealed segment after a crash: keep the valid prefix, truncate the rest,
  // fsync, and hash what remains.
  static Recovered recover(const std::string& bin_path, const std::string& idx_path);
  // Read and validate every entry of a sealed segment (fsck-like); empty on failure.
  static std::vector<IdxEntry> read_index(const std::string& idx_path);

 private:
  void write_all(const uint8_t* p, size_t n, uint64_t off);
  void reopen_buffered();

  std::string bin_path_, idx_path_;
  int bin_fd_ = -1, idx_fd_ = -1;
  bool o_direct_ = false;
  uint8_t* bounce_ = nullptr;
  size_t bounce_cap_ = 0;
  uint64_t off_ = 0;
  bool have_seq_ = false;
  uint64_t dups_ = 0;
  SegmentStats stats_;
  Sha256 sha_;
};

uint32_t idx_entry_crc(const IdxEntry& e);

}  // namespace oe::store
