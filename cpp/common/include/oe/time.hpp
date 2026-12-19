// OrbitEdge common: time helpers.
// Wall-clock time is for logs and timeouts only. Mission time comes from the FC
// time service (not implemented in M0) — never use wall time for mission logic.
#pragma once
#include <cstdint>
#include <ctime>

namespace oe {

// Nanoseconds since the Unix epoch (wall clock).
inline uint64_t wall_ns() {
  struct timespec ts {};
  clock_gettime(CLOCK_REALTIME, &ts);
  return static_cast<uint64_t>(ts.tv_sec) * 1'000'000'000ull +
         static_cast<uint64_t>(ts.tv_nsec);
}

// Monotonic nanoseconds (for intervals/timeouts).
inline uint64_t mono_ns() {
  struct timespec ts {};
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return static_cast<uint64_t>(ts.tv_sec) * 1'000'000'000ull +
         static_cast<uint64_t>(ts.tv_nsec);
}

}  // namespace oe
