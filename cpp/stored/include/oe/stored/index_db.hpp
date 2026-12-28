// oe-stored: index.db (BRIEF §6.6) — SQLite, WAL mode, synchronous=FULL. A cache:
// every row is derivable from manifests/ plus the journal (I3), and is rebuilt from them
// when PRAGMA integrity_check fails or rows are missing after a crash.
#pragma once
#include <cstdint>
#include <optional>
#include <set>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

struct sqlite3;

namespace oe::store {

struct ProductRow {
  uint64_t product_id = 0;
  uint64_t acq_id = 0;
  std::string type, level, state = "STORED", retention_class;
  double priority_initial = 0, priority_current = 0;
  uint64_t size = 0;
  std::string sha256_hex;
  uint64_t start_ns = 0, end_ns = 0, time_base_version = 0, created_mt = 0;
  uint64_t boot_count = 0;
  std::string object, manifest;   // paths relative to the store root
  std::string quality_flags_json = "[]", parents_json = "{}";
  // Lifecycle (M4): mutable state, journaled; overlaid on the immutable manifest fields.
  bool pinned = false;
  std::string drop_reason;  // set when evicted before ACK (DROPPED)
  uint64_t state_mt = 0;    // mission time of the last state change

  // Row from a verified manifest (JSON form) and its COMMIT record.
  static ProductRow from_manifest(const nlohmann::json& m, const nlohmann::json& commit);
  nlohmann::json summary() const;
};

struct QueryFilter {
  std::optional<uint64_t> acq_id;
  std::optional<std::string> type, level, state;
  std::optional<uint64_t> t_from, t_to;
  uint64_t limit = 1000;
};

class IndexDb {
 public:
  explicit IndexDb(std::string path);
  ~IndexDb();
  IndexDb(const IndexDb&) = delete;
  IndexDb& operator=(const IndexDb&) = delete;

  static constexpr int kSchemaVersion = 2;
  void open();
  int schema_version();
  bool integrity_ok();
  void recreate();  // delete the file(s) and start empty (rebuild path)

  void begin();
  void commit_txn();
  void rollback();
  void upsert(const ProductRow& r);
  void remove(uint64_t product_id);
  std::set<uint64_t> all_ids();
  std::vector<ProductRow> query(const QueryFilter& f);
  std::optional<ProductRow> get(uint64_t product_id);
  // (class -> bytes) over non-deleted products.
  std::vector<std::pair<std::string, uint64_t>> bytes_by_class();

 private:
  void exec(const char* sql);
  std::string path_;
  sqlite3* db_ = nullptr;
};

}  // namespace oe::store
