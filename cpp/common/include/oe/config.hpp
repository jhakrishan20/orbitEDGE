// OrbitEdge common: tiny env-based config helpers.
// M0 C++ services are configured by the supervisor via environment variables
// (OE_COMPONENT, OE_HK_ADDR, ...). Full YAML config lives on the Python side.
#pragma once
#include <cstdlib>
#include <string>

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

}  // namespace oe
