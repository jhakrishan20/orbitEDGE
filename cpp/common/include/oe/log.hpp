// OrbitEdge common: structured JSON-line logging to stdout (BRIEF §13).
// One JSON object per line: ts_wall, ts_mission (may be null in M0), component,
// level, event, plus arbitrary fields.
#pragma once
#include <cstdint>
#include <cstdio>
#include <optional>
#include <string>

#include <nlohmann/json.hpp>

#include "oe/time.hpp"

namespace oe {

class Logger {
 public:
  explicit Logger(std::string component) : component_(std::move(component)) {}

  // Set once the FC time service is available (M2+). Null until then.
  void set_mission_time(std::optional<uint64_t> ns) { mission_ns_ = ns; }

  void log(const char* level, const char* event,
           nlohmann::json fields = nlohmann::json::object()) const {
    nlohmann::json rec = std::move(fields);
    rec["ts_wall"] = wall_ns();
    rec["ts_mission"] = mission_ns_ ? nlohmann::json(*mission_ns_) : nlohmann::json(nullptr);
    rec["component"] = component_;
    rec["level"] = level;
    rec["event"] = event;
    const std::string line = rec.dump();
    std::fwrite(line.data(), 1, line.size(), stdout);
    std::fputc('\n', stdout);
    std::fflush(stdout);
  }

  void info(const char* event, nlohmann::json f = nlohmann::json::object()) const {
    log("info", event, std::move(f));
  }
  void warn(const char* event, nlohmann::json f = nlohmann::json::object()) const {
    log("warn", event, std::move(f));
  }
  void error(const char* event, nlohmann::json f = nlohmann::json::object()) const {
    log("error", event, std::move(f));
  }

  const std::string& component() const { return component_; }

 private:
  std::string component_;
  std::optional<uint64_t> mission_ns_;
};

}  // namespace oe
