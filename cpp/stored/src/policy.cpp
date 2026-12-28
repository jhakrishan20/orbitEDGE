#include "oe/stored/policy.hpp"

#include <algorithm>
#include <set>

#include "oe/cbor_canon.hpp"
#include "oe/crypto.hpp"
#include "oe/stored/store.hpp"

using nlohmann::json;

namespace oe::store {

namespace {
const std::set<std::string> kKeys = {"policy_version", "capacity_bytes", "reserve_bytes", "quotas",
                                     "pressure", "rejected_scene_grace_s",
                                     "raw_optional_after_l1_ack", "allow_unacked_r1_eviction",
                                     "ack_timeout_passes", "max_retries", "priority", "recording"};
const std::vector<std::string> kClasses = {"R0", "R1", "R2", "R3", "R4"};

[[noreturn]] void bad(const std::string& why) { throw StoreError("E_POLICY", "policy: " + why); }

void exact_keys(const json& j, const std::set<std::string>& keys, const std::string& where) {
  if (!j.is_object()) bad(where + " must be a map");
  for (const auto& [k, v] : j.items()) {
    if (!keys.count(k)) bad("unknown key " + where + "." + k);
  }
  for (const auto& k : keys) {
    if (!j.contains(k)) bad("missing key " + where + "." + k);
  }
}

double num(const json& j, const std::string& what) {
  if (!j.is_number()) bad(what + " must be a number");
  return j.get<double>();
}
uint64_t uint(const json& j, const std::string& what) {
  if (!j.is_number_unsigned() && !(j.is_number_integer() && j.get<int64_t>() >= 0)) {
    bad(what + " must be a non-negative integer");
  }
  return j.get<uint64_t>();
}
bool boolean(const json& j, const std::string& what) {
  if (!j.is_boolean()) bad(what + " must be a boolean");
  return j.get<bool>();
}
std::map<std::string, double> per_class(const json& j, const std::string& what) {
  exact_keys(j, std::set<std::string>(kClasses.begin(), kClasses.end()), what);
  std::map<std::string, double> out;
  for (const auto& c : kClasses) out[c] = num(j.at(c), what + "." + c);
  return out;
}
}  // namespace

Policy Policy::parse(const json& j) {
  exact_keys(j, kKeys, "policy");
  Policy p;
  p.version = uint(j.at("policy_version"), "policy_version");
  if (p.version == 0) bad("policy_version must be >= 1");
  p.capacity_bytes = uint(j.at("capacity_bytes"), "capacity_bytes");
  p.reserve_bytes = uint(j.at("reserve_bytes"), "reserve_bytes");
  p.quotas = per_class(j.at("quotas"), "quotas");
  double sum = 0;
  for (const auto& [c, q] : p.quotas) {
    if (q < 0 || q > 1) bad("quotas." + c + " outside [0,1]");
    sum += q;
  }
  if (sum > 1.0 + 1e-9) bad("quotas sum to more than 1");
  exact_keys(j.at("pressure"), {"amber", "red", "black"}, "pressure");
  p.amber = num(j["pressure"]["amber"], "pressure.amber");
  p.red = num(j["pressure"]["red"], "pressure.red");
  p.black = num(j["pressure"]["black"], "pressure.black");
  if (!(0 < p.amber && p.amber < p.red && p.red < p.black && p.black <= 1.0)) {
    bad("pressure thresholds must satisfy 0 < amber < red < black <= 1");
  }
  p.rejected_scene_grace_s = uint(j.at("rejected_scene_grace_s"), "rejected_scene_grace_s");
  p.raw_optional_after_l1_ack = boolean(j.at("raw_optional_after_l1_ack"), "raw_optional_after_l1_ack");
  p.allow_unacked_r1_eviction = boolean(j.at("allow_unacked_r1_eviction"), "allow_unacked_r1_eviction");
  p.ack_timeout_passes = uint(j.at("ack_timeout_passes"), "ack_timeout_passes");
  p.max_retries = uint(j.at("max_retries"), "max_retries");
  const json& pr = j.at("priority");
  exact_keys(pr, {"class_base", "weights", "bounds"}, "priority");
  p.class_base = per_class(pr.at("class_base"), "priority.class_base");
  exact_keys(pr.at("weights"), {"plugin_score", "age_per_hour"}, "priority.weights");
  p.w_plugin_score = num(pr["weights"]["plugin_score"], "priority.weights.plugin_score");
  p.w_age_per_hour = num(pr["weights"]["age_per_hour"], "priority.weights.age_per_hour");
  exact_keys(pr.at("bounds"), {"min", "max"}, "priority.bounds");
  p.prio_min = num(pr["bounds"]["min"], "priority.bounds.min");
  p.prio_max = num(pr["bounds"]["max"], "priority.bounds.max");
  if (p.prio_min > p.prio_max) bad("priority.bounds min > max");
  p.recording = j.at("recording");
  if (!p.recording.is_object()) bad("recording must be a map");
  for (const auto& [k, v] : p.recording.items()) {
    if (!v.is_string() || (v != "always" && v != "never" && v != "on_command")) {
      bad("recording." + k + " must be always|never|on_command");
    }
  }
  return p;
}

double Policy::clamp_priority(double v) const { return std::clamp(v, prio_min, prio_max); }

Policy verify_policy(const std::vector<uint8_t>& policy_cbor, const std::vector<uint8_t>& sig,
                     const std::vector<uint8_t>& pubkey) {
  if (pubkey.size() != crypto_sign_PUBLICKEYBYTES) bad("policy public key is not 32 bytes");
  if (sig.size() != crypto_sign_BYTES) bad("missing or malformed signature");
  if (!ed25519_verify(pubkey.data(), policy_cbor, sig.data())) bad("signature does not verify");
  json j;
  try {
    j = json::from_cbor(policy_cbor);
  } catch (const std::exception&) {
    bad("policy is not CBOR");
  }
  if (cbor_canonical(j) != policy_cbor) bad("policy is not canonical CBOR");
  Policy p = Policy::parse(j);
  p.policy_cbor = policy_cbor;
  return p;
}

std::pair<std::vector<uint8_t>, std::vector<uint8_t>> split_bundle(const std::vector<uint8_t>& b) {
  json j;
  try {
    j = json::from_cbor(b);
  } catch (const std::exception&) {
    bad("bundle is not CBOR");
  }
  if (!j.is_object() || !j.contains("policy") || !j["policy"].is_binary()) bad("bundle has no policy bstr");
  std::vector<uint8_t> sig;
  if (j.contains("signature") && j["signature"].is_binary()) sig = j["signature"].get_binary();
  return {j["policy"].get_binary(), sig};
}

std::vector<uint8_t> make_bundle(const std::vector<uint8_t>& policy_cbor,
                                 const std::vector<uint8_t>& signature) {
  return cbor_canonical({{"policy", json::binary(policy_cbor)}, {"signature", json::binary(signature)}});
}

}  // namespace oe::store
