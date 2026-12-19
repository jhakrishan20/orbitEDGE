// OrbitEdge common: CRC32C (Castagnoli, poly 0x1EDC6F41 / reflected 0x82F63B78).
// Software table-based implementation (correct on all targets). On ARMv8 with the
// CRC32 extension a hardware path is used and is validated against the software path
// by a unit test (BRIEF §10.1). Slicing-by-8 is a throughput optimisation deferred to
// when the store/adapters need it (M2/M3); correctness here is table-driven.
// Mirrored in py/orbitedge/contracts/crc32c.py.
#pragma once
#include <array>
#include <cstddef>
#include <cstdint>

#if defined(__ARM_FEATURE_CRC32)
#include <arm_acle.h>
#endif

namespace oe {

namespace detail {
inline constexpr std::array<uint32_t, 256> make_crc32c_table() {
  std::array<uint32_t, 256> t{};
  for (uint32_t i = 0; i < 256; ++i) {
    uint32_t c = i;
    for (int k = 0; k < 8; ++k) {
      c = (c & 1u) ? (0x82F63B78u ^ (c >> 1)) : (c >> 1);
    }
    t[i] = c;
  }
  return t;
}
inline constexpr std::array<uint32_t, 256> kCrc32cTable = make_crc32c_table();
}  // namespace detail

// Software CRC32C over [data, data+len), continuable via `crc` (pass 0 to start).
inline uint32_t crc32c_sw(const void* data, size_t len, uint32_t crc = 0) {
  const auto* p = static_cast<const uint8_t*>(data);
  crc = ~crc;
  for (size_t i = 0; i < len; ++i) {
    crc = (crc >> 8) ^ detail::kCrc32cTable[(crc ^ p[i]) & 0xFFu];
  }
  return ~crc;
}

#if defined(__ARM_FEATURE_CRC32)
inline uint32_t crc32c_hw(const void* data, size_t len, uint32_t crc = 0) {
  const auto* p = static_cast<const uint8_t*>(data);
  crc = ~crc;
  while (len >= 8) {
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    crc = __crc32cd(crc, v);
    p += 8;
    len -= 8;
  }
  while (len--) crc = __crc32cb(crc, *p++);
  return ~crc;
}
inline uint32_t crc32c(const void* data, size_t len, uint32_t crc = 0) {
  return crc32c_hw(data, len, crc);
}
inline constexpr bool kCrc32cHardware = true;
#else
inline uint32_t crc32c(const void* data, size_t len, uint32_t crc = 0) {
  return crc32c_sw(data, len, crc);
}
inline constexpr bool kCrc32cHardware = false;
#endif

}  // namespace oe
