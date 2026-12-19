#include "oe/hk.hpp"

#include <arpa/inet.h>
#include <netdb.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cstring>
#include <stdexcept>
#include <vector>

#include "oe/time.hpp"

namespace oe {

namespace {
// Split "host:port" into components. Rightmost ':' is the port separator.
std::pair<std::string, std::string> split_endpoint(const std::string& ep) {
  const auto pos = ep.rfind(':');
  if (pos == std::string::npos || pos == 0 || pos + 1 >= ep.size()) {
    throw std::runtime_error("Hk endpoint must be host:port, got: " + ep);
  }
  return {ep.substr(0, pos), ep.substr(pos + 1)};
}
}  // namespace

HkEmitter::HkEmitter(std::string component, const std::string& endpoint)
    : component_(std::move(component)) {
  const auto [host, port] = split_endpoint(endpoint);

  struct addrinfo hints {};
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_DGRAM;
  struct addrinfo* res = nullptr;
  if (getaddrinfo(host.c_str(), port.c_str(), &hints, &res) != 0 || res == nullptr) {
    throw std::runtime_error("Hk: cannot resolve " + endpoint);
  }

  int fd = -1;
  for (struct addrinfo* ai = res; ai; ai = ai->ai_next) {
    fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
    if (fd < 0) continue;
    if (::connect(fd, ai->ai_addr, ai->ai_addrlen) == 0) break;  // UDP connect: sets default peer
    ::close(fd);
    fd = -1;
  }
  freeaddrinfo(res);
  if (fd < 0) throw std::runtime_error("Hk: cannot create/connect socket for " + endpoint);
  fd_ = fd;
}

HkEmitter::~HkEmitter() {
  if (fd_ >= 0) ::close(fd_);
}

bool HkEmitter::send(const std::string& mode, uint64_t heartbeat,
                     std::optional<uint64_t> ts_mission_ns, const nlohmann::json& fields) {
  nlohmann::json msg;
  msg["component"] = component_;
  msg["pid"] = static_cast<int64_t>(::getpid());
  msg["mode"] = mode;
  msg["heartbeat"] = heartbeat;
  msg["ts_wall_ns"] = wall_ns();
  msg["ts_mission_ns"] = ts_mission_ns ? nlohmann::json(*ts_mission_ns) : nlohmann::json(nullptr);
  msg["fields"] = fields;

  const std::vector<uint8_t> buf = nlohmann::json::to_cbor(msg);
  const ssize_t n = ::send(fd_, buf.data(), buf.size(), MSG_DONTWAIT);
  return n == static_cast<ssize_t>(buf.size());
}

}  // namespace oe
