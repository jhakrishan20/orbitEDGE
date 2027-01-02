// oe-stored — the product store: the only writer of the store directory (BRIEF §4, §6.4–6.6).
//
// Startup: boot recovery (store.cpp, §6.6 order) completes BEFORE any API socket exists,
// then one UDS SOCK_SEQPACKET listener per role: run_dir/stored-<role>.sock. Requests are
// CBOR maps {op, req_id, ...}; responses {req_id, ok, err?, ...}; events {event, ...}.
// One thread: every store mutation happens in on_poll, in arrival order.
//
// TODO(production): authenticate roles with SO_PEERCRED + unix groups; in the MVP the
// socket a client connects to decides its role (filesystem permissions in M8).
#include <fcntl.h>
#include <poll.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <cstring>
#include <deque>
#include <filesystem>
#include <map>
#include <memory>
#include <set>
#include <string>
#include <vector>

#include "oe/api_ops.h"
#include "oe/config.hpp"
#include "oe/fc.hpp"
#include "oe/net.hpp"
#include "oe/service.hpp"
#include "oe/stored/store.hpp"
#include "oe/time.hpp"

using nlohmann::json;
using oe::store::Store;
using oe::store::StoreError;

namespace {

const std::vector<std::string> kRoles = {"adapter",    "plugin",     "pipeline",  "downlink",
                                         "ground_cmd", "supervisor", "console_ro"};

// Which roles may call which op (BRIEF §6.4 table). Absent = every role.
const std::map<std::string, std::set<std::string>> kOpRoles = {
    {"open_segment", {"adapter"}},
    {"append_frame", {"adapter"}},
    {"seal_segment", {"adapter"}},
    {"begin_product", {"plugin", "pipeline"}},
    {"commit", {"plugin", "pipeline"}},
    {"abort", {"plugin", "pipeline"}},
    {"put_ancillary", {"supervisor"}},
    {"set_state", {"downlink", "ground_cmd"}},
    {"set_priority", {"pipeline", "ground_cmd"}},
    {"tag_acquisition", {"pipeline"}},
    {"pin", {"ground_cmd"}},
    {"unpin", {"ground_cmd"}},
    {"delete", {"ground_cmd"}},
    {"apply_policy", {"ground_cmd", "supervisor"}},
};
const std::set<std::string> kTopics = {"committed", "quarantined", "state_changed", "pressure"};

// The peer closed its end (only buffered messages are left to read).
bool peer_gone(int fd) {
  struct pollfd p {fd, POLLRDHUP, 0};
  return ::poll(&p, 1, 0) > 0 && (p.revents & (POLLHUP | POLLRDHUP)) != 0;
}

struct RingMap {
  void* addr = MAP_FAILED;
  size_t size = 0;
  RingMap(int fd) {
    struct stat st {};
    if (::fstat(fd, &st) != 0 || st.st_size <= 0) throw StoreError("E_INTERNAL", "ring fd stat");
    size = static_cast<size_t>(st.st_size);
    addr = ::mmap(nullptr, size, PROT_READ, MAP_SHARED, fd, 0);
    if (addr == MAP_FAILED) throw StoreError("E_INTERNAL", "ring mmap failed");
  }
  ~RingMap() {
    if (addr != MAP_FAILED) ::munmap(addr, size);
  }
  RingMap(const RingMap&) = delete;
  RingMap& operator=(const RingMap&) = delete;
};

struct Conn {
  int fd = -1;
  std::string role;
  std::set<std::string> topics;
  std::map<std::string, std::shared_ptr<RingMap>> rings;      // ring name -> mapping
  std::map<uint64_t, std::shared_ptr<RingMap>> seg_ring;      // segment_id -> mapping
  std::set<uint64_t> handles;                                 // staged products it owns
  std::deque<std::pair<std::vector<uint8_t>, int>> out;       // pending (bytes, fd-to-close)
  bool dead = false;
};

class StoredService : public oe::Service {
 public:
  explicit StoredService(std::string name) : Service(std::move(name)) {}

 protected:
  void on_start() override {
    cfg_ = oe::load_config_json();
    run_dir_ = oe::cfg_req<std::string>(cfg_, "/run_dir");
    max_out_ = oe::cfg_req<size_t>(cfg_, "/store/max_pending_events");
    query_limit_ = oe::cfg_req<uint64_t>(cfg_, "/store/query_limit_max");
    store_ = std::make_unique<Store>(oe::store::StoreConfig::from_json(cfg_), log_);
    tm_.epoch_ns = oe::cfg_req<uint64_t>(cfg_, "/mission_epoch_ns");
    store_->on_event = [this](const json& ev) {
      // A level change is signalled at once: evaluate() may reach Red, evict and fall back
      // under Red within one pass, and the FC must still hear about every Red/Black.
      if (ev.value("topic", "") == "pressure") signal_fc(oe::mono_ns(), ev.value("level", ""));
      broadcast(ev);
    };

    const auto report = store_->boot();
    json f = report.to_json();
    f["code"] = "OE-STORE-RECOVERY";
    log_.info("store_recovered", f);

    fc_fd_ = oe::udp_bind(oe::cfg_req<std::string>(cfg_, "/fc/endpoints/" + component_));
    fc_tx_fd_ = oe::udp_connect(oe::cfg_req<std::string>(cfg_, "/fc/rx_addr"));
    eval_period_ns_ = oe::cfg_req<uint64_t>(cfg_, "/store/evaluate_period_ms") * 1'000'000ull;
    store_->evaluate();
    std::error_code ec;
    std::filesystem::create_directories(run_dir_, ec);
    for (const auto& role : kRoles) {
      const std::string path = run_dir_ + "/stored-" + role + ".sock";
      const std::string group = oe::cfg_opt<std::string>(cfg_, "/store/socket_groups/" + role, "");
      listeners_.push_back({oe::uds_listen(path, group), role, path});
    }
    mode_ = "READY";
    log_.info("store_ready", {{"code", "OE-STORE-READY"}, {"root", store_->root()},
                              {"run_dir", run_dir_}, {"boot_count", store_->boot_count()}});
  }

  void on_poll(long budget_ms) override {
    const uint64_t until = oe::mono_ns() + static_cast<uint64_t>(std::max(budget_ms, 0L)) * 1'000'000ull;
    do {
      while (auto m = oe::udp_recv_cbor(fc_fd_)) handle_fc(m->msg);
      if (tm_.valid) store_->set_mission_time(tm_.mission_now(oe::mono_ns()));
      const uint64_t now = oe::mono_ns();
      if (now >= next_eval_) {
        try {
          store_->evaluate();
        } catch (const std::exception& e) {
          log_.error("evaluate_failed", {{"code", "OE-STORE-OPERR"}, {"error", e.what()}});
        }
        next_eval_ = now + eval_period_ns_;
      }
      signal_fc(now, store_->pressure());

      std::vector<struct pollfd> pfds;
      for (const auto& l : listeners_) pfds.push_back({l.fd, POLLIN, 0});
      pfds.push_back({fc_fd_, POLLIN, 0});
      for (const auto& c : conns_) {
        pfds.push_back({c->fd, static_cast<short>(POLLIN | (c->out.empty() ? 0 : POLLOUT)), 0});
      }
      ::poll(pfds.data(), pfds.size(), 5);

      // pfds covers only the connections that existed before poll(); accepts append later.
      const size_t nconn = conns_.size();
      size_t i = 0;
      for (const auto& l : listeners_) {
        if (pfds[i++].revents & POLLIN) accept_all(l);
      }
      ++i;  // fc
      for (size_t k = 0; k < nconn; ++k, ++i) {
        Conn& c = *conns_[k];
        if (pfds[i].revents & POLLOUT) flush(c);
        if (pfds[i].revents & (POLLIN | POLLHUP | POLLERR)) read_all(c);
      }
      reap();
    } while (!oe::stop_requested() && oe::mono_ns() < until);
  }

  void on_stop() override {
    if (store_) {
      store_->shutdown();
      log_.info("store_shutdown", {{"code", "OE-STORE-STOP"}, {"hk", store_->hk()}});
    }
    for (auto& c : conns_) drop(*c, "shutdown");
    reap();
    for (const auto& l : listeners_) {
      ::close(l.fd);
      ::unlink(l.path.c_str());
    }
    if (fc_fd_ >= 0) ::close(fc_fd_);
    if (fc_tx_fd_ >= 0) ::close(fc_tx_fd_);
  }

  json hk_fields() override {
    if (!store_) return json::object();
    json h = store_->hk();
    const json u = store_->usage();
    // BRIEF §6.12 store fields (capacity, journal_lag, ack_backlog) and what the console
    // needs to draw fill by class against the quotas (M7).
    for (const char* k : {"pressure", "fill", "capacity", "usable", "reserve", "reserve_released",
                          "quotas", "journal_lag", "ack_backlog", "fs_free"}) {
      h[k] = u[k];
    }
    h["connections"] = conns_.size();
    h["events_dropped"] = events_dropped_;
    h["stale_appends_dropped"] = stale_appends_;
    return h;
  }

  std::optional<uint64_t> mission_time_ns() override {
    if (!tm_.valid) return std::nullopt;
    return tm_.mission_now(oe::mono_ns());
  }

 private:
  struct Listener {
    int fd;
    std::string role, path;
  };

  // Pressure signals to the FC (§6.11): on every change and once a second (UDP is lossy).
  void signal_fc(uint64_t now, const std::string& level) {
    if (fc_tx_fd_ < 0) return;  // boot: the first loop pass signals the current level
    const bool no_l0 = level == "red" || level == "black", refuse = level == "black";
    if (no_l0 == sent_no_l0_ && refuse == sent_refuse_ && now < next_signal_) return;
    const json base = {{"pressure", level}, {"source", component_}};
    json a = base, b = base;
    a["t"] = "REQ_NO_L0_ACQ";
    a["active"] = no_l0;
    b["t"] = "REFUSE_ACQ";
    b["active"] = refuse;
    oe::udp_send_cbor(fc_tx_fd_, a);
    oe::udp_send_cbor(fc_tx_fd_, b);
    if (no_l0 != sent_no_l0_ || refuse != sent_refuse_) {
      log_.warn("fc_pressure_signal", {{"code", "OE-STORE-FCSIG"}, {"req_no_l0_acq", no_l0},
                                       {"refuse_acq", refuse}, {"pressure", level}});
    }
    sent_no_l0_ = no_l0;
    sent_refuse_ = refuse;
    next_signal_ = now + 1'000'000'000ull;
  }

  static uint64_t target_pid(const json& m) { return m.value("product_id", uint64_t{0}); }
  static uint64_t target_acq(const json& m) { return m.value("acq_id", uint64_t{0}); }

  void handle_fc(const json& msg) {
    const std::string t = msg.value("t", "");
    try {
      if (t == "TIME") {
        tm_.on_time(msg, oe::mono_ns());
        log_.set_mission_time(tm_.mission_now(oe::mono_ns()));
      } else if (t == "ACQ_CMD") {
        tm_.on_acq_cmd();
      }
    } catch (const std::exception& e) {
      log_.warn("fc_bad_msg", {{"t", t}, {"error", e.what()}});
    }
  }

  void accept_all(const Listener& l) {
    for (;;) {
      const int fd = oe::uds_accept(l.fd);
      if (fd < 0) return;
      const int sndbuf = 4 << 20;
      ::setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));
      auto c = std::make_unique<Conn>();
      c->fd = fd;
      c->role = l.role;
      conns_.push_back(std::move(c));
    }
  }

  void read_all(Conn& c) {
    std::vector<uint8_t> buf;
    for (int n = 0; n < 256 && !c.dead; ++n) {
      int rx_fd = -1;
      const auto r = oe::seq_recv(c.fd, buf, &rx_fd);
      if (r == oe::IoResult::kAgain) return;
      if (r != oe::IoResult::kOk) {
        drop(c, "closed");
        return;
      }
      json msg;
      try {
        msg = json::from_cbor(buf);
      } catch (const std::exception&) {
        if (rx_fd >= 0) ::close(rx_fd);
        send(c, {{"ok", false}, {"err", oe::OE_ERR_INTERNAL}, {"msg", "malformed CBOR"}});
        continue;
      }
      handle(c, msg, rx_fd);
    }
  }

  void handle(Conn& c, const json& msg, int rx_fd) {
    const std::string op = msg.value("op", "");
    json rsp = {{"req_id", msg.value("req_id", json(nullptr))}, {"ok", true}};
    int pass_fd = -1;
    try {
      if (auto it = kOpRoles.find(op); it != kOpRoles.end() && !it->second.count(c.role)) {
        throw StoreError(oe::OE_ERR_PERM, op + " not allowed for role " + c.role);
      }
      dispatch(c, op, msg, rx_fd, rsp, pass_fd);
    } catch (const StoreError& e) {
      rsp = {{"req_id", rsp["req_id"]}, {"ok", false}, {"err", e.code}, {"msg", e.what()}};
    } catch (const std::exception& e) {
      log_.error("op_failed", {{"code", "OE-STORE-OPERR"}, {"op", op}, {"error", e.what()}});
      rsp = {{"req_id", rsp["req_id"]}, {"ok", false}, {"err", oe::OE_ERR_INTERNAL}, {"msg", e.what()}};
    }
    if (rx_fd >= 0) ::close(rx_fd);
    send(c, rsp, pass_fd);
  }

  void dispatch(Conn& c, const std::string& op, const json& m, int& rx_fd, json& rsp, int& pass_fd) {
    if (op == oe::OE_OP_OPEN_SEGMENT) {
      const auto stream = m.at("stream_id").get<uint32_t>();
      const auto acq = m.at("acq_id").get<uint64_t>();
      const std::string ring = m.value("ring", std::to_string(stream));
      if (rx_fd >= 0) {
        c.rings[ring] = std::make_shared<RingMap>(rx_fd);
        ::close(rx_fd);
        rx_fd = -1;
      }
      auto rit = c.rings.find(ring);
      if (rit == c.rings.end()) throw StoreError(oe::OE_ERR_INTERNAL, "open_segment needs the ring fd");
      const uint64_t sid = store_->open_segment(stream, acq);
      c.seg_ring[sid] = rit->second;
      rsp["segment_id"] = sid;
    } else if (op == oe::OE_OP_APPEND_FRAME) {
      // An adapter that has hung up can no longer hold its slots: a restarted adapter may
      // have reclaimed them and the FPGA refilled them, so the bytes at `offset` may be a
      // different block. Never read them (the adapter's replacement resends nothing; the
      // frames are lost and show up as a gap between segments).
      if (peer_gone(c.fd)) {
        ++stale_appends_;
        log_.warn("stale_append_dropped", {{"code", "OE-STORE-STALE"},
                                           {"segment_id", m.value("segment_id", json(nullptr))},
                                           {"offset", m.value("offset", json(nullptr))}});
        throw StoreError(oe::OE_ERR_INTERNAL, "adapter hung up: frame not read");
      }
      const auto sid = m.at("segment_id").get<uint64_t>();
      auto rit = c.seg_ring.find(sid);
      if (rit == c.seg_ring.end()) throw StoreError(oe::OE_ERR_NOENT, "segment not open on this connection");
      const auto& fb = m.at("frame").get_binary();
      if (fb.size() != sizeof(oe::oe_frame_hdr_t)) throw StoreError(oe::OE_ERR_INTERNAL, "frame must be 88 bytes");
      oe::oe_frame_hdr_t hdr{};
      std::memcpy(&hdr, fb.data(), sizeof(hdr));
      const auto off = m.at("offset").get<uint64_t>();
      const auto len = m.at("len").get<uint64_t>();
      if (len != hdr.payload_bytes) throw StoreError(oe::OE_ERR_INTERNAL, "len != payload_bytes");
      if (off > rit->second->size || len > rit->second->size - off) {
        throw StoreError(oe::OE_ERR_INTERNAL, "payload outside the ring mapping");
      }
      const auto* p = static_cast<const uint8_t*>(rit->second->addr) + off;
      if (!store_->append_frame(sid, hdr, p)) rsp["dup"] = true;
    } else if (op == oe::OE_OP_SEAL_SEGMENT) {
      const auto sid = m.at("segment_id").get<uint64_t>();
      if (auto pid = store_->seal_segment(sid, m.value("reason", "unspecified"))) rsp["product_id"] = *pid;
      c.seg_ring.erase(sid);
    } else if (op == oe::OE_OP_BEGIN_PRODUCT) {
      const auto st = store_->begin_product(m.at("type").get<std::string>(), m.at("level").get<std::string>(),
                                            m.at("acq_id").get<uint64_t>(), m.value("parents", json::object()),
                                            m.value("component", c.role));
      pass_fd = ::open(st.path.c_str(), O_RDWR | O_CLOEXEC);
      if (pass_fd < 0) throw StoreError(oe::OE_ERR_INTERNAL, "open staging file");
      c.handles.insert(st.handle);
      rsp["handle"] = st.handle;
    } else if (op == oe::OE_OP_COMMIT) {
      const auto h = m.at("handle").get<uint64_t>();
      if (!c.handles.count(h)) throw StoreError(oe::OE_ERR_NOENT, "handle not owned by this connection");
      c.handles.erase(h);
      const auto& sha = m.at("sha256").get_binary();
      rsp["product_id"] = store_->commit(h, std::vector<uint8_t>(sha.begin(), sha.end()),
                                         m.value("manifest_fields", json::object()));
    } else if (op == oe::OE_OP_ABORT) {
      const auto h = m.at("handle").get<uint64_t>();
      if (!c.handles.count(h)) throw StoreError(oe::OE_ERR_NOENT, "handle not owned by this connection");
      c.handles.erase(h);
      store_->abort(h);
    } else if (op == oe::OE_OP_PUT_ANCILLARY) {
      rsp["product_id"] = store_->put_ancillary(m.at("acq_id").get<uint64_t>(), m.at("type").get<std::string>(),
                                                m.at("records"), m.value("component", c.role));
    } else if (op == oe::OE_OP_QUERY) {
      oe::store::QueryFilter f;
      const json flt = m.value("filter", json::object());
      if (flt.contains("acq_id")) f.acq_id = flt["acq_id"].get<uint64_t>();
      if (flt.contains("type")) f.type = flt["type"].get<std::string>();
      if (flt.contains("level")) f.level = flt["level"].get<std::string>();
      if (flt.contains("state")) f.state = flt["state"].get<std::string>();
      if (flt.contains("t_from")) f.t_from = flt["t_from"].get<uint64_t>();
      if (flt.contains("t_to")) f.t_to = flt["t_to"].get<uint64_t>();
      f.limit = std::min(m.value("limit", query_limit_), query_limit_);
      json out = json::array();
      for (const auto& r : store_->query(f)) out.push_back(r.summary());
      rsp["products"] = std::move(out);
    } else if (op == oe::OE_OP_OPEN) {
      auto o = store_->open(m.at("product_id").get<uint64_t>());
      pass_fd = ::open(o.object_path.c_str(), O_RDONLY | O_CLOEXEC);
      if (pass_fd < 0 && errno == ENOENT) {
        // DELETED: the object was reclaimed, only the manifest (tombstone, I6) remains.
        throw StoreError(oe::OE_ERR_NOENT, "product deleted");
      }
      if (pass_fd < 0) throw StoreError(oe::OE_ERR_INTERNAL, "open object");
      rsp["manifest"] = std::move(o.manifest);
      rsp["manifest_cbor"] = json::binary(std::move(o.manifest_cbor));
    } else if (op == oe::OE_OP_SUBSCRIBE) {
      json accepted = json::array(), unsupported = json::array();
      for (const auto& t : m.value("topics", json::array())) {
        const auto s = t.get<std::string>();
        if (kTopics.count(s)) {
          c.topics.insert(s);
          accepted.push_back(s);
        } else {
          unsupported.push_back(s);  // frame:<stream> is served by the adapters (§6.3)
        }
      }
      rsp["topics"] = accepted;
      rsp["unsupported"] = unsupported;
    } else if (op == oe::OE_OP_SET_STATE) {
      std::vector<uint8_t> sha;
      if (m.contains("sha256")) {
        const auto& b = m.at("sha256").get_binary();
        sha.assign(b.begin(), b.end());
      }
      store_->set_state(m.at("product_id").get<uint64_t>(), m.at("to").get<std::string>(),
                        m.value("reason", ""), c.role, sha);
    } else if (op == oe::OE_OP_SET_PRIORITY) {
      store_->set_priority(m.at("product_id").get<uint64_t>(), m.at("priority").get<double>(),
                           m.value("reason", ""));
    } else if (op == oe::OE_OP_TAG_ACQUISITION) {
      store_->tag_acquisition(m.at("acq_id").get<uint64_t>(), m.at("tags").get<std::vector<std::string>>());
    } else if (op == oe::OE_OP_PIN || op == oe::OE_OP_UNPIN) {
      rsp["products"] = store_->pin(target_pid(m), target_acq(m), op == oe::OE_OP_PIN, m.value("reason", ""));
    } else if (op == oe::OE_OP_DELETE) {
      rsp["products"] = store_->ground_delete(target_pid(m), target_acq(m), m.value("reason", ""));
    } else if (op == oe::OE_OP_APPLY_POLICY) {
      if (!m.contains("policy_cbor") || !m["policy_cbor"].is_binary()) {
        throw StoreError(oe::OE_ERR_POLICY, "policy_cbor (bytes) required");
      }
      std::vector<uint8_t> sig;
      if (m.contains("signature") && m["signature"].is_binary()) sig = m["signature"].get_binary();
      rsp["policy_version"] = store_->apply_policy(m["policy_cbor"].get_binary(), sig, c.role);
    } else if (op == oe::OE_OP_USAGE) {
      rsp.update(store_->usage());
    } else {
      throw StoreError(oe::OE_ERR_INTERNAL, "unknown op '" + op + "'");
    }
  }

  void send(Conn& c, const json& msg, int pass_fd = -1) {
    if (c.dead) {
      if (pass_fd >= 0) ::close(pass_fd);
      return;
    }
    auto bytes = json::to_cbor(msg);
    if (c.out.empty()) {
      const auto r = oe::seq_send(c.fd, bytes, pass_fd);
      if (r == oe::IoResult::kOk) {
        if (pass_fd >= 0) ::close(pass_fd);
        return;
      }
      if (r != oe::IoResult::kAgain) {
        if (pass_fd >= 0) ::close(pass_fd);
        drop(c, "send failed");
        return;
      }
    }
    c.out.emplace_back(std::move(bytes), pass_fd);
  }

  void flush(Conn& c) {
    while (!c.out.empty() && !c.dead) {
      auto& [bytes, fd] = c.out.front();
      const auto r = oe::seq_send(c.fd, bytes, fd);
      if (r == oe::IoResult::kAgain) return;
      if (fd >= 0) ::close(fd);
      c.out.pop_front();
      if (r != oe::IoResult::kOk) drop(c, "send failed");
    }
  }

  void broadcast(const json& ev) {
    const std::string topic = ev.value("topic", "");
    json msg = ev;
    msg.erase("topic");
    msg["event"] = topic;
    for (auto& c : conns_) {
      if (c->dead || !c->topics.count(topic)) continue;
      if (c->out.size() >= max_out_) {
        ++events_dropped_;  // a slow subscriber misses events; the store never waits
        continue;
      }
      send(*c, msg);
    }
  }

  void drop(Conn& c, const char* why) {
    if (c.dead) return;
    c.dead = true;
    for (const uint64_t h : c.handles) {
      try {
        store_->abort(h);  // a producer that vanished leaves no staging residue
      } catch (const std::exception&) {
      }
    }
    c.handles.clear();
    for (auto& [bytes, fd] : c.out) {
      if (fd >= 0) ::close(fd);
    }
    c.out.clear();
    if (std::string(why) != "closed" && std::string(why) != "shutdown") {
      log_.warn("client_dropped", {{"role", c.role}, {"reason", why}});
    }
  }

  void reap() {
    for (auto it = conns_.begin(); it != conns_.end();) {
      if ((*it)->dead) {
        ::close((*it)->fd);
        it = conns_.erase(it);
      } else {
        ++it;
      }
    }
  }

  json cfg_;
  std::string run_dir_;
  size_t max_out_ = 0;
  uint64_t query_limit_ = 0;
  std::unique_ptr<Store> store_;
  int fc_fd_ = -1;
  int fc_tx_fd_ = -1;
  uint64_t eval_period_ns_ = 0, next_eval_ = 0, next_signal_ = 0;
  bool sent_no_l0_ = false, sent_refuse_ = false;
  oe::TimeModel tm_;
  std::vector<Listener> listeners_;
  std::vector<std::unique_ptr<Conn>> conns_;
  uint64_t events_dropped_ = 0;
  uint64_t stale_appends_ = 0;  // append_frame from an adapter that had hung up (not read)
};

}  // namespace

int main() {
  const std::string name = oe::env_str("OE_COMPONENT", "oe-stored");
  try {
    StoredService svc(name);
    return svc.run();
  } catch (const std::exception& e) {
    oe::Logger(name).error("fatal", {{"code", "OE-SVC-FATAL"}, {"error", e.what()}});
    return 2;
  }
}
