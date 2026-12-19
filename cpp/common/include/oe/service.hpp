// OrbitEdge common: service base loop.
// Installs SIGTERM/SIGINT handlers, then loops: on_poll() does the service's work in
// short slices (it must return within the given budget), and once per HK period the
// loop calls on_tick() and sends an HK frame with hk_fields(). Exits cleanly (code 0).
#pragma once
#include <cstdint>
#include <memory>
#include <optional>
#include <string>

#include <nlohmann/json.hpp>

#include "oe/hk.hpp"
#include "oe/log.hpp"

namespace oe {

// True once SIGTERM/SIGINT arrived (safe to read from any thread).
bool stop_requested();
// Sleep up to `ms`; returns early (true) if a stop was requested.
bool interruptible_sleep_ms(long ms);

class Service {
 public:
  explicit Service(std::string component);
  virtual ~Service() = default;

  // Runs the loop until a stop signal arrives. Returns process exit code.
  int run();

 protected:
  virtual void on_start() {}
  // Do work for at most `budget_ms`. Default: sleep (an idle heartbeating service).
  virtual void on_poll(long budget_ms) { interruptible_sleep_ms(budget_ms); }
  virtual void on_tick(uint64_t /*heartbeat*/) {}
  virtual void on_stop() {}
  virtual nlohmann::json hk_fields() { return nlohmann::json::object(); }
  virtual std::optional<uint64_t> mission_time_ns() { return std::nullopt; }

  Logger log_;
  std::string component_;
  std::string mode_ = "IDLE";

 private:
  std::unique_ptr<HkEmitter> hk_;
};

}  // namespace oe
