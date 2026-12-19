// OrbitEdge common: service base loop.
// An M0 service: parse env config, install SIGTERM/SIGINT handlers, then emit an
// HK heartbeat once per second until asked to stop, and exit cleanly (code 0).
// Subclasses override on_start/on_tick/on_stop for real work in later milestones.
#pragma once
#include <cstdint>
#include <memory>
#include <string>

#include "oe/hk.hpp"
#include "oe/log.hpp"

namespace oe {

class Service {
 public:
  explicit Service(std::string component);
  virtual ~Service() = default;

  // Runs the loop until a stop signal arrives. Returns process exit code.
  int run();

 protected:
  virtual void on_start() {}
  virtual void on_tick(uint64_t /*heartbeat*/) {}
  virtual void on_stop() {}

  Logger log_;
  std::string component_;
  std::string mode_ = "IDLE";

 private:
  std::unique_ptr<HkEmitter> hk_;
};

}  // namespace oe
