// OrbitEdge common: housekeeping (HK) emitter (BRIEF §6.12).
// Sends one CBOR map per HK frame over UDP to the FC HK sink. The CBOR schema
// matches the Python emitter (py/orbitedge/common/hk.py) so either side can decode.
#pragma once
#include <cstdint>
#include <optional>
#include <string>

#include <nlohmann/json.hpp>

namespace oe {

// HK CBOR map keys: component, pid, mode, heartbeat, ts_wall_ns, ts_mission_ns, fields.
class HkEmitter {
 public:
  // endpoint is "host:port" (e.g. "127.0.0.1:52001"). Throws std::runtime_error on bad addr.
  HkEmitter(std::string component, const std::string& endpoint);
  ~HkEmitter();

  HkEmitter(const HkEmitter&) = delete;
  HkEmitter& operator=(const HkEmitter&) = delete;

  // Returns true if the datagram was sent. Non-blocking; a failed send is counted
  // and reported by the caller's logger, never silently swallowed.
  bool send(const std::string& mode, uint64_t heartbeat,
            std::optional<uint64_t> ts_mission_ns = std::nullopt,
            const nlohmann::json& fields = nlohmann::json::object());

 private:
  std::string component_;
  int fd_ = -1;
};

}  // namespace oe
