// oe-stored: the signed mission policy (BRIEF §6.8).
//
// A policy bundle is a CBOR map {policy: bstr, signature: bstr}: `policy` is the canonical
// CBOR of the policy map (tools/sign_policy.py compiles config/policy/mission-policy.yaml),
// `signature` is Ed25519 over exactly those bytes. The store accepts a bundle only if the
// signature verifies with the configured policy public key, the map has exactly the known
// keys with sane values, and policy_version is newer than the active one.
#pragma once
#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

namespace oe::store {

struct Policy {
  uint64_t version = 0;
  uint64_t capacity_bytes = 0;  // 0 = filesystem size
  uint64_t reserve_bytes = 0;
  std::map<std::string, double> quotas;  // R0..R4, fractions of usable space
  double amber = 0, red = 0, black = 0;
  uint64_t rejected_scene_grace_s = 0;
  bool raw_optional_after_l1_ack = false;
  bool allow_unacked_r1_eviction = false;
  uint64_t ack_timeout_passes = 0, max_retries = 0;
  std::map<std::string, double> class_base;
  double w_plugin_score = 0, w_age_per_hour = 0, prio_min = 0, prio_max = 0;
  nlohmann::json recording;
  std::vector<uint8_t> policy_cbor;  // the signed bytes

  // Validate a decoded policy map; throws StoreError(E_POLICY) with the reason.
  static Policy parse(const nlohmann::json& j);
  double clamp_priority(double p) const;
};

// Verify a bundle's signature and contents. Throws StoreError(E_POLICY).
Policy verify_policy(const std::vector<uint8_t>& policy_cbor, const std::vector<uint8_t>& signature,
                     const std::vector<uint8_t>& pubkey);
// Decode a bundle file's bytes into (policy_cbor, signature). Throws StoreError(E_POLICY).
std::pair<std::vector<uint8_t>, std::vector<uint8_t>> split_bundle(const std::vector<uint8_t>& b);
std::vector<uint8_t> make_bundle(const std::vector<uint8_t>& policy_cbor,
                                 const std::vector<uint8_t>& signature);

}  // namespace oe::store
