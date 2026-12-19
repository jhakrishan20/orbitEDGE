// OrbitEdge common: CRC32C (Castagnoli, poly 0x1EDC6F41 / reflected 0x82F63B78).
// Software slicing-by-8 (BRIEF §10.1), plus the ARMv8 CRC32 instructions under
// __ARM_FEATURE_CRC32 (the Jetson). A unit test compares hardware and software paths,
// and slicing-by-8 against the bytewise reference.
// Mirrored in py/orbitedge/contracts/crc32c.py.
#pragma once
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>

#if defined(__ARM_FEATURE_CRC32)
#include <arm_acle.h>
#endif

namespace oe {

namespace detail {
using Crc32cTables = std::array<std::array<uint32_t, 256>, 8>;

inline constexpr Crc32cTables make_crc32c_tables() {
  Crc32cTables t{};
  for (uint32_t i = 0; i < 256; ++i) {
    uint32_t c = i;
    for (int k = 0; k < 8; ++k) c = (c & 1u) ? (0x82F63B78u ^ (c >> 1)) : (c >> 1);
    t[0][i] = c;
  }
  for (uint32_t i = 0; i < 256; ++i) {
    for (size_t s = 1; s < 8; ++s) t[s][i] = (t[s - 1][i] >> 8) ^ t[0][t[s - 1][i] & 0xFFu];
  }
  return t;
}
inline constexpr Crc32cTables kCrc32cTables = make_crc32c_tables();
}  // namespace detail

// Bytewise reference implementation (kept for tests and tiny inputs).
inline uint32_t crc32c_bytewise(const void* data, size_t len, uint32_t crc = 0) {
  const auto* p = static_cast<const uint8_t*>(data);
  const auto& t0 = detail::kCrc32cTables[0];
  crc = ~crc;
  for (size_t i = 0; i < len; ++i) crc = (crc >> 8) ^ t0[(crc ^ p[i]) & 0xFFu];
  return ~crc;
}

// Slicing-by-8 software CRC32C (little-endian hosts: x86-64, aarch64).
inline uint32_t crc32c_sw(const void* data, size_t len, uint32_t crc = 0) {
  const auto* p = static_cast<const uint8_t*>(data);
  const auto& t = detail::kCrc32cTables;
  crc = ~crc;
  while (len >= 8) {
    uint32_t lo, hi;
    std::memcpy(&lo, p, 4);
    std::memcpy(&hi, p + 4, 4);
    lo ^= crc;
    crc = t[7][lo & 0xFFu] ^ t[6][(lo >> 8) & 0xFFu] ^ t[5][(lo >> 16) & 0xFFu] ^
          t[4][lo >> 24] ^ t[3][hi & 0xFFu] ^ t[2][(hi >> 8) & 0xFFu] ^
          t[1][(hi >> 16) & 0xFFu] ^ t[0][hi >> 24];
    p += 8;
    len -= 8;
  }
  while (len--) crc = (crc >> 8) ^ t[0][(crc ^ *p++) & 0xFFu];
  return ~crc;
}

#if defined(__ARM_FEATURE_CRC32)
inline uint32_t crc32c_hw(const void* data, size_t len, uint32_t crc = 0) {
  const auto* p = static_cast<const uint8_t*>(data);
  crc = ~crc;
  while (len >= 8) {
    uint64_t v;
    std::memcpy(&v, p, 8);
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
