#include "oe/fc.hpp"

#include <cmath>

namespace oe {

namespace {
// Only intervals at least this long update the rate estimate (the FC sends an extra TIME
// immediately on a rate change; two TIMEs microseconds apart carry no rate information).
constexpr uint64_t kMinRateIntervalNs = 200'000'000;
}  // namespace

void TimeModel::on_time(const nlohmann::json& msg, uint64_t mono) {
  const auto m = msg.at("mission_time_ns").get<uint64_t>();
  if (msg.contains("rate")) {
    rate = msg.at("rate").get<double>();  // CR-3: the FC states its clock rate
  } else if (valid && mono > mono_at_rx + kMinRateIntervalNs && m >= mission_at_rx) {
    rate = static_cast<double>(m - mission_at_rx) / static_cast<double>(mono - mono_at_rx);
  }
  mission_at_rx = m;
  mono_at_rx = mono;
  time_base_version = msg.at("time_base_version").get<uint64_t>();
  fpga_offset_ns = msg.at("fpga_offset_ns").get<int64_t>();
  fpga_drift_ppm = msg.at("fpga_drift_ppm").get<double>();
  valid = true;
}

uint64_t TimeModel::mission_now(uint64_t mono) const {
  if (!valid) return 0;
  const double dt = static_cast<double>(mono - mono_at_rx) * rate;
  return mission_at_rx + static_cast<uint64_t>(dt);
}

uint64_t TimeModel::fpga_from_mission(uint64_t mission_ns) const {
  const long double el = static_cast<long double>(static_cast<int64_t>(mission_ns - epoch_ns));
  const long double scaled = el * (1.0L + static_cast<long double>(fpga_drift_ppm) * 1e-6L);
  return static_cast<uint64_t>(static_cast<int64_t>(std::llround(scaled)) + fpga_offset_ns);
}

uint64_t TimeModel::mission_from_fpga(uint64_t fpga_ns) const {
  const long double raw = static_cast<long double>(static_cast<int64_t>(fpga_ns) - fpga_offset_ns);
  const long double el = raw / (1.0L + static_cast<long double>(fpga_drift_ppm) * 1e-6L);
  return epoch_ns + static_cast<uint64_t>(std::llround(el));
}

std::optional<AcqCmd> AcqCmd::from_json(const nlohmann::json& msg) {
  try {
    AcqCmd c;
    c.acq_id = msg.at("acq_id").get<uint64_t>();
    c.mode = msg.at("mode").get<std::string>();
    c.scene = msg.at("scene").get<std::string>();
    c.start_ns = msg.at("start_ns").get<uint64_t>();
    c.end_ns = msg.at("end_ns").get<uint64_t>();
    if (c.end_ns <= c.start_ns) return std::nullopt;
    return c;
  } catch (const std::exception&) {
    return std::nullopt;
  }
}

}  // namespace oe
