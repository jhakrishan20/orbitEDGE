#include "oe/adapters/adapter.hpp"

#include <fcntl.h>
#include <poll.h>
#include <sys/mman.h>
#include <unistd.h>

#include <algorithm>
#include <filesystem>
#include <iterator>
#include <cmath>
#include <cstring>

#include "oe/config.hpp"
#include "oe/crc32c.hpp"
#include "oe/ids.h"
#include "oe/net.hpp"
#include "oe/time.hpp"

namespace oe {

using nlohmann::json;

namespace {
json frame_bin(const oe_frame_hdr_t& f) {
  const auto* p = reinterpret_cast<const uint8_t*>(&f);
  return json::binary(std::vector<uint8_t>(p, p + sizeof(f)));
}
constexpr size_t kMaxAcqs = 32;
}  // namespace

// ---------------------------------------------------------------- BlockClassifier

uint64_t BlockClassifier::expected_payload(const oe_block_hdr_t& h) {
  switch (h.kind) {
    case OE_BK_SAR_ECHO:
    case OE_BK_SAR_CAL:
    case OE_BK_SAR_NOISE:  // BAQ4: per 128 samples a float16 scale + 128 packed bytes
      return uint64_t{h.lines} * ((uint64_t{h.samples_or_px} + 127) / 128) * 130;
    case OE_BK_MSI_LINES:  // U12_IN_U16
      return uint64_t{h.lines} * h.bands * h.samples_or_px * 2;
    default:
      return 0;
  }
}

BlockClassifier::Result BlockClassifier::classify(const oe_block_hdr_t& h, const uint8_t* payload,
                                                  uint32_t present_len, const TimeModel& tm,
                                                  const std::vector<AcqCmd>& acqs) {
  Result r;
  auto& f = r.frame;
  f.stream_id = sensor_stream_id;
  switch (h.kind) {
    case OE_BK_SAR_ECHO:
      f.kind = OE_FK_SAR_ECHO_BLOCK;
      break;
    case OE_BK_SAR_CAL:
      f.kind = OE_FK_SAR_CAL;
      f.stream_id = OE_STREAM_SAR0_CAL;
      break;
    case OE_BK_SAR_NOISE:
      f.kind = OE_FK_SAR_NOISE;
      f.stream_id = OE_STREAM_SAR0_NOISE;
      break;
    case OE_BK_MSI_LINES:
      f.kind = OE_FK_MSI_LINE_BLOCK;
      break;
    default:
      f.kind = 0;  // unknown kind: header integrity suspect -> flagged below
      break;
  }
  const bool is_msi = h.kind == OE_BK_MSI_LINES;
  f.sample_fmt = is_msi ? OE_SF_U12_IN_U16 : OE_SF_BAQ4;
  f.dims[0] = h.samples_or_px;
  f.dims[1] = h.lines;
  f.dims[2] = is_msi ? h.bands : 1;
  f.seq_first = f.seq_last = h.seq;

  // Sequence: dropped blocks consume a seq, so any jump is a gap (never stitched over).
  if (last_seq) {
    if (h.seq != *last_seq + 1) {
      r.gap = true;
      r.missing = h.seq > *last_seq ? h.seq - *last_seq - 1 : 0;
    }
  } else if (h.drops_since_last > 0) {
    r.gap = true;
    r.missing = h.drops_since_last;
  }
  last_seq = h.seq;

  // Integrity: CRC over the payload actually present; a short slot is truncated.
  const uint32_t n = std::min(h.payload_len, present_len);
  if (h.payload_len > present_len || h.payload_len < expected_payload(h)) r.truncated = true;
  r.crc_error = (crc32c(payload, n) != h.crc32c) || h.magic != OE_BLOCK_MAGIC || f.kind == 0;
  f.payload_bytes = n;

  // Time: FPGA counter -> mission time (common time base).
  if (tm.valid) {
    f.t_start_ns = tm.mission_from_fpga(h.fpga_time_ns);
    f.t_end_ns = f.t_start_ns + static_cast<uint64_t>(std::llround(h.lines * line_ns));
    f.time_base_version = tm.time_base_version;
    for (auto it = acqs.rbegin(); it != acqs.rend(); ++it) {
      if (f.t_start_ns >= it->start_ns && f.t_start_ns < it->end_ns) {
        f.acq_id = it->acq_id;
        break;
      }
    }
  }
  r.orphan = (f.acq_id == 0);
  r.end_of_acq = (h.flags & OE_BF_END_OF_ACQUISITION) != 0;

  f.quality_flags = (r.gap ? OE_QF_GAP_BEFORE : 0u) | (r.crc_error ? OE_QF_CRC_ERROR : 0u) |
                    (r.orphan ? OE_QF_ORPHAN : 0u) | (r.truncated ? OE_QF_TRUNCATED : 0u);
  return r;
}

// ---------------------------------------------------------------- Adapter

Adapter::Adapter(std::string component) : Service(std::move(component)) {}

void Adapter::on_start() {
  cfg_ = load_config_json();
  stream_ = cfg_req<std::string>(cfg_, "/adapter/stream");
  const std::string sp = "/streams/" + stream_;
  mode_name_ = cfg_req<std::string>(cfg_, sp + "/mode");
  cls_.sensor_stream_id = cfg_req<uint32_t>(cfg_, sp + "/stream_id");
  const double rate_scale = cfg_req<double>(cfg_, "/rate_scale");
  cls_.line_ns = 1e9 / (cfg_req<double>(cfg_, sp + "/line_rate_hz") * rate_scale);
  tm_.epoch_ns = cfg_req<uint64_t>(cfg_, "/mission_epoch_ns");

  shm_name_ = cfg_req<std::string>(cfg_, "/rings/shm_prefix") + stream_;
  const auto run_dir = cfg_req<std::string>(cfg_, "/run_dir");
  l0_path_ = run_dir + "/" + cfg_req<std::string>(cfg_, "/adapter/l0_socket");
  sub_path_ = run_dir + "/" + cfg_req<std::string>(cfg_, "/adapter/sub_socket");
  frame_deadline_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/frame_deadline_ms") * 1'000'000ull;
  seal_grace_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/seal_grace_ms") * 1'000'000ull;
  reconnect_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/reconnect_ms") * 1'000'000ull;
  ring_check_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/ring_check_ms") * 1'000'000ull;
  retire_timeout_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/ring_retire_timeout_ms") * 1'000'000ull;
  producer_stale_ns_ = cfg_req<uint64_t>(cfg_, "/adapter/producer_stale_ms") * 1'000'000ull;

  fc_fd_ = udp_bind(cfg_req<std::string>(cfg_, "/fc/endpoints/" + component_));
  std::error_code ec;
  std::filesystem::create_directories(run_dir, ec);  // bind below reports a real failure
  sub_listen_fd_ = uds_listen(sub_path_, cfg_opt<std::string>(cfg_, "/adapter/sub_socket_group", ""));
  log_.info("adapter_ready", {{"stream", stream_}, {"shm", shm_name_}, {"l0_socket", l0_path_},
                              {"sub_socket", sub_path_}});
}

void Adapter::try_attach_ring() {
  if (ring_) return;
  const uint64_t now = mono_ns();
  if (now < next_attach_try_) return;
  next_attach_try_ = now + 200'000'000ull;
  try {
    ring_ = ShmRing::attach(shm_name_);
  } catch (const std::exception& e) {
    log_.error("ring_attach_failed", {{"shm", shm_name_}, {"error", e.what()}});
    return;
  }
  if (ring_) {
    refs_.assign(ring_->slot_count(), 0);
    reclaim_pending_ = true;  // a previous adapter may have died holding slots
    reclaim_deferred_logged_ = false;
    next_reclaim_try_ = 0;
    log_.info("ring_attached", {{"shm", shm_name_}, {"slot_count", ring_->slot_count()},
                                {"slot_size", ring_->slot_size()}});
  }
}

// Slots that are neither free, nor waiting in the completion queue, nor held by us were
// held by an adapter that died (or are being written by the producer right now). Two
// scans 50 ms apart, with the producer's heartbeat moving in between, tell them apart:
// the producer holds a slot only for one block copy (milliseconds). If the heartbeat
// does not move (producer stopped or dead) nothing is reclaimed; we retry each second.
void Adapter::try_reclaim() {
  const uint64_t now = mono_ns();
  if (now < next_reclaim_try_) return;
  next_reclaim_try_ = now + 1'000'000'000ull;
  auto theirs = [this](std::vector<uint32_t> v) {
    v.erase(std::remove_if(v.begin(), v.end(), [this](uint32_t s) { return refs_.at(s) > 0; }),
            v.end());
    return v;
  };
  const auto* c = ring_->ctrl();
  const uint64_t hb1 = c->producer_heartbeat_ns.load(std::memory_order_acquire);
  const auto first = theirs(ring_->unaccounted());
  if (first.empty()) {
    reclaim_pending_ = false;
    return;
  }
  ::usleep(50'000);
  const uint64_t hb2 = c->producer_heartbeat_ns.load(std::memory_order_acquire);
  const auto second = theirs(ring_->unaccounted());
  if (hb2 == hb1) {
    if (!reclaim_deferred_logged_) {
      log_.warn("ring_reclaim_deferred", {{"stream", stream_}, {"candidates", first.size()},
                                          {"reason", "producer heartbeat not moving"}});
      reclaim_deferred_logged_ = true;
    }
    return;
  }
  std::vector<uint32_t> leaked;
  std::set_intersection(first.begin(), first.end(), second.begin(), second.end(),
                        std::back_inserter(leaked));
  for (auto s : leaked) ring_->release(s);
  slots_reclaimed_ += leaked.size();
  reclaim_pending_ = false;
  if (!leaked.empty()) {
    log_.warn("ring_slots_reclaimed", {{"code", "OE-ADPT-RECLAIM"}, {"stream", stream_},
                                       {"slots", leaked.size()}, {"slot_ids", leaked}});
  }
}

void Adapter::check_ring() {
  const uint64_t now = mono_ns();
  if (retiring_ || now < next_ring_check_) return;
  next_ring_check_ = now + ring_check_ns_;
  const int st = ring_->name_state();
  if (st != 1) begin_retire(st == 0 ? "recreated" : "removed");
}

// The producer re-created (or removed) the ring: the one we map is dead. Deliver what it
// already posted, seal its segments (the store maps the old ring per segment), then switch.
void Adapter::begin_retire(const char* why) {
  retiring_ = true;
  ++rings_replaced_;
  retire_deadline_ = mono_ns() + retire_timeout_ns_;
  while (auto e = ring_->poll_cq()) process_block(*e);
  std::set<uint64_t> open_acqs;
  for (const auto& [key, seg] : segs_) {
    if (seg.open_queued && !seg.sealed) open_acqs.insert(key.second);
  }
  for (auto a : open_acqs) enqueue_seal(a, "ring_replaced");
  log_.warn("ring_replaced", {{"code", "OE-ADPT-RING"}, {"stream", stream_}, {"reason", why},
                              {"queued", queue_.size()}, {"inflight", inflight_.size()}});
}

void Adapter::finish_retire(bool forced) {
  uint64_t discarded = 0;
  if (forced) {
    if (l0_fd_ >= 0) l0_disconnect("ring_replaced");  // unanswered ops go back to queue_
    for (const auto& op : queue_) discarded += (op.kind == OpKind::kAppend);
    queue_.clear();
    inflight_.clear();
    open_inflight_ = false;
    frames_discarded_ += discarded;
    log_.error("ring_retire_forced", {{"code", "OE-ADPT-RING"}, {"stream", stream_},
                                      {"frames_discarded", discarded}});
  }
  while (!subs_.empty()) drop_sub(0, "ring_replaced");  // they reconnect to the new ring
  segs_.clear();
  ring_.reset();
  refs_.clear();
  cls_.last_seq.reset();  // the new producer counts from 0: not a gap
  retiring_ = false;
  next_attach_try_ = 0;
  log_.info("ring_retired", {{"stream", stream_}, {"forced", forced}});
}

void Adapter::on_poll(long budget_ms) {
  const uint64_t until = mono_ns() + static_cast<uint64_t>(std::max(budget_ms, 0L)) * 1'000'000ull;
  do {
    while (auto m = udp_recv_cbor(fc_fd_)) handle_fc(m->msg);
    try_attach_ring();
    if (ring_) {
      if (reclaim_pending_ && !retiring_) try_reclaim();
      check_ring();
      if (!retiring_) {
        while (auto e = ring_->poll_cq()) process_block(*e);
      } else if (queue_.empty() && inflight_.empty()) {
        finish_retire(false);
      } else if (mono_ns() >= retire_deadline_) {
        finish_retire(true);
      }
    }
    l0_pump();
    subs_accept();
    subs_read();
    subs_deadlines();
    check_windows();

    // Bounded wait (<= 1 ms, BRIEF §6.1) on our sockets; the ring itself is polled.
    std::vector<struct pollfd> pfds;
    pfds.push_back({fc_fd_, POLLIN, 0});
    pfds.push_back({sub_listen_fd_, POLLIN, 0});
    if (l0_fd_ >= 0) pfds.push_back({l0_fd_, POLLIN, 0});
    for (const auto& s : subs_) pfds.push_back({s.fd, POLLIN, 0});
    ::poll(pfds.data(), pfds.size(), 1);
  } while (!stop_requested() && mono_ns() < until);
}

void Adapter::handle_fc(const json& msg) {
  const std::string t = msg.value("t", "");
  if (t == "TIME") {
    try {
      tm_.on_time(msg, mono_ns());
      log_.set_mission_time(tm_.mission_now(mono_ns()));
    } catch (const std::exception& e) {
      log_.warn("fc_bad_time", {{"error", e.what()}});
    }
  } else if (t == "ACQ_CMD") {
    auto cmd = AcqCmd::from_json(msg);
    if (!cmd) {
      log_.warn("acq_cmd_invalid", {{"msg", msg.dump()}});
      return;
    }
    if (cmd->mode != mode_name_) return;
    tm_.on_acq_cmd();
    acqs_.push_back(*cmd);
    if (acqs_.size() > kMaxAcqs) acqs_.erase(acqs_.begin());
    log_.info("acq_cmd", {{"acq_id", cmd->acq_id}, {"scene", cmd->scene},
                          {"start_ns", cmd->start_ns}, {"end_ns", cmd->end_ns}});
  }
}

void Adapter::process_block(const oe_cq_entry_t& e) {
  if (e.slot >= ring_->slot_count()) {
    log_.error("ring_bad_slot", {{"slot", e.slot}});
    return;
  }
  const uint8_t* base = ring_->slot(e.slot);
  oe_block_hdr_t h{};
  std::memcpy(&h, base, sizeof(h));
  const uint32_t present =
      e.length > sizeof(h)
          ? static_cast<uint32_t>(std::min<uint64_t>(e.length, ring_->slot_size()) - sizeof(h))
          : 0;
  auto r = cls_.classify(h, base + sizeof(h), present, tm_, acqs_);
  auto& f = r.frame;
  f.ring_slot = e.slot;
  const uint64_t offset = ring_->slot_offset(e.slot) + sizeof(h);
  ++frames_;

  if (r.gap) {
    ++gaps_;
    missing_ += r.missing;
    log_.warn("adapter_gap", {{"code", "OE-ADPT-GAP"}, {"stream", stream_}, {"seq", h.seq},
                              {"missing", r.missing}, {"drops_since_last", h.drops_since_last},
                              {"consistent", r.missing == h.drops_since_last}});
  }
  if (r.crc_error) {
    ++crc_errors_;
    log_.warn("adapter_crc_error", {{"code", "OE-ADPT-CRC"}, {"stream", stream_},
                                    {"seq", h.seq}, {"kept", true}});
  }
  if (r.truncated) {
    ++truncated_;
    log_.warn("adapter_truncated", {{"stream", stream_}, {"seq", h.seq},
                                    {"payload_len", h.payload_len}, {"present", present}});
  }
  if (r.orphan) {
    ++orphans_;
    log_.warn("adapter_orphan", {{"code", "OE-ADPT-ORPHAN"}, {"stream", stream_},
                                 {"seq", h.seq}, {"t_start_ns", f.t_start_ns},
                                 {"time_valid", tm_.valid}});
  }

  // L0 writer holds one reference until the store answers append_frame.
  refs_.at(e.slot) = 1;
  const SegKey key{f.stream_id, f.acq_id};
  Segment& seg = segs_[key];
  if (!seg.open_queued || seg.sealed) {
    seg = Segment{};
    seg.open_queued = true;
    queue_.push_back(Op{OpKind::kOpen, key, {}, 0, 0, {}});
  }
  queue_.push_back(Op{OpKind::kAppend, key, f, offset, e.slot, {}});

  subs_deliver(f, offset, h.seq);

  if (r.end_of_acq && f.acq_id != 0) enqueue_seal(f.acq_id, "end_of_acquisition");
}

void Adapter::unref(uint32_t slot) {
  auto& c = refs_.at(slot);
  if (c == 0) {
    log_.error("refcount_underflow", {{"slot", slot}});
    return;
  }
  if (--c == 0) ring_->release(slot);
}

void Adapter::enqueue_seal(uint64_t acq_id, const std::string& reason) {
  if (!sealed_acqs_.insert(acq_id).second && reason != "shutdown") return;
  for (auto& [key, seg] : segs_) {
    if (key.second == acq_id && seg.open_queued && !seg.sealed) {
      seg.sealed = true;
      queue_.push_back(Op{OpKind::kSeal, key, {}, 0, 0, reason});
    }
  }
}

void Adapter::check_windows() {
  if (!tm_.valid) return;
  const uint64_t now = tm_.mission_now(mono_ns());
  for (const auto& a : acqs_) {
    if (sealed_acqs_.count(a.acq_id)) continue;
    if (now > a.end_ns + seal_grace_ns_) {
      bool any = false;
      for (const auto& [key, seg] : segs_) any |= (key.second == a.acq_id && seg.open_queued);
      if (any) {
        log_.warn("segment_no_eoa", {{"acq_id", a.acq_id}, {"end_ns", a.end_ns}});
        enqueue_seal(a.acq_id, "window_end_no_eoa");
      } else {
        sealed_acqs_.insert(a.acq_id);  // window passed with no data at all
        log_.warn("acq_no_data", {{"acq_id", a.acq_id}});
      }
    }
  }
}

// ---------------------------------------------------------------- L0 writer link

void Adapter::l0_connect() {
  next_connect_try_ = mono_ns() + reconnect_ns_;
  l0_fd_ = uds_connect(l0_path_);
  if (l0_fd_ >= 0) log_.info("l0_connected", {{"socket", l0_path_}});
}

void Adapter::l0_disconnect(const char* why) {
  if (l0_fd_ >= 0) ::close(l0_fd_);
  l0_fd_ = -1;
  log_.warn("l0_disconnected", {{"reason", why}, {"inflight", inflight_.size()},
                                {"queued", queue_.size()}});
  // Unanswered ops go back to the front, in order; segment ids are per connection.
  for (auto it = inflight_.rbegin(); it != inflight_.rend(); ++it) queue_.push_front(it->second);
  inflight_.clear();
  open_inflight_ = false;
  for (auto& [key, seg] : segs_) seg.id.reset();
  // Every segment with queued work needs an open_segment again before its first op.
  std::deque<Op> rebuilt;
  std::set<SegKey> reopened;
  for (auto& op : queue_) {
    if (op.kind == OpKind::kOpen) {
      reopened.insert(op.key);
    } else if (!reopened.count(op.key)) {
      rebuilt.push_back(Op{OpKind::kOpen, op.key, {}, 0, 0, {}});
      reopened.insert(op.key);
    }
    rebuilt.push_back(op);
  }
  // Segments still being written but idle right now must be re-opened too, or their next
  // frame would wait forever for an id (head-of-line stall after a store restart).
  for (const auto& [key, seg] : segs_) {
    if (seg.open_queued && !seg.sealed && !reopened.count(key)) {
      rebuilt.push_back(Op{OpKind::kOpen, key, {}, 0, 0, {}});
      reopened.insert(key);
    }
  }
  queue_.swap(rebuilt);
}

bool Adapter::l0_send(const Op& op) {
  json m;
  const uint64_t req = next_req_;
  int pass_fd = -1;
  switch (op.kind) {
    case OpKind::kOpen:
      m = {{"op", "open_segment"}, {"req_id", req}, {"stream_id", op.key.first},
           {"acq_id", op.key.second}, {"ring", stream_}};
      pass_fd = ring_->fd();  // zero-copy: the ring shm fd travels with the segment
      break;
    case OpKind::kAppend:
      m = {{"op", "append_frame"}, {"req_id", req}, {"segment_id", *segs_[op.key].id},
           {"frame", frame_bin(op.frame)}, {"offset", op.offset},
           {"len", op.frame.payload_bytes}};
      break;
    case OpKind::kSeal:
      m = {{"op", "seal_segment"}, {"req_id", req}, {"segment_id", *segs_[op.key].id},
           {"reason", op.reason}};
      break;
  }
  const auto res = seq_send(l0_fd_, json::to_cbor(m), pass_fd);
  if (res == IoResult::kOk) {
    ++next_req_;
    inflight_.emplace(req, op);
    return true;
  }
  if (res != IoResult::kAgain) l0_disconnect("send failed");
  return false;
}

void Adapter::l0_pump() {
  if (l0_fd_ < 0) {
    if (mono_ns() >= next_connect_try_) l0_connect();
    if (l0_fd_ < 0) return;
  }
  l0_read();
  while (l0_fd_ >= 0 && !queue_.empty()) {
    const Op& op = queue_.front();
    if (op.kind == OpKind::kOpen) {
      if (open_inflight_) break;
    } else if (!segs_[op.key].id) {
      break;  // waiting for open_segment's answer
    }
    if (!l0_send(op)) break;
    if (op.kind == OpKind::kOpen) open_inflight_ = true;
    queue_.pop_front();
  }
}

void Adapter::l0_read() {
  std::vector<uint8_t> buf;
  while (l0_fd_ >= 0) {
    const auto res = seq_recv(l0_fd_, buf);
    if (res == IoResult::kAgain) return;
    if (res != IoResult::kOk) {
      l0_disconnect("peer closed");
      return;
    }
    json rsp;
    try {
      rsp = json::from_cbor(buf);
    } catch (const std::exception&) {
      log_.error("l0_bad_response", {});
      continue;
    }
    const uint64_t req = rsp.value("req_id", uint64_t{0});
    auto it = inflight_.find(req);
    if (it == inflight_.end()) {
      log_.error("l0_unknown_response", {{"req_id", req}});
      continue;
    }
    const Op op = it->second;
    inflight_.erase(it);
    const bool ok = rsp.value("ok", false);
    const std::string err = rsp.value("err", "");
    switch (op.kind) {
      case OpKind::kOpen:
        open_inflight_ = false;
        if (ok) {
          segs_[op.key].id = rsp.at("segment_id").get<uint64_t>();
          log_.info("segment_opened", {{"stream_id", op.key.first}, {"acq_id", op.key.second},
                                       {"segment_id", *segs_[op.key].id}});
        } else {
          ++l0_errors_;
          log_.error("l0_open_failed", {{"acq_id", op.key.second}, {"err", err}});
          queue_.push_front(op);  // retry after a reconnect back-off
          l0_disconnect("open_segment refused");
          return;
        }
        break;
      case OpKind::kAppend:
        if (ok) {
          ++l0_acked_;
        } else {
          ++l0_errors_;
          log_.error("l0_append_failed", {{"seq", op.frame.seq_first}, {"err", err}});
        }
        unref(op.slot);  // the store has answered for this frame
        break;
      case OpKind::kSeal:
        if (ok) {
          ++segments_sealed_;
          log_.info("segment_sealed", {{"stream_id", op.key.first}, {"acq_id", op.key.second},
                                       {"reason", op.reason},
                                       {"product_id", rsp.value("product_id", json(nullptr))}});
        } else {
          ++l0_errors_;
          log_.error("l0_seal_failed", {{"acq_id", op.key.second}, {"err", err}});
        }
        break;
    }
  }
}

// ---------------------------------------------------------------- live subscribers

void Adapter::subs_accept() {
  for (;;) {
    const int fd = uds_accept(sub_listen_fd_);
    if (fd < 0) return;
    if (!ring_ || retiring_) {
      ::close(fd);
      continue;
    }
    // Read-only fd of the very object we map (not whatever the name points to now).
    const int ro = ::open(("/proc/self/fd/" + std::to_string(ring_->fd())).c_str(),
                          O_RDONLY | O_CLOEXEC);
    const json hello = {{"t", "HELLO"}, {"stream", stream_},
                        {"slot_count", ring_->slot_count()}, {"slot_size", ring_->slot_size()},
                        {"map_size", ring_->map_size()},
                        {"frame_deadline_ms", frame_deadline_ns_ / 1'000'000ull}};
    const auto res = seq_send(fd, json::to_cbor(hello), ro);
    if (ro >= 0) ::close(ro);
    if (res != IoResult::kOk) {
      ::close(fd);
      continue;
    }
    subs_.push_back(Sub{fd, {}});
    log_.info("subscriber_connected", {{"subscribers", subs_.size()}});
  }
}

void Adapter::subs_deliver(const oe_frame_hdr_t& f, uint64_t offset, uint64_t seq) {
  const auto msg = json::to_cbor(json{{"t", "FRAME"}, {"frame", frame_bin(f)},
                                      {"offset", offset}, {"len", f.payload_bytes},
                                      {"seq", seq}});
  for (size_t i = 0; i < subs_.size();) {
    const auto res = seq_send(subs_[i].fd, msg);
    if (res == IoResult::kOk) {
      ref(f.ring_slot);
      subs_[i].held[{f.ring_slot, seq}] = mono_ns();
    } else if (res == IoResult::kAgain) {
      ++sub_skipped_;  // a slow subscriber misses frames; the fast path never waits
      log_.warn("subscriber_skipped", {{"seq", seq}});
    } else {
      drop_sub(i, "send failed");
      continue;
    }
    ++i;
  }
}

void Adapter::subs_read() {
  std::vector<uint8_t> buf;
  for (size_t i = 0; i < subs_.size();) {
    bool dropped = false;
    for (;;) {
      const auto res = seq_recv(subs_[i].fd, buf);
      if (res == IoResult::kAgain) break;
      if (res != IoResult::kOk) {
        drop_sub(i, "closed");
        dropped = true;
        break;
      }
      try {
        const json m = json::from_cbor(buf);
        if (m.value("t", "") == "RELEASE") {
          const std::pair<uint32_t, uint64_t> k{m.at("ring_slot").get<uint32_t>(),
                                                m.at("seq").get<uint64_t>()};
          auto it = subs_[i].held.find(k);
          if (it != subs_[i].held.end()) {  // a late release after revocation is ignored
            subs_[i].held.erase(it);
            unref(k.first);
          }
        }
      } catch (const std::exception&) {
        log_.warn("subscriber_bad_message", {});
      }
    }
    if (!dropped) ++i;
  }
}

void Adapter::subs_deadlines() {
  const uint64_t now = mono_ns();
  for (auto& s : subs_) {
    for (auto it = s.held.begin(); it != s.held.end();) {
      if (now - it->second > frame_deadline_ns_) {
        const auto [slot, seq] = it->first;
        it = s.held.erase(it);
        ++revoked_;
        log_.warn("subscriber_revoked", {{"code", "OE-ADPT-REVOKE"}, {"slot", slot},
                                         {"seq", seq}, {"deadline_ms", frame_deadline_ns_ / 1'000'000ull}});
        seq_send(s.fd, json::to_cbor(json{{"t", "REVOKED"}, {"ring_slot", slot}, {"seq", seq}}));
        unref(slot);
      } else {
        ++it;
      }
    }
  }
}

void Adapter::drop_sub(size_t i, const char* why) {
  for (const auto& [k, t] : subs_[i].held) unref(k.first);
  ::close(subs_[i].fd);
  subs_.erase(subs_.begin() + static_cast<std::ptrdiff_t>(i));
  log_.info("subscriber_dropped", {{"reason", why}, {"subscribers", subs_.size()}});
}

// ---------------------------------------------------------------- lifecycle / HK

void Adapter::on_stop() {
  // Seal what is open so the L0 writer can close its segments; wait briefly for answers.
  std::set<uint64_t> open_acqs;
  for (const auto& [key, seg] : segs_) {
    if (seg.open_queued && !seg.sealed) open_acqs.insert(key.second);
  }
  for (auto a : open_acqs) enqueue_seal(a, "shutdown");
  const uint64_t until = mono_ns() + 1'000'000'000ull;
  while ((!queue_.empty() || !inflight_.empty()) && l0_fd_ >= 0 && mono_ns() < until) {
    l0_pump();
    ::usleep(1000);
  }
  if (!queue_.empty() || !inflight_.empty()) {
    log_.warn("l0_unflushed_at_stop", {{"queued", queue_.size()}, {"inflight", inflight_.size()}});
  }
  for (auto& s : subs_) ::close(s.fd);
  if (l0_fd_ >= 0) ::close(l0_fd_);
  if (sub_listen_fd_ >= 0) {
    ::close(sub_listen_fd_);
    ::unlink(sub_path_.c_str());
  }
}

std::optional<uint64_t> Adapter::mission_time_ns() {
  if (!tm_.valid) return std::nullopt;
  return tm_.mission_now(mono_ns());
}

json Adapter::hk_fields() {
  uint32_t held = 0;
  for (auto c : refs_) held += (c > 0);
  json producer_age_ms = nullptr;
  bool producer_alive = false;
  if (ring_) {
    const uint64_t hb = ring_->ctrl()->producer_heartbeat_ns.load(std::memory_order_acquire);
    const uint64_t now = mono_ns();
    if (hb != 0) {
      const uint64_t age = now > hb ? now - hb : 0;
      producer_age_ms = age / 1'000'000ull;
      producer_alive = age < producer_stale_ns_;
    }
  }
  return {{"stream", stream_},
          {"ring_attached", ring_ != nullptr},
          {"producer_alive", producer_alive},
          {"producer_age_ms", producer_age_ms},
          {"retiring", retiring_},
          {"slots_reclaimed", slots_reclaimed_},
          {"rings_replaced", rings_replaced_},
          {"frames_discarded", frames_discarded_},
          {"fill", ring_ ? static_cast<double>(ring_->outstanding()) / ring_->slot_count() : 0.0},
          {"held_slots", held},
          {"frames", frames_},
          {"gaps", gaps_},
          {"missing_blocks", missing_},
          {"crc_errors", crc_errors_},
          {"orphans", orphans_},
          {"truncated", truncated_},
          {"l0_connected", l0_fd_ >= 0},
          {"l0_queued", queue_.size()},
          {"l0_inflight", inflight_.size()},
          {"l0_acked", l0_acked_},
          {"l0_errors", l0_errors_},
          {"segments_sealed", segments_sealed_},
          {"subscribers", subs_.size()},
          {"sub_revoked", revoked_},
          {"sub_skipped", sub_skipped_},
          {"time_valid", tm_.valid}};
}

}  // namespace oe
