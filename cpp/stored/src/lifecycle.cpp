// oe-stored: lifecycle, retention classes, quotas, pressure and GC (BRIEF §6.7), and the
// signed mission policy (§6.8). Every change is journaled before it takes effect:
//   STATE {product_id, from, to, reason, by, mt}   PIN {product_id, pinned, reason}
//   PRIORITY {product_id, priority, reason}         TAG {acq_id, tags, mt}
//   POLICY {policy_version, sha256, by}             PRESSURE {level, fill, mt}
// Evictions go STORED.. -> EVICTABLE (reason "policy:<rule>" = DROPPED) -> DELETED ("gc"):
// the object is unlinked after the DELETED record; the manifest stays (tombstone, lineage).
//
// Invariant guards: a product that a live product `requires` is never deleted (I7); a pinned
// product is never evicted by pressure; nothing unacked is deleted except by a policy rule
// or an authenticated ground DELETE (I6).
#include <fcntl.h>
#include <sys/statvfs.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <tuple>

#include "oe/stored/fsutil.hpp"
#include "oe/stored/store.hpp"

using nlohmann::json;

namespace oe::store {

namespace {
// (role, from, to) the API may request (§6.7 "moved by"). ACK needs the product hash.
const std::set<std::tuple<std::string, std::string, std::string>> kTransitions = {
    {"downlink", "STORED", "QUEUED"},         {"downlink", "QUEUED", "STORED"},
    {"downlink", "QUEUED", "TRANSMITTING"},   {"downlink", "TRANSMITTING", "TRANSMITTED"},
    {"downlink", "TRANSMITTING", "QUEUED"},   {"downlink", "TRANSMITTED", "QUEUED"},
    {"ground_cmd", "TRANSMITTED", "ACKED"},   {"ground_cmd", "TRANSMITTED", "QUEUED"},
    // An authenticated ACK whose hash matches proves the ground holds the product, whatever
    // the downlink's view: a late ACK can arrive after an ack timeout re-queued the product,
    // or after a pass ended with it re-queued or back in STORED (M6).
    {"ground_cmd", "QUEUED", "ACKED"},        {"ground_cmd", "TRANSMITTING", "ACKED"},
    {"ground_cmd", "STORED", "ACKED"},
};
const std::set<std::string> kStates = {"STAGING", "STORED", "QUEUED", "TRANSMITTING", "TRANSMITTED",
                                       "ACKED", "EVICTABLE", "DELETED", "QUARANTINED"};
}  // namespace

// ---------------------------------------------------------------- policy

void Store::load_policy_at_boot() {
  if (!exists(cfg_.policy_pubkey)) {
    throw std::runtime_error("policy public key missing: " + cfg_.policy_pubkey +
                             " (run `make policy`)");
  }
  policy_pub_ = read_file(cfg_.policy_pubkey);
  const std::string state = abs("state/policy.cbor");
  if (exists(state)) {
    try {
      const auto [pc, sig] = split_bundle(read_file(state));
      install_policy(verify_policy(pc, sig, policy_pub_));
    } catch (const StoreError& e) {
      log_.error("policy_state_invalid", {{"code", "OE-STORE-POLICY"}, {"error", e.what()}});
    }
  }
  if (!have_policy_) {
    if (!exists(cfg_.initial_policy)) {
      throw std::runtime_error("no valid policy: state/policy.cbor absent/invalid and " +
                               cfg_.initial_policy + " missing (run `make policy`)");
    }
    const auto bundle = read_file(cfg_.initial_policy);
    const auto [pc, sig] = split_bundle(bundle);
    Policy p = verify_policy(pc, sig, policy_pub_);  // throws: a bad initial policy is fatal
    atomic_write(state, bundle);
    install_policy(std::move(p));
  }
  if (journal_policy_version_ < policy_.version) {  // first install, or a crash before the record
    const auto sha = sha256(policy_.policy_cbor.data(), policy_.policy_cbor.size());
    journal_.append({{"r", "POLICY"}, {"policy_version", policy_.version},
                     {"sha256", json::binary(std::vector<uint8_t>(sha.begin(), sha.end()))},
                     {"by", "boot"}});
    journal_policy_version_ = policy_.version;
  }
  log_.info("policy_active", {{"code", "OE-STORE-POLICY"}, {"policy_version", policy_.version}});
}

void Store::install_policy(Policy p) {
  policy_ = std::move(p);
  have_policy_ = true;
}

uint64_t Store::apply_policy(const std::vector<uint8_t>& policy_cbor, const std::vector<uint8_t>& sig,
                             const std::string& by) {
  Policy p;
  try {
    p = verify_policy(policy_cbor, sig, policy_pub_);
  } catch (const StoreError& e) {
    log_.warn("policy_rejected", {{"code", "OE-STORE-POLICY"}, {"by", by}, {"error", e.what()}});
    throw;
  }
  if (p.version <= policy_.version) {
    if (p.policy_cbor == policy_.policy_cbor) return policy_.version;  // idempotent re-send
    log_.warn("policy_rejected", {{"code", "OE-STORE-POLICY"}, {"by", by},
                                  {"error", "policy_version not newer"}, {"version", p.version}});
    throw StoreError("E_POLICY", "policy_version " + std::to_string(p.version) +
                                     " is not newer than " + std::to_string(policy_.version));
  }
  atomic_write(abs("state/policy.cbor"), make_bundle(policy_cbor, sig));
  fault_point("policy.after_state");
  const auto sha = sha256(policy_cbor.data(), policy_cbor.size());
  journal_.append({{"r", "POLICY"}, {"policy_version", p.version},
                   {"sha256", json::binary(std::vector<uint8_t>(sha.begin(), sha.end()))},
                   {"by", by}});
  journal_policy_version_ = p.version;
  install_policy(std::move(p));
  log_.info("policy_applied", {{"code", "OE-STORE-POLICY"}, {"policy_version", policy_.version},
                               {"by", by}});
  if (policy_.reserve_bytes && !reserve_released_) reserve_ensure();
  evaluate();
  return policy_.version;
}

// ---------------------------------------------------------------- capacity and pressure

uint64_t Store::usable_bytes() const {
  uint64_t cap = policy_.capacity_bytes;
  if (cap == 0) {
    struct statvfs sv {};
    if (::statvfs(cfg_.root.c_str(), &sv) == 0) cap = static_cast<uint64_t>(sv.f_blocks) * sv.f_frsize;
  }
  return cap > policy_.reserve_bytes ? cap - policy_.reserve_bytes : 1;
}

uint64_t Store::used_bytes() const {
  uint64_t used = 0;
  for (const auto& [rc, b] : class_used_) used += b;
  for (const auto& [sid, s] : live_) used += s.writer ? s.writer->stats().bytes : 0;
  return used;
}

double Store::fill() const {
  return static_cast<double>(used_bytes()) / static_cast<double>(usable_bytes());
}

bool Store::reserve_touched() const {
  const auto it = class_used_.find("R0");
  const uint64_t r0 = it == class_used_.end() ? 0 : it->second;
  return static_cast<double>(r0) > policy_.quotas.at("R0") * static_cast<double>(usable_bytes());
}

std::string Store::level_now() const {
  const double f = fill();
  if (f > policy_.black || reserve_touched()) return "black";
  if (f >= policy_.red) return "red";
  if (f >= policy_.amber) return "amber";
  return "green";
}

void Store::set_pressure(const std::string& level) {
  if (level == pressure_) return;
  const std::string from = pressure_;
  pressure_ = level;
  const double f = fill();
  journal_.append({{"r", "PRESSURE"}, {"level", level}, {"from", from}, {"fill", f},
                   {"mt", mission_ns_}});
  log_.warn("pressure_changed", {{"code", "OE-STORE-PRESSURE"}, {"from", from}, {"to", level},
                                 {"fill", f}, {"used", used_bytes()}, {"usable", usable_bytes()}});
  if (level == "black") {
    reserve_release();
  } else if (reserve_released_) {
    reserve_ensure();
  }
  if (on_event) on_event({{"topic", "pressure"}, {"level", level}, {"from", from}, {"fill", f}});
}

void Store::reserve_ensure() {
  if (policy_.reserve_bytes == 0) {
    reserve_released_ = false;
    return;
  }
  const std::string path = abs("reserve/reserve.bin");
  mkdirs_durable("reserve");
  if (exists(path) && file_size(path) == policy_.reserve_bytes) {
    reserve_released_ = false;
    return;
  }
  const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_CLOEXEC, 0600);
  if (fd < 0) return;
  const int rc = ::posix_fallocate(fd, 0, static_cast<off_t>(policy_.reserve_bytes));
  ::close(fd);
  if (rc != 0) {
    ::unlink(path.c_str());
    log_.error("reserve_alloc_failed", {{"code", "OE-STORE-RESERVE"}, {"error", std::strerror(rc)}});
    reserve_released_ = true;
    return;
  }
  reserve_released_ = false;
  log_.info("reserve_allocated", {{"code", "OE-STORE-RESERVE"}, {"bytes", policy_.reserve_bytes}});
}

void Store::reserve_release() {
  const std::string path = abs("reserve/reserve.bin");
  if (exists(path)) ::unlink(path.c_str());
  if (!reserve_released_) {
    log_.warn("reserve_released", {{"code", "OE-STORE-RESERVE"}, {"bytes", policy_.reserve_bytes}});
  }
  reserve_released_ = true;
}

void Store::admit(const std::string& rc, uint64_t bytes) {
  if (!have_policy_) throw StoreError("E_POLICY", "no active policy");
  if (pressure_ == "black" && rc != "R0") throw StoreError("E_NOSPACE", "pressure Black: only R0 writes");
  double limit = policy_.quotas.at(rc) * static_cast<double>(usable_bytes());
  if (rc == "R0") limit += static_cast<double>(policy_.reserve_bytes);  // "5% + reserve"
  const uint64_t used = class_used_[rc];
  if (static_cast<double>(used + bytes) > limit) {
    throw StoreError("E_NOSPACE", "class " + rc + " quota (" + std::to_string(used) + " + " +
                                      std::to_string(bytes) + " B > " +
                                      std::to_string(static_cast<uint64_t>(limit)) + " B)");
  }
}

// ---------------------------------------------------------------- transitions

void Store::index_update(uint64_t pid) {
  if (recovering_) return;
  index_.begin();
  index_.upsert(row_for(pid));
  index_.commit_txn();
}

void Store::unlink_object(uint64_t pid) {
  const json& rec = committed_.at(pid);
  const std::string obj = abs(rec.at("object").get<std::string>());
  ::unlink(obj.c_str());
  if (rec.contains("l0")) ::unlink((obj.substr(0, obj.size() - 4) + ".idx").c_str());
  fsync_path(parent_dir(obj));
}

void Store::transition(uint64_t pid, const std::string& to, const std::string& reason,
                       const std::string& by) {
  PState& p = ps_.at(pid);
  const std::string from = p.state;
  const json rec = {{"r", "STATE"}, {"product_id", pid}, {"from", from}, {"to", to},
                    {"reason", reason}, {"by", by}, {"mt", mission_ns_}};
  journal_.append(rec);
  apply_record(rec);
  fault_point("state.after_journal");
  if (to == "DELETED") unlink_object(pid);
  index_update(pid);
  if (on_event) {
    on_event({{"topic", "state_changed"}, {"product_id", pid}, {"from", from}, {"to", to},
              {"reason", reason}});
  }
}

bool Store::has_live_children(uint64_t pid) const {
  const auto it = children_.find(pid);
  if (it == children_.end()) return false;
  for (const uint64_t c : it->second) {
    const auto pc = ps_.find(c);
    if (pc != ps_.end() && pc->second.state != "DELETED") return true;
  }
  return false;
}

bool Store::evictable(uint64_t pid, bool unacked_only) const {
  const PState& p = ps_.at(pid);
  if (p.pinned || p.state == "DELETED" || p.state == "TRANSMITTING") return false;
  if (unacked_only && (p.state == "ACKED" || p.state == "EVICTABLE")) return false;
  return !has_live_children(pid);
}

void Store::evict(uint64_t pid, const std::string& rule) {
  if (ps_.at(pid).state != "EVICTABLE") transition(pid, "EVICTABLE", "policy:" + rule, "store");
  ++evictions_by_reason_[rule];
  log_.warn("product_evicted", {{"code", "OE-STORE-EVICT"}, {"product_id", pid}, {"rule", rule},
                                {"rc", ps_.at(pid).rc}, {"size", ps_.at(pid).size}});
  if (!ps_.at(pid).pinned && !has_live_children(pid)) transition(pid, "DELETED", "gc", "store");
}

void Store::maybe_evictable_after_ack(uint64_t pid) {
  const PState& p = ps_.at(pid);
  if (p.state != "ACKED" || p.pinned || p.rc == "R0" || has_live_children(pid)) return;
  transition(pid, "EVICTABLE", "acked", "store");  // retention rule met (§6.7)
}

void Store::set_state(uint64_t pid, const std::string& to, const std::string& reason,
                      const std::string& role, const std::vector<uint8_t>& sha) {
  if (!kStates.count(to)) throw StoreError("E_STATE", "unknown state " + to);
  auto it = ps_.find(pid);
  if (it == ps_.end()) throw StoreError("E_NOENT", "no such product");
  const std::string from = it->second.state;
  if (from == to) return;  // idempotent re-send (e.g. a repeated ACK)
  if (!kTransitions.count({role, from, to})) {
    throw StoreError("E_STATE", role + " may not move " + from + " -> " + to);
  }
  if (to == "ACKED") {  // an authenticated ACK must carry the matching hash (§6.7)
    const auto& want = committed_.at(pid).at("sha256").get_binary();
    if (sha.size() != want.size() || !std::equal(sha.begin(), sha.end(), want.begin())) {
      throw StoreError("E_HASH", "ACK hash does not match the product");
    }
  }
  transition(pid, to, reason, role);
  if (to == "ACKED") maybe_evictable_after_ack(pid);
  evaluate();
}

void Store::set_priority(uint64_t pid, double priority, const std::string& reason) {
  auto it = ps_.find(pid);
  if (it == ps_.end() || it->second.state == "DELETED") throw StoreError("E_NOENT", "no such product");
  const double p = policy_.clamp_priority(priority);
  const json rec = {{"r", "PRIORITY"}, {"product_id", pid}, {"priority", p}, {"reason", reason}};
  journal_.append(rec);
  apply_record(rec);
  index_update(pid);
}

void Store::tag_acquisition(uint64_t acq_id, const std::vector<std::string>& tags) {
  if (tags.empty()) throw StoreError("E_INTERNAL", "no tags");
  json t = json::array();
  for (const auto& s : tags) {
    if (s.empty()) throw StoreError("E_INTERNAL", "empty tag");
    t.push_back(s);
  }
  const json rec = {{"r", "TAG"}, {"acq_id", acq_id}, {"tags", t}, {"mt", mission_ns_}};
  journal_.append(rec);
  apply_record(rec);
  log_.info("acquisition_tagged", {{"code", "OE-STORE-TAG"}, {"acq_id", acq_id}, {"tags", t}});
  evaluate();
}

namespace {
template <class M>
std::vector<uint64_t> targets_of(const M& ps, uint64_t pid, uint64_t acq_id) {
  if ((pid == 0) == (acq_id == 0)) throw StoreError("E_INTERNAL", "give exactly one of product_id, acq_id");
  std::vector<uint64_t> out;
  for (const auto& [id, p] : ps) {
    if (p.state == "DELETED") continue;
    if ((pid && id == pid) || (acq_id && p.acq_id == acq_id)) out.push_back(id);
  }
  if (out.empty()) throw StoreError("E_NOENT", "no live product matches");
  return out;
}
}  // namespace

std::vector<uint64_t> Store::pin(uint64_t pid, uint64_t acq_id, bool pinned, const std::string& reason) {
  const auto ids = targets_of(ps_, pid, acq_id);
  for (const uint64_t id : ids) {
    if (ps_.at(id).pinned == pinned) continue;
    const json rec = {{"r", "PIN"}, {"product_id", id}, {"pinned", pinned}, {"reason", reason}};
    journal_.append(rec);
    apply_record(rec);
    index_update(id);
  }
  if (!pinned) {
    for (const uint64_t id : ids) maybe_evictable_after_ack(id);
    evaluate();
  }
  return ids;
}

std::vector<uint64_t> Store::ground_delete(uint64_t pid, uint64_t acq_id, const std::string& reason) {
  const auto ids = targets_of(ps_, pid, acq_id);
  const std::set<uint64_t> set(ids.begin(), ids.end());
  // I7: refuse if a live product outside the request still requires one of these.
  for (const uint64_t id : ids) {
    if (auto it = children_.find(id); it != children_.end()) {
      for (const uint64_t c : it->second) {
        if (!set.count(c) && ps_.count(c) && ps_.at(c).state != "DELETED") {
          throw StoreError("E_STATE", "product " + std::to_string(id) + " is required by live " +
                                          std::to_string(c));
        }
      }
    }
  }
  std::set<uint64_t> left(ids.begin(), ids.end());
  while (!left.empty()) {  // children before parents
    bool progress = false;
    for (auto it = left.begin(); it != left.end();) {
      if (!has_live_children(*it)) {
        transition(*it, "DELETED", "ground_delete: " + reason, "ground_cmd");
        ++evictions_by_reason_["ground_delete"];
        it = left.erase(it);
        progress = true;
      } else {
        ++it;
      }
    }
    if (!progress) throw StoreError("E_INTERNAL", "dependency cycle in delete");
  }
  evaluate();
  return ids;
}

// ---------------------------------------------------------------- policy engine

void Store::evaluate() {
  if (!have_policy_ || recovering_) return;
  set_pressure(level_now());

  // Retention: ACKED products whose rule is met (pin removed, children gone) -> EVICTABLE.
  for (const auto& [pid, p] : ps_) {
    if (p.state == "ACKED") maybe_evictable_after_ack(pid);
  }
  // R2 rule: L1 acked and raw_optional_after_l1_ack -> its raw parents are optional.
  if (policy_.raw_optional_after_l1_ack) {
    for (const auto& [pid, q] : ps_) {
      if (q.level != "L1" || !q.acked) continue;
      for (const uint64_t par : q.parents) {
        auto it = ps_.find(par);
        if (it != ps_.end() && it->second.rc == "R2" && evictable(par, true)) {
          evict(par, "l1_acked_raw_optional");
        }
      }
    }
  }
  // R2 rule: rejected_scene after the grace period (mission time); at Amber+ immediately.
  for (const auto& [acq, tags] : acq_tags_) {
    const auto t = tags.find("rejected_scene");
    if (t == tags.end()) continue;
    const bool due = pressure_ != "green" ||
                     (mission_ns_ >= t->second &&
                      mission_ns_ - t->second >= policy_.rejected_scene_grace_s * 1'000'000'000ull);
    if (!due) continue;
    for (const auto& [pid, p] : ps_) {
      if (p.acq_id == acq && p.rc == "R2" && evictable(pid, true)) evict(pid, "rejected_scene");
    }
  }
  // Amber and above: drop R4 (scratch).
  if (pressure_ != "green") {
    for (const auto& [pid, p] : ps_) {
      if (p.rc == "R4" && evictable(pid, false)) evict(pid, "pressure_amber_r4");
    }
  }
  // Red and above: evict unacked R2 by lowest priority, then R1 if allowed, then R3 whose
  // dependents are gone — until the fill is back under Red.
  if (pressure_ == "red" || pressure_ == "black") {
    const auto evict_class = [&](const std::string& rc, const std::string& rule) {
      std::vector<std::tuple<double, uint64_t, uint64_t>> cand;  // priority, created, pid
      for (const auto& [pid, p] : ps_) {
        if (p.rc == rc && evictable(pid, true)) cand.emplace_back(p.priority, p.created_mt, pid);
      }
      std::sort(cand.begin(), cand.end());
      for (const auto& [prio, created, pid] : cand) {
        if (fill() < policy_.red) return;
        evict(pid, rule);
      }
    };
    evict_class("R2", "pressure_red_r2");
    if (policy_.allow_unacked_r1_eviction) evict_class("R1", "pressure_red_r1");
    evict_class("R3", "pressure_red_r3");
  }
  // GC (every level): EVICTABLE -> DELETED.
  uint64_t n = 0;
  for (const auto& [pid, p] : ps_) {
    if (n >= cfg_.gc_batch) break;
    if (p.state == "EVICTABLE" && !p.pinned && !has_live_children(pid)) {
      transition(pid, "DELETED", "gc", "store");
      ++n;
    }
  }
  set_pressure(level_now());
}

}  // namespace oe::store
