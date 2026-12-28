// oe-stored core (BRIEF §6.4–6.6): the one writer of the store directory. No sockets here
// (see api.hpp); everything is driven by calls from the API loop on one thread.
//
//   journal/wal-<n>.log                     the truth about what is committed (journal.hpp)
//   index/index.db                          rebuildable cache (index_db.hpp)
//   segments/<acq>/<stream>/seg-<n>.bin+.idx L0 (segment.hpp)
//   objects/<level>/<acq>/<product>.bin     everything else
//   manifests/<acq>/<product>.cbor          signed manifests (§6.5)
//   staging/  quarantine/  state/boot_count
// acq and product ids appear in paths as 16 lowercase hex digits.
#pragma once
#include <cstdint>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "oe/crypto.hpp"
#include "oe/frame.h"
#include "oe/log.hpp"
#include "oe/stored/index_db.hpp"
#include "oe/stored/journal.hpp"
#include "oe/stored/policy.hpp"
#include "oe/stored/segment.hpp"

namespace oe::store {

// An API-level failure: `code` is one of the §6.4 error strings.
struct StoreError : std::runtime_error {
  std::string code;
  StoreError(std::string c, const std::string& what) : std::runtime_error(what), code(std::move(c)) {}
};

struct StoreConfig {
  std::string root;
  std::string signing_key;
  bool dev_keygen = false;
  uint16_t sat_id = 0;
  uint64_t segment_max_bytes = 0;
  uint64_t journal_max_bytes = 0;
  uint64_t writeback_chunk_bytes = 0;  // start async writeback every N bytes (0 = off)
  bool o_direct = false;
  std::string version, image_hash;
  std::string policy_pubkey;   // Ed25519 public key that signs mission policies (§6.8)
  std::string initial_policy;  // signed bundle applied at first boot (state/policy.cbor after)
  uint64_t gc_batch = 0;       // most deletions per evaluate() pass
  static StoreConfig from_json(const nlohmann::json& cfg);
};

struct RecoveryReport {
  uint64_t journal_records = 0;
  bool journal_truncated = false;
  uint64_t journal_dropped_bytes = 0;
  uint64_t committed = 0;
  uint64_t quarantined = 0;
  uint64_t orphans_deleted = 0;
  uint64_t segments_recovered = 0;
  uint64_t segments_dropped = 0;
  uint64_t frames_dropped = 0;
  uint64_t index_rows_fixed = 0;
  bool index_rebuilt = false;
  uint64_t boot_count = 0;
  double duration_ms = 0;
  nlohmann::json to_json() const;
};

// Level -> retention class (BRIEF §6.7 table).
std::string retention_class_for(const std::string& level);
// L0 product type of a stream id (sar.l0.echo / .cal / .noise, msi.l0.lines).
std::string l0_type_for(uint32_t stream_id);
std::string hex16(uint64_t v);

class Store {
 public:
  Store(StoreConfig cfg, Logger& log);
  ~Store();

  // Boot recovery in the exact §6.6 order; afterwards the store accepts calls.
  RecoveryReport boot();
  // Clean stop: seal every open segment (reason "shutdown"), abort staging.
  void shutdown();

  // Mission time for manifests (from the FC time service; 0 until heard).
  void set_mission_time(uint64_t ns) { mission_ns_ = ns; }
  // Event sink: {"topic": "committed", "product": summary, ...}
  std::function<void(const nlohmann::json&)> on_event;

  // --- L0 (adapter role) ---
  uint64_t open_segment(uint32_t stream_id, uint64_t acq_id);
  // false: a duplicate (seq already stored), acknowledged without writing.
  bool append_frame(uint64_t segment_id, const oe_frame_hdr_t& hdr, const uint8_t* payload);
  // Returns the last product committed for this segment, if any.
  std::optional<uint64_t> seal_segment(uint64_t segment_id, const std::string& reason);

  // --- staged products (plugin, pipeline) ---
  struct Staged {
    uint64_t handle;
    std::string path;  // absolute staging path for the producer's data
  };
  Staged begin_product(const std::string& type, const std::string& level, uint64_t acq_id,
                       const nlohmann::json& parents, const std::string& component);
  uint64_t commit(uint64_t handle, const std::vector<uint8_t>& sha256_claim,
                  const nlohmann::json& fields);
  void abort(uint64_t handle);
  uint64_t put_ancillary(uint64_t acq_id, const std::string& type, const nlohmann::json& records,
                         const std::string& component);

  // --- lifecycle (M4, BRIEF §6.7) ---
  // State transition requested by a role (downlink, ground_cmd); validated against §6.7.
  void set_state(uint64_t pid, const std::string& to, const std::string& reason,
                 const std::string& role, const std::vector<uint8_t>& sha256);
  void set_priority(uint64_t pid, double priority, const std::string& reason);
  void tag_acquisition(uint64_t acq_id, const std::vector<std::string>& tags);
  // product_id or acq_id (exactly one non-zero). Returns the products affected.
  std::vector<uint64_t> pin(uint64_t pid, uint64_t acq_id, bool pinned, const std::string& reason);
  std::vector<uint64_t> ground_delete(uint64_t pid, uint64_t acq_id, const std::string& reason);
  uint64_t apply_policy(const std::vector<uint8_t>& policy_cbor, const std::vector<uint8_t>& sig,
                        const std::string& by);
  // Policy engine pass: pressure level, §6.7 actions, GC. Cheap when nothing is due.
  void evaluate();
  const std::string& pressure() const { return pressure_; }
  bool req_no_l0_acq() const { return pressure_ == "red" || pressure_ == "black"; }
  bool refuse_acq() const { return pressure_ == "black"; }

  // --- read side ---
  std::vector<ProductRow> query(const QueryFilter& f) { return index_.query(f); }
  struct Opened {
    nlohmann::json manifest;       // decoded (signature included)
    std::vector<uint8_t> manifest_cbor;
    std::string object_path;       // absolute
  };
  Opened open(uint64_t product_id);
  nlohmann::json usage();
  nlohmann::json hk();

  const std::string& root() const { return cfg_.root; }
  uint64_t boot_count() const { return boot_count_; }

 private:
  struct LiveSeg {  // a logical (stream, acq) segment; physical files roll underneath
    uint64_t segment_id = 0;
    uint32_t stream_id = 0;
    uint64_t acq_id = 0;
    uint64_t product_id = 0;  // current physical segment (0 = none yet)
    std::unique_ptr<SegmentWriter> writer;
    std::string bin_rel;
    uint64_t unsynced = 0;
    std::optional<uint64_t> last_product;
  };
  struct PState {  // journal-derived lifecycle of one committed product
    std::string state = "STORED", rc, level, type, drop_reason;
    bool pinned = false;
    bool acked = false;  // reached ACKED at some point (raw_optional rule)
    double priority = 0;
    uint64_t size = 0, acq_id = 0, state_mt = 0, created_mt = 0;
    std::vector<uint64_t> parents;   // requires + derived_from
    std::vector<uint64_t> requires_;
  };
  struct StagedProduct {
    uint64_t handle;
    std::string type, level, component;
    uint64_t acq_id;
    nlohmann::json parents;
  };

  // journal-derived state
  void apply_record(const nlohmann::json& rec);
  uint64_t next_product_id();
  std::string abs(const std::string& rel) const { return cfg_.root + "/" + rel; }
  void mkdirs_durable(const std::string& rel_dir);

  // commit helpers
  nlohmann::json base_manifest(uint64_t pid, uint64_t acq, const std::string& type,
                               const std::string& level, const std::string& component) const;
  std::vector<uint8_t> sign_manifest(nlohmann::json& m) const;
  uint64_t commit_object(uint64_t pid, nlohmann::json manifest, const std::string& staged_obj_rel,
                         const std::string& level);
  void commit_record(const nlohmann::json& manifest, const std::string& object_rel,
                     const std::string& manifest_rel, uint64_t manifest_size,
                     const nlohmann::json& l0);
  uint64_t seal_physical(LiveSeg& s, const std::string& reason);
  void start_physical(LiveSeg& s);
  uint64_t commit_segment(uint64_t pid, uint32_t stream_id, uint64_t acq_id,
                          const std::string& bin_rel, const SegmentStats& st,
                          const Sha256Digest& sha, const std::string& reason,
                          const nlohmann::json& extra_flags, uint64_t created_boot);
  void drop_segment(uint64_t pid, const std::string& bin_rel, const std::string& reason);
  void emit_committed(uint64_t pid);

  // recovery steps
  void recover_check_commits(RecoveryReport& r);
  void recover_delete_orphans(RecoveryReport& r);
  void recover_segments(RecoveryReport& r);
  void recover_index(RecoveryReport& r);
  void quarantine(uint64_t pid, const std::string& reason);
  ProductRow row_for(uint64_t pid);

  // lifecycle internals (lifecycle.cpp)
  void load_policy_at_boot();
  void install_policy(Policy p);
  void transition(uint64_t pid, const std::string& to, const std::string& reason,
                  const std::string& by);
  void index_update(uint64_t pid);
  bool has_live_children(uint64_t pid) const;
  bool evictable(uint64_t pid, bool unacked_only) const;
  void evict(uint64_t pid, const std::string& rule);  // EVICTABLE (policy:<rule>) then DELETED
  void unlink_object(uint64_t pid);
  void admit(const std::string& rc, uint64_t bytes);  // throws E_NOSPACE
  uint64_t usable_bytes() const;
  uint64_t used_bytes() const;
  double fill() const;
  bool reserve_touched() const;
  std::string level_now() const;
  void set_pressure(const std::string& level);
  void reserve_ensure();
  void reserve_release();
  void maybe_evictable_after_ack(uint64_t pid);

  StoreConfig cfg_;
  Logger& log_;
  SigningKey key_;
  Journal journal_;
  IndexDb index_;
  uint64_t boot_count_ = 0;
  uint64_t counter_ = 0;
  uint64_t mission_ns_ = 0;
  bool recovering_ = false;  // during boot(): no index writes or events per commit

  // From the journal.
  std::map<uint64_t, nlohmann::json> committed_;   // pid -> COMMIT record
  std::map<uint64_t, nlohmann::json> seg_open_;    // pid -> SEG_OPEN (no COMMIT/SEG_DROP yet)
  std::set<uint64_t> quarantined_;
  std::map<std::pair<uint32_t, uint64_t>, uint64_t> l0_max_seq_;  // (stream, acq) -> seq_last
  std::map<std::pair<uint64_t, uint32_t>, uint64_t> seg_n_;       // (acq, stream) -> last n
  uint64_t last_boot_in_journal_ = 0;
  uint64_t max_pid_seen_ = 0;

  std::map<uint64_t, LiveSeg> live_;                            // segment_id -> segment
  std::map<std::pair<uint32_t, uint64_t>, uint64_t> live_key_;  // (stream, acq) -> segment_id
  std::map<uint64_t, PState> ps_;                      // committed, not quarantined
  std::map<uint64_t, std::set<uint64_t>> children_;    // requires-parent -> children
  std::map<uint64_t, std::map<std::string, uint64_t>> acq_tags_;  // acq -> tag -> mission time
  std::map<std::string, uint64_t> class_used_;          // live bytes per retention class
  Policy policy_;
  bool have_policy_ = false;
  std::vector<uint8_t> policy_pub_;
  std::string pressure_ = "green";
  uint64_t journal_policy_version_ = 0;
  bool reserve_released_ = false;
  std::map<std::string, uint64_t> evictions_by_reason_;
  std::map<uint64_t, StagedProduct> staged_;
  uint64_t next_handle_ = 1;

  // Counters (HK).
  uint64_t frames_ = 0, dups_ = 0, bytes_l0_ = 0, products_committed_ = 0, hash_mismatch_ = 0,
           aborts_ = 0;
  double recovery_ms_ = 0;
};

}  // namespace oe::store
