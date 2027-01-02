// oe-adapter-{sar,msi} — C2 adapter (BRIEF §6.3), shared by both sensors.
//
// Per block taken from the stream's ring (C1):
//   * verify CRC32C — a failed block is KEPT and flagged crc_error;
//   * check seq — a gap sets gap_before, logs OE-ADPT-GAP; blocks are never stitched over it;
//   * map fpga_time_ns -> mission time via the FC time service (offset/drift);
//   * route CAL/NOISE blocks to their own stream ids (10/11);
//   * attach the active acq_id (outside every acquisition window -> orphan, kept);
//   * publish the frame to the L0 writer (store adapter socket, §6.4 ops open_segment /
//     append_frame / seal_segment, ring shm fd passed with SCM_RIGHTS) and to live
//     subscribers (adapter subscriber socket).
// A ring slot goes back to the FPGA only when every holder released it (refcount). The
// adapter never waits on a consumer: an unreachable or slow L0 writer just keeps slots
// held, so the FPGA drops (counted) — the only place data may be dropped (BRIEF §4.2).
// A live subscriber holding a frame past frame_deadline_ms has its reference revoked.
#pragma once
#include <cstdint>
#include <deque>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <string>
#include <utility>
#include <vector>

#include <nlohmann/json.hpp>

#include "oe/block.h"
#include "oe/fc.hpp"
#include "oe/frame.h"
#include "oe/service.hpp"
#include "oe/shm_ring.hpp"

namespace oe {

// Pure per-block C2 logic (unit-tested without sockets or shm).
struct BlockClassifier {
  uint32_t sensor_stream_id = 0;
  double line_ns = 0;  // ns per line at the current rate_scale
  std::optional<uint64_t> last_seq;

  struct Result {
    oe_frame_hdr_t frame{};
    bool gap = false;
    uint64_t missing = 0;  // seq numbers skipped before this block
    bool crc_error = false;
    bool truncated = false;
    bool orphan = false;
    bool end_of_acq = false;
  };

  // `payload` is the bytes after the header actually present in the slot.
  Result classify(const oe_block_hdr_t& h, const uint8_t* payload, uint32_t present_len,
                  const TimeModel& tm, const std::vector<AcqCmd>& acqs);
  static uint64_t expected_payload(const oe_block_hdr_t& h);
};

class Adapter : public Service {
 public:
  explicit Adapter(std::string component);

 protected:
  void on_start() override;
  void on_poll(long budget_ms) override;
  void on_stop() override;
  nlohmann::json hk_fields() override;
  std::optional<uint64_t> mission_time_ns() override;

 private:
  using SegKey = std::pair<uint32_t, uint64_t>;  // (frame stream_id, acq_id)
  enum class OpKind { kOpen, kAppend, kSeal };
  struct Op {
    OpKind kind;
    SegKey key;
    oe_frame_hdr_t frame{};
    uint64_t offset = 0;  // payload offset in the ring shm
    uint32_t slot = 0;
    std::string reason;
  };
  struct Segment {
    std::optional<uint64_t> id;
    bool open_queued = false;
    bool sealed = false;
  };
  struct Sub {
    int fd = -1;
    std::map<std::pair<uint32_t, uint64_t>, uint64_t> held;  // (slot, seq) -> mono ns
  };

  void try_attach_ring();
  // Ring fault handling (docs/memory_utilization.md §8).
  void try_reclaim();                  // return slots a crashed previous adapter leaked
  void check_ring();                   // has the producer re-created or removed the ring?
  void begin_retire(const char* why);  // drain and seal what the old ring delivered
  void finish_retire(bool forced);     // then drop it and attach the new one
  void handle_fc(const nlohmann::json& msg);
  void process_block(const oe_cq_entry_t& e);
  void ref(uint32_t slot) { ++refs_.at(slot); }
  void unref(uint32_t slot);
  void enqueue_seal(uint64_t acq_id, const std::string& reason);
  void check_windows();

  void l0_pump();
  void l0_connect();
  void l0_disconnect(const char* why);
  bool l0_send(const Op& op);
  void l0_read();

  void subs_accept();
  void subs_deliver(const oe_frame_hdr_t& f, uint64_t offset, uint64_t seq);
  void subs_read();
  void subs_deadlines();
  void drop_sub(size_t i, const char* why);

  nlohmann::json cfg_;
  std::string stream_;
  std::string mode_name_;
  std::string shm_name_;
  std::string l0_path_;
  std::string sub_path_;
  uint64_t frame_deadline_ns_ = 0;
  uint64_t seal_grace_ns_ = 0;
  uint64_t reconnect_ns_ = 0;
  uint64_t ring_check_ns_ = 0;        // how often check_ring() runs
  uint64_t retire_timeout_ns_ = 0;    // longest wait for the old ring's frames to drain
  uint64_t producer_stale_ns_ = 0;    // producer heartbeat older than this: not alive (HK)

  TimeModel tm_;
  std::vector<AcqCmd> acqs_;
  std::set<uint64_t> sealed_acqs_;
  BlockClassifier cls_;
  int fc_fd_ = -1;

  std::unique_ptr<ShmRing> ring_;
  uint64_t next_attach_try_ = 0;
  std::vector<uint32_t> refs_;
  bool reclaim_pending_ = false;
  bool reclaim_deferred_logged_ = false;
  uint64_t next_reclaim_try_ = 0;
  uint64_t next_ring_check_ = 0;
  bool retiring_ = false;
  uint64_t retire_deadline_ = 0;

  // L0 writer connection.
  int l0_fd_ = -1;
  uint64_t next_connect_try_ = 0;
  uint64_t next_req_ = 1;
  std::deque<Op> queue_;
  std::map<uint64_t, Op> inflight_;
  std::map<SegKey, Segment> segs_;
  bool open_inflight_ = false;

  // Live subscribers.
  int sub_listen_fd_ = -1;
  std::vector<Sub> subs_;

  // Counters (HK).
  uint64_t frames_ = 0, gaps_ = 0, missing_ = 0, crc_errors_ = 0, orphans_ = 0,
           truncated_ = 0, l0_acked_ = 0, l0_errors_ = 0, revoked_ = 0, sub_skipped_ = 0,
           segments_sealed_ = 0, slots_reclaimed_ = 0, rings_replaced_ = 0,
           frames_discarded_ = 0;
};

}  // namespace oe
