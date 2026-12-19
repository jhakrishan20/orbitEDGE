// OrbitEdge common: SHA-256 and Ed25519 via libsodium (BRIEF §10.1).
#pragma once
#include <array>
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include <sodium.h>

namespace oe {

using Sha256Digest = std::array<uint8_t, 32>;

void crypto_init();  // sodium_init(); throws on failure. Safe to call repeatedly.

class Sha256 {
 public:
  Sha256() { crypto_hash_sha256_init(&st_); }
  void update(const void* p, size_t n) {
    crypto_hash_sha256_update(&st_, static_cast<const unsigned char*>(p), n);
  }
  Sha256Digest final() {
    Sha256Digest d{};
    crypto_hash_sha256_final(&st_, d.data());
    return d;
  }

 private:
  crypto_hash_sha256_state st_{};
};

Sha256Digest sha256(const void* p, size_t n);
std::string to_hex(const uint8_t* p, size_t n);
inline std::string to_hex(const Sha256Digest& d) { return to_hex(d.data(), d.size()); }

// Ed25519 key pair derived from a 32-byte seed file (raw bytes); the public key is
// written alongside as <path>.pub (raw 32 bytes). Python: nacl.signing.SigningKey(seed).
struct SigningKey {
  std::array<uint8_t, crypto_sign_PUBLICKEYBYTES> pk{};
  std::array<uint8_t, crypto_sign_SECRETKEYBYTES> sk{};

  // Load the seed; if missing and allow_create, generate one (dev only) and write both.
  static SigningKey load(const std::string& seed_path, bool allow_create, bool* created = nullptr);
  std::array<uint8_t, crypto_sign_BYTES> sign(const std::vector<uint8_t>& msg) const;
};

bool ed25519_verify(const uint8_t* pk, const std::vector<uint8_t>& msg, const uint8_t* sig);

}  // namespace oe
