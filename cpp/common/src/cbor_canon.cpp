#include "oe/cbor_canon.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <stdexcept>
#include <string>

namespace oe {

namespace {
using Buf = std::vector<uint8_t>;

void head(Buf& out, uint8_t major, uint64_t v) {
  const uint8_t m = static_cast<uint8_t>(major << 5);
  if (v < 24) {
    out.push_back(static_cast<uint8_t>(m | v));
  } else if (v <= 0xFF) {
    out.push_back(m | 24);
    out.push_back(static_cast<uint8_t>(v));
  } else if (v <= 0xFFFF) {
    out.push_back(m | 25);
    for (int s = 8; s >= 0; s -= 8) out.push_back(static_cast<uint8_t>(v >> s));
  } else if (v <= 0xFFFFFFFFull) {
    out.push_back(m | 26);
    for (int s = 24; s >= 0; s -= 8) out.push_back(static_cast<uint8_t>(v >> s));
  } else {
    out.push_back(m | 27);
    for (int s = 56; s >= 0; s -= 8) out.push_back(static_cast<uint8_t>(v >> s));
  }
}

// Exact float -> IEEE half, if representable.
bool to_half(float f, uint16_t& h) {
  const uint16_t sign = std::signbit(f) ? 0x8000 : 0;
  if (std::isinf(f)) {
    h = sign | 0x7C00;
    return true;
  }
  const double a = std::fabs(static_cast<double>(f));
  if (a == 0.0) {
    h = sign;
    return true;
  }
  int e = 0;
  std::frexp(a, &e);  // a = m * 2^e, m in [0.5, 1)
  const int E = e - 1;
  if (E >= -14 && E <= 15) {
    const double mant = (a / std::ldexp(1.0, E) - 1.0) * 1024.0;
    if (mant != std::floor(mant)) return false;
    h = static_cast<uint16_t>(sign | ((E + 15) << 10) | static_cast<uint16_t>(mant));
    return true;
  }
  if (E < -14) {
    const double mant = a / std::ldexp(1.0, -24);
    if (mant != std::floor(mant) || mant >= 1024.0) return false;
    h = static_cast<uint16_t>(sign | static_cast<uint16_t>(mant));
    return true;
  }
  return false;
}

void enc_float(Buf& out, double d) {
  if (std::isnan(d)) {
    out.insert(out.end(), {0xF9, 0x7E, 0x00});
    return;
  }
  const float f = static_cast<float>(d);
  if (static_cast<double>(f) == d) {
    uint16_t h = 0;
    if (to_half(f, h)) {
      out.push_back(0xF9);
      out.push_back(static_cast<uint8_t>(h >> 8));
      out.push_back(static_cast<uint8_t>(h));
      return;
    }
    uint32_t u;
    std::memcpy(&u, &f, 4);
    out.push_back(0xFA);
    for (int s = 24; s >= 0; s -= 8) out.push_back(static_cast<uint8_t>(u >> s));
    return;
  }
  uint64_t u;
  std::memcpy(&u, &d, 8);
  out.push_back(0xFB);
  for (int s = 56; s >= 0; s -= 8) out.push_back(static_cast<uint8_t>(u >> s));
}

void enc(Buf& out, const nlohmann::json& j) {
  using V = nlohmann::json::value_t;
  switch (j.type()) {
    case V::null:
      out.push_back(0xF6);
      break;
    case V::boolean:
      out.push_back(j.get<bool>() ? 0xF5 : 0xF4);
      break;
    case V::number_unsigned:
      head(out, 0, j.get<uint64_t>());
      break;
    case V::number_integer: {
      const auto v = j.get<int64_t>();
      if (v >= 0) {
        head(out, 0, static_cast<uint64_t>(v));
      } else {
        head(out, 1, static_cast<uint64_t>(-1 - v));
      }
      break;
    }
    case V::number_float:
      enc_float(out, j.get<double>());
      break;
    case V::string: {
      const auto& s = j.get_ref<const std::string&>();
      head(out, 3, s.size());
      out.insert(out.end(), s.begin(), s.end());
      break;
    }
    case V::binary: {
      const auto& b = j.get_binary();
      head(out, 2, b.size());
      out.insert(out.end(), b.begin(), b.end());
      break;
    }
    case V::array:
      head(out, 4, j.size());
      for (const auto& e : j) enc(out, e);
      break;
    case V::object: {
      std::vector<std::pair<Buf, const nlohmann::json*>> items;
      items.reserve(j.size());
      for (auto it = j.begin(); it != j.end(); ++it) {
        Buf k;
        head(k, 3, it.key().size());
        k.insert(k.end(), it.key().begin(), it.key().end());
        items.emplace_back(std::move(k), &it.value());
      }
      std::sort(items.begin(), items.end(), [](const auto& a, const auto& b) {
        if (a.first.size() != b.first.size()) return a.first.size() < b.first.size();
        return a.first < b.first;
      });
      head(out, 5, items.size());
      for (const auto& [k, v] : items) {
        out.insert(out.end(), k.begin(), k.end());
        enc(out, *v);
      }
      break;
    }
    default:
      throw std::runtime_error("cbor_canonical: unsupported json type");
  }
}
}  // namespace

std::vector<uint8_t> cbor_canonical(const nlohmann::json& j) {
  Buf out;
  enc(out, j);
  return out;
}

}  // namespace oe
