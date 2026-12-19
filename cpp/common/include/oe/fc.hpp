// OrbitEdge common: flight-computer ICD client (BRIEF §6.11) — time service + ACQ_CMD.
//
// Messages are CBOR maps keyed by "t" (TIME, ACQ_CMD, ...) arriving over UDP.
//
// FPGA time model (sim): the FPGA runs a free 64-bit ns counter that reads `offset` at
// the mission epoch and drifts by `drift_ppm`:
//     fpga_ns    = round((mission_ns - epoch) * (1 + drift_ppm*1e-6)) + offset_ns
//     mission_ns = epoch + round((fpga_ns - offset_ns) / (1 + drift_ppm*1e-6))
// TIME carries the FC's current estimate of offset/drift and its time_base_version.
//
// Mission time is the FC's clock. Between TIME messages a client extrapolates at the
// `rate` the TIME states (CR-3; older senders: the rate observed between the last two
// TIMEs). The FC runs at time_accel outside acquisitions and at 1x during them
// (BRIEF §3.3). Mission logic that needs exact times
// uses the tags carried in messages and blocks, not this extrapolation.
#pragma once
#include <cstdint>
#include <optional>
#include <string>

#include <nlohmann/json.hpp>

namespace oe {

struct TimeModel {
  uint64_t epoch_ns = 0;
  bool valid = false;
  uint64_t mission_at_rx = 0;  // mission_time_ns of the last TIME
  uint64_t mono_at_rx = 0;     // local monotonic ns when it arrived
  double rate = 1.0;           // mission ns per monotonic ns (estimated)
  uint64_t time_base_version = 0;
  int64_t fpga_offset_ns = 0;
  double fpga_drift_ppm = 0.0;

  // Apply a TIME message received at local monotonic time `mono`.
  void on_time(const nlohmann::json& msg, uint64_t mono);
  // ICD guarantee: from ACQ_CMD until the end of its window the FC runs at 1x.
  void on_acq_cmd() { rate = 1.0; }
  uint64_t mission_now(uint64_t mono) const;
  uint64_t fpga_from_mission(uint64_t mission_ns) const;
  uint64_t mission_from_fpga(uint64_t fpga_ns) const;
};

struct AcqCmd {
  uint64_t acq_id = 0;
  std::string mode;   // "SAR" | "MSI"
  std::string scene;  // scene name (sim: scenes/<scene>.oescene)
  uint64_t start_ns = 0;
  uint64_t end_ns = 0;
  static std::optional<AcqCmd> from_json(const nlohmann::json& msg);
};

}  // namespace oe
