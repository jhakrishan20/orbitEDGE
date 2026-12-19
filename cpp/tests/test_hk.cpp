// Unit test: the C++ HK emitter sends a well-formed CBOR frame that decodes to the
// agreed schema. Binds a real UDP socket and receives the datagram the emitter sends.
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <nlohmann/json.hpp>

#include "oe/hk.hpp"

namespace {

// Bind a UDP socket to an ephemeral port on loopback; return {fd, port}.
std::pair<int, uint16_t> bind_udp_loopback() {
  int fd = ::socket(AF_INET, SOCK_DGRAM, 0);
  EXPECT_GE(fd, 0);
  struct sockaddr_in addr {};
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = 0;  // let the kernel pick
  EXPECT_EQ(::bind(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)), 0);
  socklen_t len = sizeof(addr);
  EXPECT_EQ(::getsockname(fd, reinterpret_cast<struct sockaddr*>(&addr), &len), 0);
  return {fd, ntohs(addr.sin_port)};
}

}  // namespace

TEST(HkEmitter, SendsDecodableCborFrame) {
  auto [rx_fd, port] = bind_udp_loopback();
  const std::string endpoint = "127.0.0.1:" + std::to_string(port);

  oe::HkEmitter hk("oe-test", endpoint);
  nlohmann::json fields = {{"queue_depth", 3}};
  ASSERT_TRUE(hk.send("IMAGING", 42, /*ts_mission_ns=*/123456789ull, fields));

  std::vector<uint8_t> buf(4096);
  const ssize_t n = ::recv(rx_fd, buf.data(), buf.size(), 0);
  ASSERT_GT(n, 0);
  buf.resize(static_cast<size_t>(n));

  const nlohmann::json msg = nlohmann::json::from_cbor(buf);
  EXPECT_EQ(msg.at("component"), "oe-test");
  EXPECT_EQ(msg.at("mode"), "IMAGING");
  EXPECT_EQ(msg.at("heartbeat"), 42);
  EXPECT_EQ(msg.at("ts_mission_ns"), 123456789ull);
  EXPECT_TRUE(msg.at("ts_wall_ns").is_number_unsigned());
  EXPECT_EQ(msg.at("fields").at("queue_depth"), 3);
  EXPECT_TRUE(msg.at("pid").is_number());

  ::close(rx_fd);
}

TEST(HkEmitter, RejectsBadEndpoint) {
  EXPECT_THROW({ oe::HkEmitter hk("oe-test", "no-colon-here"); }, std::runtime_error);
}
