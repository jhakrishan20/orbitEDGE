#include "oe/stored/store.hpp"

#include <fcntl.h>
#include <sys/statvfs.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <filesystem>

#include "oe/cbor_canon.hpp"
#include "oe/config.hpp"
#include "oe/ids.h"
#include "oe/stored/fsutil.hpp"
#include "oe/time.hpp"

#ifndef OE_VERSION
#define OE_VERSION "dev"
#endif

namespace fs = std::filesystem;
using nlohmann::json;

namespace oe::store {

namespace {
const std::set<std::string> kLevels = {"L0",  "ANC",     "CAL", "L1",
                                       "FUSED", "DERIVED", "LOG", "SCRATCH"};

json bin(const uint8_t* p, size_t n) { return json::binary(std::vector<uint8_t>(p, p + n)); }

std::string idx_for(const std::string& bin_rel) {
  return bin_rel.substr(0, bin_rel.size() - 4) + ".idx";
}

Sha256Digest hash_file(const std::string& path, uint64_t* size) {
  const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) throw StoreError("E_NOENT", "open " + path + ": " + std::strerror(errno));
  Sha256 h;
  std::vector<uint8_t> buf(1 << 20);
  uint64_t total = 0;
  for (;;) {
    const ssize_t n = ::read(fd, buf.data(), buf.size());
    if (n < 0) {
      ::close(fd);
      throw StoreError("E_INTERNAL", "read " + path);
    }
    if (n == 0) break;
    h.update(buf.data(), static_cast<size_t>(n));
    total += static_cast<uint64_t>(n);
  }
  ::close(fd);
  if (size) *size = total;
  return h.final();
}

void write_synced(const std::string& path, const std::vector<uint8_t>& data) {
  const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
  if (fd < 0) throw std::runtime_error("open " + path + ": " + std::strerror(errno));
  size_t off = 0;
  while (off < data.size()) {
    const ssize_t n = ::write(fd, data.data() + off, data.size() - off);
    if (n < 0) {
      ::close(fd);
      throw std::runtime_error("write " + path + ": " + std::strerror(errno));
    }
    off += static_cast<size_t>(n);
  }
  fsync_fd(fd, path);
  ::close(fd);
}

json quality_names(uint32_t flags) {
  json out = json::array();
  if (flags & OE_QF_GAP_BEFORE) out.push_back("gap_before");
  if (flags & OE_QF_CRC_ERROR) out.push_back("crc_error");
  if (flags & OE_QF_ORPHAN) out.push_back("orphan");
  if (flags & OE_QF_TRUNCATED) out.push_back("truncated_block");
  return out;
}

uint16_t boot_of(uint64_t pid) { return static_cast<uint16_t>((pid >> 32) & 0xFFFF); }
}  // namespace

std::string hex16(uint64_t v) {
  char b[17];
  std::snprintf(b, sizeof(b), "%016llx", static_cast<unsigned long long>(v));
  return b;
}

std::string retention_class_for(const std::string& level) {
  if (level == "SCRATCH") return "R4";
  if (level == "L0") return "R2";
  if (level == "L1" || level == "FUSED") return "R1";
  if (level == "ANC" || level == "CAL") return "R3";
  return "R0";  // DERIVED, LOG
}

std::string l0_type_for(uint32_t stream_id) {
  switch (stream_id) {
    case OE_STREAM_SAR0: return "sar.l0.echo";
    case OE_STREAM_SAR0_CAL: return "sar.l0.cal";
    case OE_STREAM_SAR0_NOISE: return "sar.l0.noise";
    case OE_STREAM_MSI0: return "msi.l0.lines";
    default: throw StoreError("E_NOENT", "unknown stream_id " + std::to_string(stream_id));
  }
}

static std::string l0_level_for(uint32_t stream_id) {
  return (stream_id == OE_STREAM_SAR0_CAL || stream_id == OE_STREAM_SAR0_NOISE) ? "CAL" : "L0";
}

StoreConfig StoreConfig::from_json(const json& cfg) {
  StoreConfig c;
  c.root = cfg_req<std::string>(cfg, "/store/root");
  c.signing_key = cfg_req<std::string>(cfg, "/store/signing_key");
  c.dev_keygen = cfg_req<bool>(cfg, "/store/dev_keygen");
  c.sat_id = cfg_req<uint16_t>(cfg, "/sat_id");
  c.segment_max_bytes = cfg_req<uint64_t>(cfg, "/store/segment_max_bytes");
  c.journal_max_bytes = cfg_req<uint64_t>(cfg, "/store/journal_max_bytes");
  c.writeback_chunk_bytes = cfg_req<uint64_t>(cfg, "/store/writeback_chunk_bytes");
  c.o_direct = cfg_req<bool>(cfg, "/store/o_direct");
  c.image_hash = cfg_req<std::string>(cfg, "/store/image_hash");
  c.version = OE_VERSION;
  c.policy_pubkey = cfg_req<std::string>(cfg, "/store/policy_pubkey");
  c.initial_policy = cfg_req<std::string>(cfg, "/store/initial_policy");
  c.gc_batch = cfg_req<uint64_t>(cfg, "/store/gc_batch");
  return c;
}

json RecoveryReport::to_json() const {
  return {{"journal_records", journal_records}, {"journal_truncated", journal_truncated},
          {"journal_dropped_bytes", journal_dropped_bytes}, {"committed", committed},
          {"quarantined", quarantined}, {"orphans_deleted", orphans_deleted},
          {"segments_recovered", segments_recovered}, {"segments_dropped", segments_dropped},
          {"frames_dropped", frames_dropped}, {"index_rows_fixed", index_rows_fixed},
          {"index_rebuilt", index_rebuilt}, {"boot_count", boot_count},
          {"duration_ms", duration_ms}};
}

Store::Store(StoreConfig cfg, Logger& log)
    : cfg_(std::move(cfg)),
      log_(log),
      journal_(cfg_.root + "/journal", cfg_.journal_max_bytes),
      index_(cfg_.root + "/index/index.db") {
  crypto_init();
  bool created = false;
  key_ = SigningKey::load(cfg_.signing_key, cfg_.dev_keygen, &created);
  if (created) {
    log_.warn("signing_key_created", {{"code", "OE-STORE-KEYGEN"}, {"path", cfg_.signing_key}});
  }
}

Store::~Store() = default;

// ---------------------------------------------------------------- journal state

void Store::apply_record(const json& rec) {
  const std::string r = rec.at("r").get<std::string>();
  if (r == "TAG") {
    for (const auto& t : rec.at("tags")) {
      acq_tags_[rec.at("acq_id").get<uint64_t>()].emplace(t.get<std::string>(), rec.value("mt", uint64_t{0}));
    }
    return;
  }
  if (r == "POLICY") {  // the policy bytes live in state/policy.cbor; the journal keeps evidence
    journal_policy_version_ = std::max(journal_policy_version_, rec.at("policy_version").get<uint64_t>());
    return;
  }
  if (r == "PRESSURE") return;
  if (r == "BOOT") {
    last_boot_in_journal_ = std::max(last_boot_in_journal_, rec.at("boot_count").get<uint64_t>());
    return;
  }
  const uint64_t pid = rec.at("product_id").get<uint64_t>();
  max_pid_seen_ = std::max(max_pid_seen_, pid);
  if (r == "SEG_OPEN") {
    seg_open_[pid] = rec;
    auto& n = seg_n_[{rec.at("acq_id").get<uint64_t>(), rec.at("stream_id").get<uint32_t>()}];
    n = std::max(n, rec.at("n").get<uint64_t>());
  } else if (r == "COMMIT") {
    committed_[pid] = rec;
    seg_open_.erase(pid);
    PState p;
    p.size = rec.at("size").get<uint64_t>();
    p.acq_id = rec.at("acq_id").get<uint64_t>();
    p.level = rec.at("level").get<std::string>();
    p.type = rec.at("type").get<std::string>();
    p.rc = rec.value("rc", retention_class_for(p.level));
    p.priority = rec.value("priority", 0.0);
    p.created_mt = rec.value("created_mt", uint64_t{0});
    p.state_mt = p.created_mt;
    for (const auto& v : rec.value("requires", json::array())) p.requires_.push_back(v.get<uint64_t>());
    p.parents = p.requires_;
    for (const auto& v : rec.value("derived_from", json::array())) p.parents.push_back(v.get<uint64_t>());
    for (const uint64_t par : p.requires_) children_[par].insert(pid);
    class_used_[p.rc] += p.size;
    ps_[pid] = std::move(p);
    if (rec.contains("l0")) {
      const auto& l0 = rec.at("l0");
      auto& m = l0_max_seq_[{l0.at("stream_id").get<uint32_t>(), rec.at("acq_id").get<uint64_t>()}];
      m = std::max(m, l0.at("seq_last").get<uint64_t>());
    }
  } else if (r == "SEG_DROP") {
    seg_open_.erase(pid);
  } else if (r == "QUARANTINE") {
    quarantined_.insert(pid);
    if (auto it = ps_.find(pid); it != ps_.end()) {
      if (it->second.state != "DELETED") class_used_[it->second.rc] -= it->second.size;
      ps_.erase(it);
    }
  } else if (r == "STATE") {
    auto it = ps_.find(pid);
    if (it == ps_.end()) return;
    PState& p = it->second;
    const std::string to = rec.at("to").get<std::string>();
    if (to == "DELETED" && p.state != "DELETED") class_used_[p.rc] -= p.size;
    p.state = to;
    if (to == "ACKED") p.acked = true;
    p.state_mt = rec.value("mt", uint64_t{0});
    if (to == "EVICTABLE" || to == "DELETED") {
      const std::string why = rec.value("reason", "");
      if (why.rfind("policy:", 0) == 0) p.drop_reason = why.substr(7);
    }
  } else if (r == "PIN") {
    if (auto it = ps_.find(pid); it != ps_.end()) it->second.pinned = rec.at("pinned").get<bool>();
  } else if (r == "PRIORITY") {
    if (auto it = ps_.find(pid); it != ps_.end()) it->second.priority = rec.at("priority").get<double>();
  }
}

uint64_t Store::next_product_id() {
  ++counter_;
  if (counter_ > 0xFFFFFFFFull) throw StoreError("E_INTERNAL", "product counter exhausted");
  return (static_cast<uint64_t>(cfg_.sat_id) << 48) |
         (static_cast<uint64_t>(boot_count_ & 0xFFFF) << 32) | counter_;
}

void Store::mkdirs_durable(const std::string& rel_dir) {
  fs::path cur(cfg_.root);
  for (const auto& part : fs::path(rel_dir)) {
    const fs::path next = cur / part;
    if (!fs::exists(next)) {
      fs::create_directory(next);
      fsync_path(cur.string());
    }
    cur = next;
  }
}

// ---------------------------------------------------------------- boot recovery

RecoveryReport Store::boot() {
  const uint64_t t0 = mono_ns();
  RecoveryReport r;
  recovering_ = true;
  mkdirs(cfg_.root);
  for (const char* d : {"journal", "index", "segments", "objects", "manifests", "staging",
                        "quarantine", "state"}) {
    mkdirs_durable(d);
  }

  // 1. Wipe staging/.
  for (const auto& e : fs::directory_iterator(abs("staging"))) fs::remove_all(e.path());
  fsync_path(abs("staging"));

  // 2. Replay the journal, stopping at the first bad CRC.
  const auto js = journal_.open_and_replay([this](const json& rec) { apply_record(rec); });
  r.journal_records = js.records;
  r.journal_truncated = js.truncated_tail;
  r.journal_dropped_bytes = js.dropped_bytes;
  if (js.truncated_tail) {
    log_.warn("journal_truncated", {{"code", "OE-STORE-JTRUNC"}, {"dropped_bytes", js.dropped_bytes},
                                    {"records_kept", js.records}});
  }

  // Policy (§6.8): needed before recovery commits (priorities); not a recovery step itself.
  load_policy_at_boot();

  // 3. Every COMMIT: object and manifest exist with the recorded sizes, else quarantine.
  recover_check_commits(r);
  // 4. Objects or manifests without a COMMIT are deleted.
  recover_delete_orphans(r);
  // 5. Unsealed segments: keep the valid prefix, seal as truncated.
  recover_segments(r);
  // 6. Index: integrity_check, rebuild on failure, reconcile with the journal.
  recover_index(r);

  // 7. boot_count strictly increases (I5): the larger of state/ and the journal, plus one.
  uint64_t prev = 0;
  try {
    const auto raw = read_file(abs("state/boot_count"));
    prev = std::stoull(std::string(raw.begin(), raw.end()));
  } catch (const std::exception&) {
    prev = 0;
  }
  boot_count_ = std::max(prev, last_boot_in_journal_) + 1;
  const std::string bc = std::to_string(boot_count_) + "\n";
  atomic_write(abs("state/boot_count"), std::vector<uint8_t>(bc.begin(), bc.end()));
  fault_point("boot.after_count");
  journal_.append({{"r", "BOOT"}, {"boot_count", boot_count_}});
  last_boot_in_journal_ = boot_count_;

  // Product counter: continue after anything already issued under this boot prefix.
  const uint64_t prefix = (static_cast<uint64_t>(cfg_.sat_id) << 48) |
                          (static_cast<uint64_t>(boot_count_ & 0xFFFF) << 32);
  counter_ = ((max_pid_seen_ & ~0xFFFFFFFFull) == prefix) ? (max_pid_seen_ & 0xFFFFFFFFull) : 0;

  recovering_ = false;
  reserve_ensure();  // pre-allocated space, released only at Black (§6.6, §6.7)
  r.committed = committed_.size() - quarantined_.size();
  r.boot_count = boot_count_;
  r.duration_ms = static_cast<double>(mono_ns() - t0) / 1e6;
  recovery_ms_ = r.duration_ms;
  return r;
}

void Store::recover_check_commits(RecoveryReport& r) {
  for (const auto& [pid, rec] : committed_) {
    if (quarantined_.count(pid)) continue;
    const std::string obj = abs(rec.at("object").get<std::string>());
    const std::string man = abs(rec.at("manifest").get<std::string>());
    const bool deleted = ps_.count(pid) && ps_.at(pid).state == "DELETED";
    std::string why;
    if (deleted) {
      if (exists(obj)) unlink_object(pid);  // crash between the DELETE record and the unlink
      if (!exists(man)) why = "manifest_missing";
    } else if (!exists(obj)) {
      why = "object_missing";
    } else if (file_size(obj) != rec.at("size").get<uint64_t>()) {
      why = "object_size";
    } else if (!exists(man)) {
      why = "manifest_missing";
    } else if (file_size(man) != rec.at("manifest_size").get<uint64_t>()) {
      why = "manifest_size";
    }
    if (!why.empty()) {
      quarantine(pid, why);
      ++r.quarantined;
    }
  }
}

void Store::quarantine(uint64_t pid, const std::string& reason) {
  const json rec = committed_.at(pid);
  const std::string qdir = "quarantine/" + hex16(pid);
  mkdirs_durable(qdir);
  std::vector<std::string> files = {rec.at("object").get<std::string>(),
                                    rec.at("manifest").get<std::string>()};
  if (rec.contains("l0")) files.push_back(idx_for(files[0]));
  for (const auto& rel : files) {
    if (exists(abs(rel))) {
      durable_rename(abs(rel), abs(qdir + "/" + fs::path(rel).filename().string()));
    }
  }
  journal_.append({{"r", "QUARANTINE"}, {"product_id", pid}, {"reason", reason}});
  apply_record({{"r", "QUARANTINE"}, {"product_id", pid}});
  if (!recovering_) {
    index_.remove(pid);
  }
  log_.error("product_quarantined",
             {{"code", "OE-STORE-QUAR"}, {"product_id", pid}, {"reason", reason}});
  if (on_event) on_event({{"topic", "quarantined"}, {"product_id", pid}, {"reason", reason}});
}

void Store::recover_delete_orphans(RecoveryReport& r) {
  std::set<std::string> keep;
  for (const auto& [pid, rec] : committed_) {
    if (quarantined_.count(pid)) continue;
    keep.insert(rec.at("manifest").get<std::string>());
    if (ps_.count(pid) && ps_.at(pid).state == "DELETED") continue;  // object reclaimed
    keep.insert(rec.at("object").get<std::string>());
    if (rec.contains("l0")) keep.insert(idx_for(rec.at("object").get<std::string>()));
  }
  for (const auto& [pid, rec] : seg_open_) {
    keep.insert(rec.at("bin").get<std::string>());
    keep.insert(idx_for(rec.at("bin").get<std::string>()));
  }
  for (const char* top : {"objects", "manifests", "segments"}) {
    std::vector<fs::path> doomed;
    for (const auto& e : fs::recursive_directory_iterator(abs(top))) {
      if (!e.is_regular_file()) continue;
      const std::string rel = fs::relative(e.path(), cfg_.root).generic_string();
      if (!keep.count(rel)) doomed.push_back(e.path());
    }
    for (const auto& p : doomed) {
      log_.warn("orphan_deleted", {{"code", "OE-STORE-ORPHAN"},
                                   {"path", fs::relative(p, cfg_.root).generic_string()}});
      fs::remove(p);
      fsync_path(p.parent_path().string());
      ++r.orphans_deleted;
    }
  }
}

void Store::recover_segments(RecoveryReport& r) {
  const auto open = seg_open_;  // commit/drop below mutate seg_open_
  for (const auto& [pid, rec] : open) {
    const std::string bin_rel = rec.at("bin").get<std::string>();
    const auto rr = SegmentWriter::recover(abs(bin_rel), abs(idx_for(bin_rel)));
    r.frames_dropped += rr.dropped_entries;
    log_.warn("segment_recovered",
              {{"code", "OE-STORE-SEGREC"}, {"product_id", pid}, {"bin", bin_rel},
               {"frames_kept", rr.kept}, {"entries_dropped", rr.dropped_entries},
               {"bytes_dropped", rr.dropped_bytes}});
    if (rr.kept == 0) {
      drop_segment(pid, bin_rel, "recovery_empty");
      ++r.segments_dropped;
    } else {
      commit_segment(pid, rec.at("stream_id").get<uint32_t>(), rec.at("acq_id").get<uint64_t>(),
                     bin_rel, rr.stats, rr.sha256, "recovery", json::array({"truncated"}),
                     boot_of(pid));
      ++r.segments_recovered;
    }
  }
}

void Store::recover_index(RecoveryReport& r) {
  bool ok = false;
  try {
    index_.open();
    ok = index_.integrity_ok();
  } catch (const std::exception& e) {
    log_.error("index_open_failed", {{"code", "OE-STORE-IDX"}, {"what", e.what()}});
  }
  if (ok && index_.schema_version() != IndexDb::kSchemaVersion) ok = false;  // older layout
  if (!ok) {
    log_.warn("index_rebuild", {{"code", "OE-STORE-IDX"}});
    index_.recreate();
    r.index_rebuilt = true;
  }
  const auto have = index_.all_ids();
  index_.begin();
  for (const auto& [pid, rec] : committed_) {
    if (quarantined_.count(pid)) continue;
    if (have.count(pid)) {
      // Lifecycle fields change after commit: reconcile them with the journal.
      const auto row = index_.get(pid);
      const PState& p = ps_.at(pid);
      if (row && row->state == p.state && row->pinned == p.pinned &&
          row->priority_current == p.priority && row->drop_reason == p.drop_reason &&
          row->state_mt == p.state_mt) {
        continue;
      }
    }
    index_.upsert(row_for(pid));
    ++r.index_rows_fixed;
  }
  for (const uint64_t pid : have) {
    if (!committed_.count(pid) || quarantined_.count(pid)) {
      index_.remove(pid);
      ++r.index_rows_fixed;
    }
  }
  index_.commit_txn();
}

ProductRow Store::row_for(uint64_t pid) {
  const auto& rec = committed_.at(pid);
  const auto raw = read_file(abs(rec.at("manifest").get<std::string>()));
  ProductRow row = ProductRow::from_manifest(json::from_cbor(raw), rec);
  if (auto it = ps_.find(pid); it != ps_.end()) {
    row.state = it->second.state;
    row.pinned = it->second.pinned;
    row.priority_current = it->second.priority;
    row.drop_reason = it->second.drop_reason;
    row.state_mt = it->second.state_mt;
  }
  return row;
}

// ---------------------------------------------------------------- manifests + commit

json Store::base_manifest(uint64_t pid, uint64_t acq, const std::string& type,
                          const std::string& level, const std::string& component) const {
  const std::string rc = retention_class_for(level);
  const auto pit = policy_.class_base.find(rc);
  return {{"product_id", pid},
          {"acq_id", acq},
          {"type", type},
          {"level", level},
          {"parents", {{"requires", json::array()}, {"derived_from", json::array()}}},
          {"producer", {{"component", component}, {"version", cfg_.version},
                        {"image_hash", cfg_.image_hash}}},
          {"config_hash", ""},
          {"cal_version", ""},
          {"time", {{"start_ns", 0}, {"end_ns", 0}, {"time_base_version", 0}}},
          {"size", 0},
          {"sha256", json::binary(std::vector<uint8_t>(32, 0))},
          {"compression", "none"},
          {"retention_class", rc},
          {"priority_initial", pit == policy_.class_base.end() ? 0.0 : pit->second},
          {"quality_flags", json::array()},
          {"created", {{"mission_time_ns", mission_ns_}, {"boot_count", boot_count_ & 0xFFFF}}},
          {"extra", json::object()}};
}

std::vector<uint8_t> Store::sign_manifest(json& m) const {
  m.erase("signature");
  const auto body = cbor_canonical(m);
  const auto sig = key_.sign(body);
  m["signature"] = bin(sig.data(), sig.size());
  return cbor_canonical(m);
}

void Store::commit_record(const json& m, const std::string& object_rel,
                          const std::string& manifest_rel, uint64_t manifest_size,
                          const json& l0) {
  const uint64_t pid = m.at("product_id").get<uint64_t>();
  json rec = {{"r", "COMMIT"},
              {"product_id", pid},
              {"acq_id", m.at("acq_id")},
              {"type", m.at("type")},
              {"level", m.at("level")},
              {"object", object_rel},
              {"manifest", manifest_rel},
              {"size", m.at("size")},
              {"manifest_size", manifest_size},
              {"sha256", m.at("sha256")},
              {"rc", m.at("retention_class")},
              {"priority", m.at("priority_initial")},
              {"created_mt", m.at("created").at("mission_time_ns")},
              {"requires", m.at("parents").at("requires")},
              {"derived_from", m.at("parents").at("derived_from")}};
  if (!l0.is_null()) rec["l0"] = l0;
  journal_.append(rec);  // the commit point (fsync inside)
  apply_record(rec);
  ++products_committed_;
  fault_point("commit.after_journal");
  if (recovering_) return;  // recover_index reconciles every row in one pass
  index_.begin();
  ProductRow row = ProductRow::from_manifest(m, rec);
  row.state_mt = ps_.at(pid).state_mt;
  index_.upsert(row);
  index_.commit_txn();
  fault_point("commit.after_index");
  emit_committed(pid);
}

void Store::emit_committed(uint64_t pid) {
  if (!on_event) return;
  if (auto row = index_.get(pid)) on_event({{"topic", "committed"}, {"product", row->summary()}});
}

uint64_t Store::commit_object(uint64_t pid, json m, const std::string& staged_obj_rel,
                              const std::string& level) {
  const uint64_t acq = m.at("acq_id").get<uint64_t>();
  // Manifest: write and sign in staging/, fsync.
  const auto bytes = sign_manifest(m);
  const std::string man_stage = "staging/" + hex16(pid) + ".cbor";
  write_synced(abs(man_stage), bytes);
  fault_point("commit.after_manifest");
  // Rename both into place, fsync both parent directories.
  const std::string obj_dir = "objects/" + level + "/" + hex16(acq);
  const std::string man_dir = "manifests/" + hex16(acq);
  mkdirs_durable(obj_dir);
  mkdirs_durable(man_dir);
  const std::string obj_rel = obj_dir + "/" + hex16(pid) + ".bin";
  const std::string man_rel = man_dir + "/" + hex16(pid) + ".cbor";
  if (::rename(abs(staged_obj_rel).c_str(), abs(obj_rel).c_str()) != 0) {
    throw StoreError("E_INTERNAL", "rename object: " + std::string(std::strerror(errno)));
  }
  fault_point("commit.after_rename_object");
  if (::rename(abs(man_stage).c_str(), abs(man_rel).c_str()) != 0) {
    throw StoreError("E_INTERNAL", "rename manifest: " + std::string(std::strerror(errno)));
  }
  fsync_path(abs(obj_dir));
  fsync_path(abs(man_dir));
  fsync_path(abs("staging"));
  fault_point("commit.after_rename");
  commit_record(m, obj_rel, man_rel, bytes.size(), json());
  return pid;
}

// ---------------------------------------------------------------- staged products

Store::Staged Store::begin_product(const std::string& type, const std::string& level,
                                   uint64_t acq_id, const json& parents,
                                   const std::string& component) {
  if (type.empty()) throw StoreError("E_INTERNAL", "type required");
  if (!kLevels.count(level) || level == "L0") {
    throw StoreError("E_INTERNAL", "bad level for a staged product: " + level);
  }
  json p = {{"requires", json::array()}, {"derived_from", json::array()}};
  if (parents.is_object()) {
    for (const char* k : {"requires", "derived_from"}) {
      if (!parents.contains(k)) continue;
      for (const auto& v : parents.at(k)) p[k].push_back(v.get<uint64_t>());
    }
  }
  // I7: a required parent must be present.
  for (const auto& v : p["requires"]) {
    const uint64_t pp = v.get<uint64_t>();
    if (!committed_.count(pp) || quarantined_.count(pp)) {
      throw StoreError("E_NOENT", "required parent " + std::to_string(pp) + " not present");
    }
  }
  if (pressure_ == "black" && retention_class_for(level) != "R0") {
    throw StoreError("E_NOSPACE", "pressure Black: only R0 writes");
  }
  const uint64_t h = next_handle_++;
  staged_[h] = StagedProduct{h, type, level, component, acq_id, p};
  const std::string path = abs("staging/" + hex16(h) + ".bin");
  const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
  if (fd < 0) throw StoreError("E_INTERNAL", "create staging file");
  ::close(fd);
  return {h, path};
}

uint64_t Store::commit(uint64_t handle, const std::vector<uint8_t>& claim, const json& fields) {
  auto it = staged_.find(handle);
  if (it == staged_.end()) throw StoreError("E_NOENT", "unknown handle");
  const StagedProduct sp = it->second;
  const std::string obj_stage = "staging/" + hex16(handle) + ".bin";

  static const std::set<std::string> allowed = {"time", "config_hash", "cal_version", "footprint",
                                                "priority", "quality_flags", "extra",
                                                "compression", "producer_version"};
  if (!fields.is_null() && !fields.is_object()) throw StoreError("E_INTERNAL", "bad manifest_fields");
  if (fields.is_object()) {
    for (const auto& [k, v] : fields.items()) {
      if (!allowed.count(k)) throw StoreError("E_INTERNAL", "unknown manifest field " + k);
    }
  }

  // fsync(data), then hash and compare with the claim.
  fsync_path(abs(obj_stage));
  fault_point("commit.after_data_fsync");
  uint64_t size = 0;
  const auto sha = hash_file(abs(obj_stage), &size);
  if (claim.size() != sha.size() || !std::equal(sha.begin(), sha.end(), claim.begin())) {
    ::unlink(abs(obj_stage).c_str());
    staged_.erase(it);
    ++hash_mismatch_;
    log_.warn("commit_hash_mismatch", {{"code", "OE-STORE-HASH"}, {"type", sp.type},
                                       {"component", sp.component}});
    throw StoreError("E_HASH", "sha256 mismatch");
  }

  try {
    admit(retention_class_for(sp.level), size);
  } catch (const StoreError&) {
    ::unlink(abs(obj_stage).c_str());
    staged_.erase(it);
    throw;
  }
  const uint64_t pid = next_product_id();
  json m = base_manifest(pid, sp.acq_id, sp.type, sp.level, sp.component);
  m["parents"] = sp.parents;
  m["size"] = size;
  m["sha256"] = bin(sha.data(), sha.size());
  if (fields.is_object()) {
    try {
      if (fields.contains("time")) {
        const auto& t = fields.at("time");
        m["time"] = {{"start_ns", t.at("start_ns").get<uint64_t>()},
                     {"end_ns", t.at("end_ns").get<uint64_t>()},
                     {"time_base_version", t.value("time_base_version", uint64_t{0})}};
      }
      if (fields.contains("config_hash")) m["config_hash"] = fields.at("config_hash").get<std::string>();
      if (fields.contains("cal_version")) m["cal_version"] = fields.at("cal_version").get<std::string>();
      if (fields.contains("footprint")) m["footprint"] = fields.at("footprint");
      if (fields.contains("priority")) m["priority_initial"] = fields.at("priority").get<double>();
      if (fields.contains("quality_flags")) {
        m["quality_flags"] = json::array();
        for (const auto& q : fields.at("quality_flags")) m["quality_flags"].push_back(q.get<std::string>());
      }
      if (fields.contains("extra")) {
        if (!fields.at("extra").is_object()) throw std::runtime_error("extra must be a map");
        m["extra"] = fields.at("extra");
      }
      if (fields.contains("compression")) {
        const auto c = fields.at("compression").get<std::string>();
        if (c != "none" && c != "zstd") throw std::runtime_error("compression must be none|zstd");
        m["compression"] = c;
      }
      if (fields.contains("producer_version")) {
        m["producer"]["version"] = fields.at("producer_version").get<std::string>();
      }
    } catch (const StoreError&) {
      throw;
    } catch (const std::exception& e) {
      ::unlink(abs(obj_stage).c_str());
      staged_.erase(it);
      throw StoreError("E_INTERNAL", std::string("bad manifest_fields: ") + e.what());
    }
  }
  // Floats stay floats in the canonical encoding (cbor2 parity): priority is a float.
  m["priority_initial"] = m["priority_initial"].get<double>();
  staged_.erase(it);
  return commit_object(pid, std::move(m), obj_stage, sp.level);
}

void Store::abort(uint64_t handle) {
  auto it = staged_.find(handle);
  if (it == staged_.end()) throw StoreError("E_NOENT", "unknown handle");
  ::unlink(abs("staging/" + hex16(handle) + ".bin").c_str());
  staged_.erase(it);
  ++aborts_;
}

uint64_t Store::put_ancillary(uint64_t acq_id, const std::string& type, const json& records,
                              const std::string& component) {
  if (!records.is_array() || records.empty()) throw StoreError("E_INTERNAL", "records must be a non-empty list");
  if (type.rfind("anc.", 0) != 0) throw StoreError("E_INTERNAL", "ancillary type must be anc.*");
  uint64_t t0 = UINT64_MAX, t1 = 0, tbv = 0;
  for (const auto& rec : records) {
    if (!rec.is_object()) throw StoreError("E_INTERNAL", "records must be maps");
    if (rec.contains("mission_time_ns")) {
      const auto t = rec.at("mission_time_ns").get<uint64_t>();
      t0 = std::min(t0, t);
      t1 = std::max(t1, t);
    }
    if (rec.contains("time_base_version")) tbv = std::max(tbv, rec.at("time_base_version").get<uint64_t>());
  }
  if (t0 == UINT64_MAX) t0 = t1 = mission_ns_;

  const uint64_t h = next_handle_++;
  const std::string obj_stage = "staging/" + hex16(h) + ".bin";
  const auto body = cbor_canonical({{"type", type}, {"acq_id", acq_id}, {"records", records}});
  admit("R3", body.size());
  write_synced(abs(obj_stage), body);
  const auto sha = sha256(body.data(), body.size());
  const uint64_t pid = next_product_id();
  json m = base_manifest(pid, acq_id, type, "ANC", component);
  m["size"] = body.size();
  m["sha256"] = bin(sha.data(), sha.size());
  m["time"] = {{"start_ns", t0}, {"end_ns", t1}, {"time_base_version", tbv}};
  m["extra"] = {{"n_records", records.size()}};
  return commit_object(pid, std::move(m), obj_stage, "ANC");
}

// ---------------------------------------------------------------- L0 segments

uint64_t Store::open_segment(uint32_t stream_id, uint64_t acq_id) {
  (void)l0_type_for(stream_id);  // validates the stream
  const auto key = std::make_pair(stream_id, acq_id);
  if (auto it = live_key_.find(key); it != live_key_.end()) return it->second;  // idempotent
  if (pressure_ == "black") throw StoreError("E_NOSPACE", "pressure Black: no new segments");
  admit(retention_class_for(l0_level_for(stream_id)), 0);
  const uint64_t sid = next_product_id();  // unique across boots; never reused
  LiveSeg s;
  s.segment_id = sid;
  s.stream_id = stream_id;
  s.acq_id = acq_id;
  live_.emplace(sid, std::move(s));
  live_key_[key] = sid;
  return sid;
}

void Store::start_physical(LiveSeg& s) {
  const uint64_t pid = next_product_id();
  const uint64_t n = ++seg_n_[{s.acq_id, s.stream_id}];
  const std::string dir = "segments/" + hex16(s.acq_id) + "/" + std::to_string(s.stream_id);
  mkdirs_durable(dir);
  s.bin_rel = dir + "/seg-" + std::to_string(n) + ".bin";
  const json rec = {{"r", "SEG_OPEN"}, {"product_id", pid}, {"stream_id", s.stream_id},
                    {"acq_id", s.acq_id}, {"n", n}, {"bin", s.bin_rel}};
  journal_.append(rec);
  apply_record(rec);
  fault_point("seg.open.after_journal");
  s.writer = std::make_unique<SegmentWriter>(abs(s.bin_rel), abs(idx_for(s.bin_rel)), cfg_.o_direct);
  fsync_path(abs(dir));
  s.product_id = pid;
  s.unsynced = 0;
}

bool Store::append_frame(uint64_t segment_id, const oe_frame_hdr_t& hdr, const uint8_t* payload) {
  auto it = live_.find(segment_id);
  if (it == live_.end()) throw StoreError("E_NOENT", "unknown segment_id");
  LiveSeg& s = it->second;
  if (hdr.stream_id != s.stream_id || hdr.acq_id != s.acq_id) {
    throw StoreError("E_STATE", "frame stream/acq does not match the segment");
  }
  const auto key = std::make_pair(s.stream_id, s.acq_id);
  if (pressure_ == "black") throw StoreError("E_NOSPACE", "pressure Black: only R0 writes");
  if (auto m = l0_max_seq_.find(key); m != l0_max_seq_.end() && hdr.seq_first <= m->second) {
    ++dups_;  // re-sent after a reconnect or a store restart: already stored
    return false;
  }
  const uint64_t rec = record_size(hdr.payload_bytes);
  if (s.writer && s.writer->stats().frames > 0 &&
      s.writer->stats().bytes + rec > cfg_.segment_max_bytes) {
    seal_physical(s, "max_bytes");
  }
  if (!s.writer) start_physical(s);
  s.writer->append(hdr, payload, hdr.payload_bytes);
  l0_max_seq_[key] = hdr.seq_last;
  ++frames_;
  bytes_l0_ += rec;
  s.unsynced += rec;
  if (cfg_.writeback_chunk_bytes && s.unsynced >= cfg_.writeback_chunk_bytes) {
    s.writer->start_writeback();  // smooth the seal-time fsync; does not wait
    s.unsynced = 0;
  }
  return true;
}

uint64_t Store::seal_physical(LiveSeg& s, const std::string& reason) {
  const auto sha = s.writer->seal();
  fault_point("seg.seal.after_fsync");
  const SegmentStats st = s.writer->stats();
  s.writer.reset();
  const uint64_t pid = s.product_id;
  s.product_id = 0;
  if (st.frames == 0) {
    drop_segment(pid, s.bin_rel, "empty");
    return 0;
  }
  commit_segment(pid, s.stream_id, s.acq_id, s.bin_rel, st, sha, reason, json::array(), boot_count_);
  s.last_product = pid;
  return pid;
}

uint64_t Store::commit_segment(uint64_t pid, uint32_t stream_id, uint64_t acq_id,
                               const std::string& bin_rel, const SegmentStats& st,
                               const Sha256Digest& sha, const std::string& reason,
                               const json& extra_flags, uint64_t created_boot) {
  const std::string level = l0_level_for(stream_id);
  json m = base_manifest(pid, acq_id, l0_type_for(stream_id), level, "oe-stored");
  m["time"] = {{"start_ns", st.t_start}, {"end_ns", st.t_end},
               {"time_base_version", st.time_base_version}};
  m["size"] = st.bytes;
  m["sha256"] = bin(sha.data(), sha.size());
  json q = quality_names(st.flags);
  for (const auto& f : extra_flags) q.push_back(f);
  m["quality_flags"] = q;
  m["created"] = {{"mission_time_ns", mission_ns_ ? mission_ns_ : st.t_end},
                  {"boot_count", created_boot & 0xFFFF}};
  const std::string idx_name = fs::path(idx_for(bin_rel)).filename().string();
  m["extra"] = {{"stream_id", stream_id}, {"frames", st.frames}, {"seq_first", st.seq_first},
                {"seq_last", st.seq_last}, {"gaps", st.gaps}, {"crc_errors", st.crc_errors},
                {"seal_reason", reason}, {"record_align", kRecordAlign}, {"idx", idx_name}};
  const auto bytes = sign_manifest(m);
  const std::string man_stage = "staging/" + hex16(pid) + ".cbor";
  write_synced(abs(man_stage), bytes);
  fault_point("seg.seal.after_manifest");
  const std::string man_dir = "manifests/" + hex16(acq_id);
  mkdirs_durable(man_dir);
  const std::string man_rel = man_dir + "/" + hex16(pid) + ".cbor";
  durable_rename(abs(man_stage), abs(man_rel));
  fault_point("seg.seal.after_rename");
  commit_record(m, bin_rel, man_rel, bytes.size(),
                {{"stream_id", stream_id}, {"seq_last", st.seq_last}});
  log_.info("segment_committed", {{"code", "OE-STORE-SEAL"}, {"product_id", pid},
                                  {"stream_id", stream_id}, {"acq_id", acq_id},
                                  {"frames", st.frames}, {"bytes", st.bytes}, {"reason", reason}});
  return pid;
}

void Store::drop_segment(uint64_t pid, const std::string& bin_rel, const std::string& reason) {
  const json rec = {{"r", "SEG_DROP"}, {"product_id", pid}, {"reason", reason}};
  journal_.append(rec);
  apply_record(rec);
  ::unlink(abs(bin_rel).c_str());
  ::unlink(abs(idx_for(bin_rel)).c_str());
  fsync_path(parent_dir(abs(bin_rel)));
}

std::optional<uint64_t> Store::seal_segment(uint64_t segment_id, const std::string& reason) {
  auto it = live_.find(segment_id);
  if (it == live_.end()) throw StoreError("E_NOENT", "unknown segment_id");
  LiveSeg& s = it->second;
  if (s.writer) seal_physical(s, reason);
  const auto last = s.last_product;
  live_key_.erase({s.stream_id, s.acq_id});
  live_.erase(it);
  return last;
}

void Store::shutdown() {
  for (auto& [sid, s] : live_) {
    if (s.writer) seal_physical(s, "shutdown");
  }
  live_.clear();
  live_key_.clear();
  for (const auto& [h, sp] : staged_) ::unlink(abs("staging/" + hex16(h) + ".bin").c_str());
  staged_.clear();
}

// ---------------------------------------------------------------- read side

Store::Opened Store::open(uint64_t product_id) {
  auto it = committed_.find(product_id);
  if (it == committed_.end() || quarantined_.count(product_id)) {
    throw StoreError("E_NOENT", "no such product");
  }
  Opened o;
  o.manifest_cbor = read_file(abs(it->second.at("manifest").get<std::string>()));
  o.manifest = json::from_cbor(o.manifest_cbor);
  o.object_path = abs(it->second.at("object").get<std::string>());
  return o;
}

json Store::usage() {
  uint64_t used = 0;
  json by_class = json::object();
  for (const auto& [cls, bytes] : class_used_) {
    by_class[cls] = bytes;
    used += bytes;
  }
  uint64_t open_bytes = 0;
  for (const auto& [sid, s] : live_) {
    if (s.writer) open_bytes += s.writer->stats().bytes;
  }
  used += open_bytes;
  struct statvfs sv {};
  uint64_t fs_size = 0, fs_free = 0;
  if (::statvfs(cfg_.root.c_str(), &sv) == 0) {
    fs_size = static_cast<uint64_t>(sv.f_blocks) * sv.f_frsize;
    fs_free = static_cast<uint64_t>(sv.f_bavail) * sv.f_frsize;
  }
  (void)fs_size;
  (void)used;
  uint64_t backlog = 0;
  for (const auto& [pid, p] : ps_) backlog += p.state == "TRANSMITTED" ? 1 : 0;
  return {{"capacity", policy_.capacity_bytes ? policy_.capacity_bytes : fs_size},
          {"usable", usable_bytes()}, {"reserve", policy_.reserve_bytes},
          {"reserve_released", reserve_released_}, {"used", used_bytes()}, {"fill", fill()},
          {"by_class", by_class}, {"quotas", policy_.quotas},
          {"open_segment_bytes", open_bytes}, {"pressure", pressure_}, {"journal_lag", 0},
          {"policy_version", policy_.version}, {"ack_backlog", backlog},
          // The active policy's priority formula (§6.8), for the prioritiser (M5).
          {"priority", {{"class_base", policy_.class_base},
                        {"weights", {{"plugin_score", policy_.w_plugin_score},
                                     {"age_per_hour", policy_.w_age_per_hour}}},
                        {"bounds", {{"min", policy_.prio_min}, {"max", policy_.prio_max}}}}},
          // Ack-loop values for oe-downlink (§6.8, §6.10; CR-5, M6).
          {"downlink", {{"ack_timeout_passes", policy_.ack_timeout_passes},
                        {"max_retries", policy_.max_retries}}},
          {"evictions_by_reason", evictions_by_reason_},
          {"products", committed_.size() - quarantined_.size()},
          {"quarantined", quarantined_.size()}, {"fs_free", fs_free},
          {"boot_count", boot_count_}};
}

json Store::hk() {
  uint64_t open = 0;
  for (const auto& [sid, s] : live_) open += s.writer ? 1 : 0;
  return {{"boot_count", boot_count_}, {"products", committed_.size() - quarantined_.size()},
          {"quarantined", quarantined_.size()}, {"frames", frames_}, {"dup_frames", dups_},
          {"l0_bytes", bytes_l0_}, {"open_segments", open}, {"staged", staged_.size()},
          {"commits", products_committed_}, {"hash_mismatch", hash_mismatch_},
          {"aborts", aborts_}, {"journal_records", journal_.records_written()},
          {"recovery_ms", recovery_ms_}, {"pressure", pressure_}, {"fill", fill()},
          {"storage_amber", pressure_ != "green"}, {"used", used_bytes()},
          {"by_class", class_used_}, {"evictions_by_reason", evictions_by_reason_},
          {"policy_version", policy_.version}};
}

}  // namespace oe::store
