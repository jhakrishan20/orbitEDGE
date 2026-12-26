#include "oe/net.hpp"

#include <arpa/inet.h>
#include <fcntl.h>
#include <grp.h>
#include <sys/stat.h>
#include <netdb.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>
#include <stdexcept>

namespace oe {

std::pair<std::string, std::string> split_endpoint(const std::string& ep) {
  const auto pos = ep.rfind(':');
  if (pos == std::string::npos || pos == 0 || pos + 1 >= ep.size()) {
    throw std::runtime_error("endpoint must be host:port, got: " + ep);
  }
  return {ep.substr(0, pos), ep.substr(pos + 1)};
}

void set_nonblocking(int fd) {
  const int fl = ::fcntl(fd, F_GETFL, 0);
  ::fcntl(fd, F_SETFL, fl | O_NONBLOCK);
}

namespace {
struct AddrInfo {
  struct addrinfo* res = nullptr;
  ~AddrInfo() {
    if (res) freeaddrinfo(res);
  }
};

void resolve_udp(const std::string& endpoint, AddrInfo& ai, bool passive) {
  const auto [host, port] = split_endpoint(endpoint);
  struct addrinfo hints {};
  hints.ai_family = AF_INET;
  hints.ai_socktype = SOCK_DGRAM;
  if (passive) hints.ai_flags = AI_PASSIVE;
  if (getaddrinfo(host.c_str(), port.c_str(), &hints, &ai.res) != 0 || !ai.res) {
    throw std::runtime_error("cannot resolve " + endpoint);
  }
}

std::string sockaddr_to_endpoint(const struct sockaddr_in& sa) {
  char buf[INET_ADDRSTRLEN] = {0};
  ::inet_ntop(AF_INET, &sa.sin_addr, buf, sizeof(buf));
  return std::string(buf) + ":" + std::to_string(ntohs(sa.sin_port));
}
}  // namespace

int udp_bind(const std::string& endpoint) {
  AddrInfo ai;
  resolve_udp(endpoint, ai, true);
  const int fd = ::socket(AF_INET, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
  if (fd < 0) throw std::runtime_error("udp socket: " + std::string(std::strerror(errno)));
  // No SO_REUSEADDR: two UDP receivers sharing a port would split (or steal) datagrams.
  const int rcvbuf = 4 << 20;
  ::setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));
  if (::bind(fd, ai.res->ai_addr, ai.res->ai_addrlen) != 0) {
    const std::string err = std::strerror(errno);
    ::close(fd);
    throw std::runtime_error("udp bind " + endpoint + ": " + err);
  }
  return fd;
}

int udp_connect(const std::string& endpoint) {
  AddrInfo ai;
  resolve_udp(endpoint, ai, false);
  const int fd = ::socket(AF_INET, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
  if (fd < 0) throw std::runtime_error("udp socket: " + std::string(std::strerror(errno)));
  if (::connect(fd, ai.res->ai_addr, ai.res->ai_addrlen) != 0) {
    const std::string err = std::strerror(errno);
    ::close(fd);
    throw std::runtime_error("udp connect " + endpoint + ": " + err);
  }
  return fd;
}

uint16_t local_port(int fd) {
  struct sockaddr_in sa {};
  socklen_t len = sizeof(sa);
  ::getsockname(fd, reinterpret_cast<struct sockaddr*>(&sa), &len);
  return ntohs(sa.sin_port);
}

std::optional<UdpMsg> udp_recv_cbor(int fd) {
  std::vector<uint8_t> buf(65536);
  struct sockaddr_in from {};
  socklen_t flen = sizeof(from);
  const ssize_t n = ::recvfrom(fd, buf.data(), buf.size(), MSG_DONTWAIT,
                               reinterpret_cast<struct sockaddr*>(&from), &flen);
  if (n < 0) return std::nullopt;
  buf.resize(static_cast<size_t>(n));
  UdpMsg out;
  out.from = sockaddr_to_endpoint(from);
  try {
    out.msg = nlohmann::json::from_cbor(buf);
  } catch (const std::exception&) {
    out.msg = nlohmann::json{{"_malformed", true}};
  }
  if (!out.msg.is_object()) out.msg = nlohmann::json{{"_malformed", true}};
  return out;
}

bool udp_send_cbor(int fd, const nlohmann::json& msg) {
  const auto buf = nlohmann::json::to_cbor(msg);
  return ::send(fd, buf.data(), buf.size(), MSG_DONTWAIT) == static_cast<ssize_t>(buf.size());
}

bool udp_send_cbor_to(int fd, const std::string& endpoint, const nlohmann::json& msg) {
  AddrInfo ai;
  resolve_udp(endpoint, ai, false);
  const auto buf = nlohmann::json::to_cbor(msg);
  return ::sendto(fd, buf.data(), buf.size(), MSG_DONTWAIT, ai.res->ai_addr,
                  ai.res->ai_addrlen) == static_cast<ssize_t>(buf.size());
}

// --- UDS SOCK_SEQPACKET ---

namespace {
struct sockaddr_un make_un(const std::string& path) {
  struct sockaddr_un sa {};
  sa.sun_family = AF_UNIX;
  if (path.size() >= sizeof(sa.sun_path)) throw std::runtime_error("uds path too long: " + path);
  std::memcpy(sa.sun_path, path.c_str(), path.size() + 1);
  return sa;
}
}  // namespace

int uds_listen(const std::string& path, const std::string& group, unsigned mode) {
  const auto sa = make_un(path);
  ::unlink(path.c_str());
  const int fd = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
  if (fd < 0) throw std::runtime_error("uds socket: " + std::string(std::strerror(errno)));
  if (::bind(fd, reinterpret_cast<const struct sockaddr*>(&sa), sizeof(sa)) != 0 ||
      ::listen(fd, 16) != 0) {
    const std::string err = std::strerror(errno);
    ::close(fd);
    throw std::runtime_error("uds listen " + path + ": " + err);
  }
  if (!group.empty()) {
    const struct group* g = ::getgrnam(group.c_str());
    if (g == nullptr || ::chown(path.c_str(), static_cast<uid_t>(-1), g->gr_gid) != 0 ||
        ::chmod(path.c_str(), static_cast<mode_t>(mode)) != 0) {
      const std::string err = g == nullptr ? "no such group" : std::strerror(errno);
      ::close(fd);
      throw std::runtime_error("uds socket group " + group + " on " + path + ": " + err);
    }
  }
  return fd;
}

int uds_connect(const std::string& path) {
  const auto sa = make_un(path);
  const int fd = ::socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
  if (fd < 0) return -1;
  if (::connect(fd, reinterpret_cast<const struct sockaddr*>(&sa), sizeof(sa)) != 0) {
    ::close(fd);
    return -1;
  }
  set_nonblocking(fd);
  return fd;
}

int uds_accept(int listen_fd) {
  const int fd = ::accept4(listen_fd, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
  return fd;  // -1 with EAGAIN when nothing is pending
}

IoResult seq_send(int fd, const std::vector<uint8_t>& data, int pass_fd) {
  struct iovec iov {};
  iov.iov_base = const_cast<uint8_t*>(data.data());
  iov.iov_len = data.size();
  struct msghdr mh {};
  mh.msg_iov = &iov;
  mh.msg_iovlen = 1;
  alignas(struct cmsghdr) char cbuf[CMSG_SPACE(sizeof(int))];
  if (pass_fd >= 0) {
    std::memset(cbuf, 0, sizeof(cbuf));
    mh.msg_control = cbuf;
    mh.msg_controllen = sizeof(cbuf);
    struct cmsghdr* cm = CMSG_FIRSTHDR(&mh);
    cm->cmsg_level = SOL_SOCKET;
    cm->cmsg_type = SCM_RIGHTS;
    cm->cmsg_len = CMSG_LEN(sizeof(int));
    std::memcpy(CMSG_DATA(cm), &pass_fd, sizeof(int));
  }
  const ssize_t n = ::sendmsg(fd, &mh, MSG_DONTWAIT | MSG_NOSIGNAL);
  if (n == static_cast<ssize_t>(data.size())) return IoResult::kOk;
  if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) return IoResult::kAgain;
  if (n < 0 && (errno == EPIPE || errno == ECONNRESET)) return IoResult::kClosed;
  return IoResult::kError;
}

IoResult seq_recv(int fd, std::vector<uint8_t>& out, int* rx_fd) {
  out.resize(65536);
  struct iovec iov {};
  iov.iov_base = out.data();
  iov.iov_len = out.size();
  struct msghdr mh {};
  mh.msg_iov = &iov;
  mh.msg_iovlen = 1;
  alignas(struct cmsghdr) char cbuf[CMSG_SPACE(sizeof(int))];
  mh.msg_control = cbuf;
  mh.msg_controllen = sizeof(cbuf);
  if (rx_fd) *rx_fd = -1;
  const ssize_t n = ::recvmsg(fd, &mh, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
  if (n < 0) {
    if (errno == EAGAIN || errno == EWOULDBLOCK) return IoResult::kAgain;
    return (errno == ECONNRESET) ? IoResult::kClosed : IoResult::kError;
  }
  if (n == 0) return IoResult::kClosed;
  out.resize(static_cast<size_t>(n));
  for (struct cmsghdr* cm = CMSG_FIRSTHDR(&mh); cm; cm = CMSG_NXTHDR(&mh, cm)) {
    if (cm->cmsg_level == SOL_SOCKET && cm->cmsg_type == SCM_RIGHTS) {
      int got = -1;
      std::memcpy(&got, CMSG_DATA(cm), sizeof(int));
      if (rx_fd) {
        *rx_fd = got;
      } else {
        ::close(got);
      }
    }
  }
  return IoResult::kOk;
}

}  // namespace oe
