// OrbitEdge common: canonical CBOR encoding (RFC 7049 §3.9), byte-identical to Python's
// `cbor2.dumps(x, canonical=True)` — the form manifests are signed over (BRIEF §6.5).
//   * integers, lengths: shortest form;
//   * map keys sorted by encoded length, then bytewise (length-first);
//   * floats: the smallest of float16/float32/float64 that is exact (NaN -> f97e00);
//   * definite lengths only. nlohmann::json binary values encode as byte strings.
// (nlohmann's own to_cbor sorts keys alphabetically, so it cannot be used for signing.)
#pragma once
#include <cstdint>
#include <vector>

#include <nlohmann/json.hpp>

namespace oe {

std::vector<uint8_t> cbor_canonical(const nlohmann::json& j);

}  // namespace oe
