// OrbitEdge common: service configuration.
//
// The supervisor loads config/services/common.yaml + config/services/<name>.yaml, applies
// the profile overlay (dev/jetson), and hands the merged result to each C++ service as
// JSON in OE_CONFIG_JSON. Values live in config (BRIEF §4.7); code holds no defaults for
// mission values — a missing required key is a startup error.
#pragma once
#include <cstdlib>
#include <stdexcept>
#include <string>

#include <nlohmann/json.hpp>

namespace oe {

inline std::string env_str(const char* key, const std::string& dflt) {
  const char* v = std::getenv(key);
  return (v && *v) ? std::string(v) : dflt;
}

inline long env_long(const char* key, long dflt) {
  const char* v = std::getenv(key);
  if (!v || !*v) return dflt;
  char* end = nullptr;
  long out = std::strtol(v, &end, 10);
  return (end && *end == '\0') ? out : dflt;
}

// Parse OE_CONFIG_JSON. Throws std::runtime_error if missing or malformed.
inline nlohmann::json load_config_json() {
  const char* v = std::getenv("OE_CONFIG_JSON");
  if (!v || !*v) throw std::runtime_error("OE_CONFIG_JSON not set (launch via oe-supervisor)");
  try {
    return nlohmann::json::parse(v);
  } catch (const std::exception& e) {
    throw std::runtime_error(std::string("OE_CONFIG_JSON is not valid JSON: ") + e.what());
  }
}

// Required value at a JSON pointer such as "/rings/sar0/slot_count".
template <class T>
T cfg_req(const nlohmann::json& cfg, const std::string& ptr) {
  const nlohmann::json::json_pointer p(ptr);
  if (!cfg.contains(p)) throw std::runtime_error("config: missing required key " + ptr);
  try {
    return cfg.at(p).get<T>();
  } catch (const std::exception& e) {
    throw std::runtime_error("config: bad value at " + ptr + ": " + e.what());
  }
}

// Optional value (tooling/test knobs only — mission values use cfg_req).
template <class T>
T cfg_opt(const nlohmann::json& cfg, const std::string& ptr, T dflt) {
  const nlohmann::json::json_pointer p(ptr);
  return cfg.contains(p) ? cfg.at(p).get<T>() : dflt;
}

}  // namespace oe
