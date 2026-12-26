// OrbitEdge common: small socket helpers.
//   UDP (FC ICD, sim control): bind a receiver, send CBOR datagrams.
//   UDS SOCK_SEQPACKET (store API, adapter subscribers): one CBOR message per packet,
//   optional fd passing with SCM_RIGHTS. All calls are non-blocking.
#pragma once
#include <sys/types.h>

#include <cstdint>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

namespace oe {

std::pair<std::string, std::string> split_endpoint(const std::string& ep);

// --- UDP ---
// Bind a non-blocking UDP socket to "host:port" (port 0 = ephemeral). Throws on error.
int udp_bind(const std::string& endpoint);
// Non-blocking UDP socket connected to "host:port". Throws on error.
int udp_connect(const std::string& endpoint);
// Local port of a bound socket.
uint16_t local_port(int fd);
// Receive one datagram as CBOR. nullopt if none pending; a malformed datagram is
// returned as a json object {"_malformed": true}.
struct UdpMsg {
  nlohmann::json msg;
  std::string from;  // "host:port" of the sender (for replies)
};
std::optional<UdpMsg> udp_recv_cbor(int fd);
bool udp_send_cbor(int fd, const nlohmann::json& msg);
bool udp_send_cbor_to(int fd, const std::string& endpoint, const nlohmann::json& msg);

// --- UDS SOCK_SEQPACKET ---
// Unlinks a stale path; non-blocking listener. With `group` set (Jetson: one unix group per
// store role, BRIEF §6.4), the socket file gets that group and `mode` (connect needs write).
int uds_listen(const std::string& path, const std::string& group = "", unsigned mode = 0660);
int uds_connect(const std::string& path);  // -1 if nobody is listening (yet)
int uds_accept(int listen_fd);             // -1 if no pending connection

enum class IoResult { kOk, kAgain, kClosed, kError };
// Send one packet (CBOR bytes), optionally passing `pass_fd`. Never blocks.
IoResult seq_send(int fd, const std::vector<uint8_t>& data, int pass_fd = -1);
// Receive one packet; `rx_fd` (if non-null) gets a passed fd or -1. Never blocks.
IoResult seq_recv(int fd, std::vector<uint8_t>& out, int* rx_fd = nullptr);

void set_nonblocking(int fd);

}  // namespace oe
