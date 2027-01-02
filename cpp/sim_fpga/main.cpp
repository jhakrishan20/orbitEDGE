// oe-sim-fpga — sim payload FPGA + PCIe DMA (BRIEF §5.1, C1 §6.1/§6.2).
//
// Owns one shm ring per sensor stream (it plays the DMA driver: creates the rings).
// On ACQ_CMD from the FC it replays the commanded scene into the stream's ring at
// `rate_scale`, pacing each block to the moment its last line would have been sensed.
// The producer never blocks: no free slot -> the whole block is dropped and counted
// (blocks_dropped; the next block carries drops_since_last). Dropped blocks consume a seq.
//
// Block tags: seq is the stream's own source counter (continues across acquisitions);
// fpga_time_ns is the FPGA counter at the block's first line, derived from the ACQ_CMD
// start time and the scene's relative line timing, through the FC time model.
//
// Sim control (UDP, sim_fpga.ctrl_addr): {cmd: corrupt_next, stream, count} flips one
// payload byte after the CRC was computed, so the adapter must flag crc_error (fault
// injection, BRIEF §11 M2 gate). {cmd: status} returns the counters.
#include <poll.h>
#include <unistd.h>

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#include "oe/block.h"
#include "oe/config.hpp"
#include "oe/fc.hpp"
#include "oe/net.hpp"
#include "oe/service.hpp"
#include "oe/shm_ring.hpp"
#include "oe/time.hpp"

namespace {

using nlohmann::json;

struct SceneBlock {
  oe::oe_block_hdr_t hdr;
  size_t payload_off;  // into Scene::data
};

struct Scene {
  json header;
  std::vector<uint8_t> data;
  std::vector<SceneBlock> blocks;
};

// Parse an .oescene file (scenegen format: "OESCENE1", u32 header len, JSON, blocks).
std::unique_ptr<Scene> load_scene(const std::string& path, std::string& err) {
  std::ifstream f(path, std::ios::binary);
  if (!f) {
    err = "cannot open " + path;
    return nullptr;
  }
  auto sc = std::make_unique<Scene>();
  f.seekg(0, std::ios::end);
  const auto size = static_cast<size_t>(f.tellg());
  f.seekg(0);
  sc->data.resize(size);
  f.read(reinterpret_cast<char*>(sc->data.data()), static_cast<std::streamsize>(size));
  if (!f || size < 12 || std::memcmp(sc->data.data(), "OESCENE1", 8) != 0) {
    err = "not an .oescene file: " + path;
    return nullptr;
  }
  uint32_t hlen = 0;
  std::memcpy(&hlen, sc->data.data() + 8, 4);
  if (12 + size_t{hlen} > size) {
    err = "truncated scene header";
    return nullptr;
  }
  try {
    sc->header = json::parse(sc->data.begin() + 12, sc->data.begin() + 12 + hlen);
  } catch (const std::exception& e) {
    err = std::string("bad scene header: ") + e.what();
    return nullptr;
  }
  size_t off = 12 + hlen;
  while (off < size) {
    if (off + sizeof(oe::oe_block_hdr_t) > size) {
      err = "truncated block header";
      return nullptr;
    }
    SceneBlock b{};
    std::memcpy(&b.hdr, sc->data.data() + off, sizeof(b.hdr));
    off += sizeof(b.hdr);
    if (b.hdr.magic != oe::OE_BLOCK_MAGIC || off + b.hdr.payload_len > size) {
      err = "bad block at offset " + std::to_string(off);
      return nullptr;
    }
    b.payload_off = off;
    off += b.hdr.payload_len;
    sc->blocks.push_back(b);
  }
  return sc;
}

void sleep_until_mono(uint64_t target_ns) {
  // Sleep in slices so a stop request is honoured promptly.
  while (!oe::stop_requested()) {
    const uint64_t now = oe::mono_ns();
    if (now >= target_ns) return;
    const uint64_t slice = std::min<uint64_t>(target_ns - now, 50'000'000ull);
    struct timespec ts {
      static_cast<time_t>(slice / 1'000'000'000ull), static_cast<long>(slice % 1'000'000'000ull)
    };
    nanosleep(&ts, nullptr);
  }
}

struct StreamState {
  std::string name;
  uint32_t stream_id = 0;
  std::string mode;
  double line_rate_hz = 0;
  std::unique_ptr<oe::ShmRing> ring;
  uint64_t next_seq = 0;                  // source sequence counter (replay thread only)
  std::atomic<uint64_t> generated{0};     // blocks the "sensor" generated
  std::atomic<uint32_t> corrupt_next{0};  // fault injection
  std::atomic<uint64_t> corrupted{0};
  std::atomic<bool> active{false};
  bool locked = false;                    // ring pages locked in RAM (mlock)
  std::thread worker;
  // Commanded windows that start after the running one ends wait here, in order (the FC
  // may command back-to-back acquisitions; M8 ingest benchmark). Guarded by mu.
  struct Pending {
    oe::AcqCmd cmd;
    oe::TimeModel tm;
    uint64_t wall_start;
  };
  std::mutex mu;
  std::deque<Pending> queue;
  uint64_t last_end_ns = 0;  // end of the running or last queued window
};

class SimFpga : public oe::Service {
 public:
  SimFpga() : oe::Service(oe::env_str("OE_COMPONENT", "oe-sim-fpga")) {}

 protected:
  void on_start() override {
    cfg_ = oe::load_config_json();
    rate_scale_ = oe::cfg_req<double>(cfg_, "/rate_scale");
    scenes_dir_ = oe::cfg_req<std::string>(cfg_, "/scenes_dir");
    model_.epoch_ns = oe::cfg_req<uint64_t>(cfg_, "/mission_epoch_ns");
    min_buffer_s_ = oe::cfg_req<double>(cfg_, "/rings/min_buffer_s");
    if (!(rate_scale_ > 0.0)) throw std::runtime_error("rate_scale must be > 0");

    const auto prefix = oe::cfg_req<std::string>(cfg_, "/rings/shm_prefix");
    const bool lock_memory = oe::cfg_req<bool>(cfg_, "/rings/lock_memory");
    for (const auto& name : oe::cfg_req<std::vector<std::string>>(cfg_, "/sim_fpga/streams")) {
      auto st = std::make_unique<StreamState>();
      st->name = name;
      st->stream_id = oe::cfg_req<uint32_t>(cfg_, "/streams/" + name + "/stream_id");
      st->mode = oe::cfg_req<std::string>(cfg_, "/streams/" + name + "/mode");
      st->line_rate_hz = oe::cfg_req<double>(cfg_, "/streams/" + name + "/line_rate_hz");
      oe::RingGeometry g;
      g.stream_id = st->stream_id;
      g.slot_count = oe::cfg_req<uint32_t>(cfg_, "/rings/" + name + "/slot_count");
      g.slot_size = oe::cfg_req<uint64_t>(cfg_, "/rings/" + name + "/slot_size");
      st->ring = oe::ShmRing::create(prefix + name, g);  // every page reserved (fallocate)
      if (lock_memory) {
        // Keep the fast path out of swap (JetPack enables zram). Needs LimitMEMLOCK.
        if (const int e = st->ring->lock_in_ram(); e == 0) {
          st->locked = true;
        } else {
          log_.warn("ring_lock_failed", {{"code", "OE-RING-LOCK"}, {"stream", name},
                                         {"bytes", st->ring->map_size()},
                                         {"error", std::strerror(e)},
                                         {"hint", "raise RLIMIT_MEMLOCK (LimitMEMLOCK=)"}});
        }
      }
      log_.info("ring_created", {{"stream", name}, {"shm", prefix + name},
                                 {"slot_count", g.slot_count}, {"slot_size", g.slot_size},
                                 {"bytes", st->ring->map_size()}, {"locked", st->locked}});
      streams_[st->mode] = std::move(st);
    }

    fc_fd_ = oe::udp_bind(oe::cfg_req<std::string>(cfg_, "/fc/endpoints/" + component_));
    ctrl_fd_ = oe::udp_bind(oe::cfg_req<std::string>(cfg_, "/sim_fpga/ctrl_addr"));
    log_.info("fpga_ready", {{"rate_scale", rate_scale_}, {"scenes_dir", scenes_dir_}});
  }

  void on_poll(long budget_ms) override {
    struct pollfd pfd[2] = {{fc_fd_, POLLIN, 0}, {ctrl_fd_, POLLIN, 0}};
    const int timeout = static_cast<int>(std::max(0L, std::min(budget_ms, 10L)));
    ::poll(pfd, 2, timeout);
    while (auto m = oe::udp_recv_cbor(fc_fd_)) handle_fc(m->msg);
    while (auto m = oe::udp_recv_cbor(ctrl_fd_)) handle_ctrl(*m);
    const uint64_t now = oe::mono_ns();
    for (auto& [mode, st] : streams_) {
      st->ring->ctrl()->producer_heartbeat_ns.store(now, std::memory_order_relaxed);
      if (!st->active.load() && st->worker.joinable()) st->worker.join();
    }
  }

  void on_stop() override {
    for (auto& [mode, st] : streams_) {
      if (st->worker.joinable()) st->worker.join();  // workers watch stop_requested()
      st->ring->unlink();
    }
  }

  std::optional<uint64_t> mission_time_ns() override {
    if (!model_.valid) return std::nullopt;
    return model_.mission_now(oe::mono_ns());
  }

  json hk_fields() override {
    json rings = json::object();
    for (auto& [mode, st] : streams_) {
      const auto* c = st->ring->ctrl();
      const uint32_t out = st->ring->outstanding();
      rings[st->name] = {
          {"fill", static_cast<double>(out) / static_cast<double>(st->ring->slot_count())},
          {"outstanding", out},
          {"slot_count", st->ring->slot_count()},
          {"blocks_generated", st->generated.load()},
          {"blocks_produced", c->blocks_produced.load()},
          {"blocks_dropped", c->blocks_dropped.load()},
          {"bytes_produced", c->bytes_produced.load()},
          {"crc_injected", st->corrupted.load()},
          {"locked", st->locked},
          {"active", st->active.load()}};
    }
    return {{"rings", rings}, {"time_valid", model_.valid},
            {"time_base_version", model_.time_base_version}};
  }

 private:
  void handle_fc(const json& msg) {
    const std::string t = msg.value("t", "");
    if (t == "TIME") {
      try {
        model_.on_time(msg, oe::mono_ns());
        log_.set_mission_time(model_.mission_now(oe::mono_ns()));
      } catch (const std::exception& e) {
        log_.warn("fc_bad_time", {{"error", e.what()}});
      }
    } else if (t == "ACQ_CMD") {
      handle_acq(msg);
    }
  }

  void handle_acq(const json& msg) {
    const auto cmd = oe::AcqCmd::from_json(msg);
    if (!cmd) {
      log_.warn("acq_cmd_invalid", {{"msg", msg.dump()}});
      return;
    }
    auto it = streams_.find(cmd->mode);
    if (it == streams_.end()) return;  // not a sensor this FPGA serves
    StreamState& st = *it->second;
    if (!model_.valid) {
      log_.error("acq_rejected", {{"acq_id", cmd->acq_id}, {"reason", "no TIME from FC yet"}});
      return;
    }
    // The FC holds 1x mission time from ACQ_CMD to the end of the window (BRIEF §3.3),
    // so the wait until start_ns maps 1:1 onto the monotonic clock.
    const uint64_t mono = oe::mono_ns();
    const uint64_t mission_now = model_.mission_now(mono);
    const uint64_t wall_start =
        cmd->start_ns > mission_now ? mono + (cmd->start_ns - mission_now) : mono;
    std::unique_lock<std::mutex> lk(st.mu);
    if (st.active.load()) {
      if (cmd->start_ns <= st.last_end_ns) {
        log_.error("acq_rejected", {{"acq_id", cmd->acq_id}, {"reason", "stream busy"},
                                    {"busy_until_ns", st.last_end_ns}});
        return;
      }
      model_.on_acq_cmd();
      st.queue.push_back({*cmd, model_, wall_start});
      st.last_end_ns = cmd->end_ns;
      log_.info("acq_queued", {{"acq_id", cmd->acq_id}, {"stream", st.name},
                               {"scene", cmd->scene}, {"start_ns", cmd->start_ns},
                               {"end_ns", cmd->end_ns}, {"queued", st.queue.size()}});
      return;
    }
    lk.unlock();
    if (st.worker.joinable()) st.worker.join();
    lk.lock();
    model_.on_acq_cmd();
    st.active.store(true);
    st.last_end_ns = cmd->end_ns;
    log_.info("acq_accepted", {{"acq_id", cmd->acq_id}, {"stream", st.name},
                               {"scene", cmd->scene}, {"start_ns", cmd->start_ns},
                               {"end_ns", cmd->end_ns},
                               {"lead_ms", (wall_start - mono) / 1'000'000ull}});
    st.worker = std::thread([this, &st, first = StreamState::Pending{*cmd, model_, wall_start}] {
      StreamState::Pending p = first;
      for (;;) {
        replay(st, p.cmd, p.tm, p.wall_start);
        std::lock_guard<std::mutex> g(st.mu);
        if (st.queue.empty()) {
          st.active.store(false);
          return;
        }
        p = st.queue.front();
        st.queue.pop_front();
      }
    });
  }

  void replay(StreamState& st, const oe::AcqCmd& cmd, const oe::TimeModel& tm,
              uint64_t wall_start) {
    std::string err;
    const std::string path = scenes_dir_ + "/" + cmd.scene + ".oescene";
    auto scene = load_scene(path, err);
    if (!scene) {
      log_.error("scene_load_failed", {{"acq_id", cmd.acq_id}, {"path", path}, {"error", err}});
      return;
    }
    if (scene->header.value("stream_id", 0u) != st.stream_id) {
      log_.error("scene_stream_mismatch", {{"acq_id", cmd.acq_id}, {"scene", cmd.scene}});
      return;
    }
    const auto& ring = *st.ring;
    uint32_t max_lines = 1;
    for (const auto& b : scene->blocks) {
      max_lines = std::max(max_lines, b.hdr.lines);
      if (sizeof(oe::oe_block_hdr_t) + b.hdr.payload_len > ring.slot_size()) {
        log_.error("scene_block_too_big", {{"acq_id", cmd.acq_id}, {"slot_size", ring.slot_size()},
                                           {"payload_len", b.hdr.payload_len}});
        return;
      }
    }
    // Ring sizing rule (BRIEF §6.1): >= min_buffer_s of the stream's peak rate.
    const double blocks_per_s = st.line_rate_hz * rate_scale_ / max_lines;
    const auto need = static_cast<uint32_t>(std::ceil(min_buffer_s_ * blocks_per_s));
    if (ring.slot_count() < need) {
      log_.warn("ring_undersized", {{"stream", st.name}, {"slot_count", ring.slot_count()},
                                    {"needed", need}, {"min_buffer_s", min_buffer_s_}});
    }

    const double line_ns = 1e9 / (st.line_rate_hz * rate_scale_);
    uint64_t produced = 0, dropped = 0;
    uint32_t drops_pending = 0;
    auto* ctrl = st.ring->ctrl();
    for (const auto& b : scene->blocks) {
      // Scene times are relative, at real-time line rate; stretch by rate_scale.
      const auto t_rel = static_cast<uint64_t>(static_cast<double>(b.hdr.fpga_time_ns) / rate_scale_);
      const auto ready = wall_start + t_rel + static_cast<uint64_t>(b.hdr.lines * line_ns);
      sleep_until_mono(ready);
      if (oe::stop_requested()) break;

      st.generated.fetch_add(1);
      const uint64_t seq = st.next_seq++;
      auto slot = st.ring->take_free();
      if (!slot) {
        ++dropped;
        ++drops_pending;
        ctrl->blocks_dropped.fetch_add(1);
        log_.warn("ring_drop", {{"code", "OE-RING-DROP"}, {"stream", st.name}, {"seq", seq},
                                {"acq_id", cmd.acq_id}, {"outstanding", st.ring->outstanding()}});
        continue;
      }
      uint8_t* dst = st.ring->slot(*slot);
      oe::oe_block_hdr_t h = b.hdr;
      h.magic = oe::OE_BLOCK_MAGIC;
      h.version = oe::OE_BLOCK_VERSION;
      h.seq = seq;
      h.fpga_time_ns = tm.fpga_from_mission(cmd.start_ns + t_rel);
      h.drops_since_last = drops_pending;
      std::memcpy(dst, &h, sizeof(h));
      std::memcpy(dst + sizeof(h), scene->data.data() + b.payload_off, b.hdr.payload_len);
      if (st.corrupt_next.load() > 0 && b.hdr.payload_len > 0) {
        st.corrupt_next.fetch_sub(1);
        dst[sizeof(h) + b.hdr.payload_len / 2] ^= 0x5A;  // after the CRC was computed
        st.corrupted.fetch_add(1);
        log_.warn("fpga_crc_injected", {{"stream", st.name}, {"seq", seq}});
      }
      drops_pending = 0;
      st.ring->post(*slot, static_cast<uint32_t>(sizeof(h) + b.hdr.payload_len), 0);
      ctrl->blocks_produced.fetch_add(1);
      ctrl->bytes_produced.fetch_add(b.hdr.payload_len);
      ++produced;
    }
    log_.info("acq_replayed", {{"acq_id", cmd.acq_id}, {"stream", st.name},
                               {"blocks", scene->blocks.size()}, {"produced", produced},
                               {"dropped", dropped}, {"aborted", oe::stop_requested()}});
  }

  void handle_ctrl(const oe::UdpMsg& m) {
    const std::string cmd = m.msg.value("cmd", "");
    json reply = {{"ok", true}, {"cmd", cmd}};
    if (cmd == "corrupt_next") {
      const std::string stream = m.msg.value("stream", "");
      StreamState* st = nullptr;
      for (auto& [mode, s] : streams_) {
        if (s->name == stream) st = s.get();
      }
      if (!st) {
        reply = {{"ok", false}, {"err", "unknown stream"}};
      } else {
        st->corrupt_next.fetch_add(m.msg.value("count", 1u));
        log_.warn("fault_armed", {{"fault", "corrupt_next"}, {"stream", stream},
                                  {"count", m.msg.value("count", 1u)}});
      }
    } else if (cmd == "status") {
      reply["status"] = hk_fields();
    } else {
      reply = {{"ok", false}, {"err", "unknown cmd"}};
    }
    oe::udp_send_cbor_to(ctrl_fd_, m.from, reply);
  }

  json cfg_;
  double rate_scale_ = 1.0;
  double min_buffer_s_ = 8.0;
  std::string scenes_dir_;
  oe::TimeModel model_;
  int fc_fd_ = -1;
  int ctrl_fd_ = -1;
  std::map<std::string, std::unique_ptr<StreamState>> streams_;  // by mode (SAR/MSI)
};

}  // namespace

int main() {
  const std::string name = oe::env_str("OE_COMPONENT", "oe-sim-fpga");
  try {
    SimFpga svc;
    return svc.run();
  } catch (const std::exception& e) {
    oe::Logger(name).error("fatal", {{"error", e.what()}});
    return 2;
  }
}
