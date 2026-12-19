// OrbitEdge common: structured JSON-line logging to stdout (BRIEF §13).
// One JSON object per line: ts_wall, ts_mission (may be null in M0), component,
// level, event, plus arbitrary fields.
#pragma once
#include <atomic>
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

  // Latest FC mission time (null until the FC time service has been heard). Thread-safe:
  // services log from worker threads too.
  void set_mission_time(std::optional<uint64_t> ns) {
    mission_ns_.store(ns ? *ns : 0, std::memory_order_relaxed);
  }

  void log(const char* level, const char* event,
           nlohmann::json fields = nlohmann::json::object()) const {
    nlohmann::json rec = std::move(fields);
    const uint64_t mt = mission_ns_.load(std::memory_order_relaxed);
    rec["ts_wall"] = wall_ns();
    rec["ts_mission"] = mt ? nlohmann::json(mt) : nlohmann::json(nullptr);
    rec["component"] = component_;
    rec["level"] = level;
    rec["event"] = event;
    // One fwrite per line (stdio locks per call), so lines from threads never interleave.
    const std::string line = rec.dump(-1, ' ', false, nlohmann::json::error_handler_t::replace) + "\n";
    std::fwrite(line.data(), 1, line.size(), stdout);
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
  std::atomic<uint64_t> mission_ns_{0};  // 0 = unknown
};

}  // namespace oe
