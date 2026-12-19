#include "oe/crypto.hpp"

#include <fcntl.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>
#include <fstream>
#include <stdexcept>

namespace oe {

void crypto_init() {
  if (sodium_init() < 0) throw std::runtime_error("libsodium init failed");
}

Sha256Digest sha256(const void* p, size_t n) {
  Sha256 h;
  h.update(p, n);
  return h.final();
}

std::string to_hex(const uint8_t* p, size_t n) {
  static const char* k = "0123456789abcdef";
  std::string s(n * 2, '0');
  for (size_t i = 0; i < n; ++i) {
    s[2 * i] = k[p[i] >> 4];
    s[2 * i + 1] = k[p[i] & 0xF];
  }
  return s;
}

namespace {
void write_private(const std::string& path, const uint8_t* p, size_t n, mode_t mode) {
  const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL, mode);
  if (fd < 0) throw std::runtime_error("cannot create " + path + ": " + std::strerror(errno));
  const bool ok = ::write(fd, p, n) == static_cast<ssize_t>(n) && ::fsync(fd) == 0;
  ::close(fd);
  if (!ok) throw std::runtime_error("cannot write " + path);
}
}  // namespace

SigningKey SigningKey::load(const std::string& seed_path, bool allow_create, bool* created) {
  crypto_init();
  std::array<uint8_t, crypto_sign_SEEDBYTES> seed{};
  std::ifstream f(seed_path, std::ios::binary);
  if (created) *created = false;
  if (f) {
    f.read(reinterpret_cast<char*>(seed.data()), seed.size());
    if (f.gcount() != static_cast<std::streamsize>(seed.size())) {
      throw std::runtime_error("signing key " + seed_path + " is not a 32-byte seed");
    }
  } else if (allow_create) {
    randombytes_buf(seed.data(), seed.size());
    write_private(seed_path, seed.data(), seed.size(), 0600);
    if (created) *created = true;
  } else {
    throw std::runtime_error("signing key " + seed_path + " not found");
  }
  SigningKey k;
  crypto_sign_seed_keypair(k.pk.data(), k.sk.data(), seed.data());
  sodium_memzero(seed.data(), seed.size());
  if (created && *created) write_private(seed_path + ".pub", k.pk.data(), k.pk.size(), 0644);
  return k;
}

std::array<uint8_t, crypto_sign_BYTES> SigningKey::sign(const std::vector<uint8_t>& msg) const {
  std::array<uint8_t, crypto_sign_BYTES> sig{};
  crypto_sign_detached(sig.data(), nullptr, msg.data(), msg.size(), sk.data());
  return sig;
}

bool ed25519_verify(const uint8_t* pk, const std::vector<uint8_t>& msg, const uint8_t* sig) {
  return crypto_sign_verify_detached(sig, msg.data(), msg.size(), pk) == 0;
}

}  // namespace oe
