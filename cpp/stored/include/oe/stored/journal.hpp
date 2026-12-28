// oe-stored: the journal (BRIEF §6.6) — append-only wal-<n>.log files of records
// [len u32 LE][crc32c u32 LE of the CBOR][CBOR map]. A record is durable once append()
// returns with sync=true; the COMMIT record is the commit point.
//
// Record maps carry "r": BOOT, SEG_OPEN, COMMIT, SEG_DROP, QUARANTINE (M4 adds STATE,
// DELETE, POLICY, ...). Paths inside records are relative to the store root.
#pragma once
#include <cstdint>
#include <functional>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace oe::store {

class Journal {
 public:
  Journal(std::string dir, uint64_t max_file_bytes);
  ~Journal();

  struct ReplayStats {
    uint64_t records = 0;
    uint64_t files = 0;
    bool truncated_tail = false;  // stopped at a bad CRC / partial record
    uint64_t dropped_bytes = 0;
  };
  // Replay every record in order, stopping at the first bad CRC (the tail after it is
  // cut off so new records never follow garbage). Then open for appending.
  ReplayStats open_and_replay(const std::function<void(const nlohmann::json&)>& fn);

  // Append one record; with sync, fsync before returning (the durable point).
  void append(const nlohmann::json& rec, bool sync = true);
  uint64_t records_written() const { return written_; }
  int current_file_index() const { return index_; }

  // Encoding helpers shared with tests.
  static std::vector<uint8_t> frame(const nlohmann::json& rec);

 private:
  void open_file(int index);
  std::string path_for(int index) const;

  std::string dir_;
  uint64_t max_bytes_;
  int fd_ = -1;
  int index_ = 0;
  uint64_t size_ = 0;
  uint64_t written_ = 0;
};

}  // namespace oe::store
