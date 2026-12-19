// oe-contracts — a small C++ side for cross-language contract tests (BRIEF §6, M1).
// Subcommands read/write to stdin/stdout so pytest can drive the C++ encoder/decoder
// and compare against the Python mirrors.
//
//   layout                 print struct sizes/offsets as JSON (text)
//   emit-block|emit-frame  write a canonical binary header to stdout
//   echo-block|echo-frame  read a binary header from stdin, parse into the struct,
//                          write it back out (byte-identical iff the layout matches)
//   emit-hk|emit-time|emit-chunk   write a canonical CBOR message to stdout
//   echo-cbor              read a CBOR value from stdin, decode, re-encode, write out
//
// Canonical values are duplicated in tests/unit/test_contracts_roundtrip.py.
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "oe/api_ops.h"
#include "oe/block.h"
#include "oe/frame.h"
#include "oe/ids.h"
#include "oe/ring.h"

using json = nlohmann::json;

namespace {

std::vector<uint8_t> read_all_stdin() {
  std::vector<uint8_t> buf;
  uint8_t tmp[4096];
  size_t n;
  while ((n = std::fread(tmp, 1, sizeof(tmp), stdin)) > 0) buf.insert(buf.end(), tmp, tmp + n);
  return buf;
}

void write_all_stdout(const void* p, size_t n) { std::fwrite(p, 1, n, stdout); }

oe::oe_block_hdr_t canonical_block() {
  oe::oe_block_hdr_t b{};
  b.magic = oe::OE_BLOCK_MAGIC;
  b.version = oe::OE_BLOCK_VERSION;
  b.stream_id = oe::OE_STREAM_SAR0;
  b.seq = 42;
  b.fpga_time_ns = 123456789;
  b.payload_len = 4096;
  b.drops_since_last = 3;
  b.kind = oe::OE_BK_SAR_ECHO;
  b.flags = oe::OE_BF_END_OF_ACQUISITION;
  b.lines = 256;
  b.samples_or_px = 4096;
  b.bands = 1;
  b.first_line_index = 512;
  b.crc32c = 0xDEADBEEFu;
  for (uint8_t i = 0; i < 16; ++i) b.reserved[i] = i;
  return b;
}

oe::oe_frame_hdr_t canonical_frame() {
  oe::oe_frame_hdr_t f{};
  f.stream_id = oe::OE_STREAM_MSI0;
  f.kind = oe::OE_FK_MSI_LINE_BLOCK;
  f.sample_fmt = oe::OE_SF_U12_IN_U16;
  f.reserved = 0;
  f.t_start_ns = 1000;
  f.t_end_ns = 2000;
  f.seq_first = 10;
  f.seq_last = 20;
  f.dims[0] = 2048;
  f.dims[1] = 128;
  f.dims[2] = 7;
  f.acq_id = 0xAABBCCDDull;
  f.quality_flags = oe::OE_QF_CRC_ERROR;
  f.payload_bytes = 65536;
  f.ring_slot = 7;
  f.time_base_version = 1;
  return f;
}

int cmd_layout() {
  auto block = json{
      {"size", sizeof(oe::oe_block_hdr_t)},
      {"offsets",
       {{"magic", offsetof(oe::oe_block_hdr_t, magic)},
        {"version", offsetof(oe::oe_block_hdr_t, version)},
        {"stream_id", offsetof(oe::oe_block_hdr_t, stream_id)},
        {"seq", offsetof(oe::oe_block_hdr_t, seq)},
        {"fpga_time_ns", offsetof(oe::oe_block_hdr_t, fpga_time_ns)},
        {"payload_len", offsetof(oe::oe_block_hdr_t, payload_len)},
        {"drops_since_last", offsetof(oe::oe_block_hdr_t, drops_since_last)},
        {"kind", offsetof(oe::oe_block_hdr_t, kind)},
        {"flags", offsetof(oe::oe_block_hdr_t, flags)},
        {"lines", offsetof(oe::oe_block_hdr_t, lines)},
        {"samples_or_px", offsetof(oe::oe_block_hdr_t, samples_or_px)},
        {"bands", offsetof(oe::oe_block_hdr_t, bands)},
        {"first_line_index", offsetof(oe::oe_block_hdr_t, first_line_index)},
        {"crc32c", offsetof(oe::oe_block_hdr_t, crc32c)},
        {"reserved", offsetof(oe::oe_block_hdr_t, reserved)}}}};
  auto frame = json{
      {"size", sizeof(oe::oe_frame_hdr_t)},
      {"offsets",
       {{"stream_id", offsetof(oe::oe_frame_hdr_t, stream_id)},
        {"kind", offsetof(oe::oe_frame_hdr_t, kind)},
        {"sample_fmt", offsetof(oe::oe_frame_hdr_t, sample_fmt)},
        {"reserved", offsetof(oe::oe_frame_hdr_t, reserved)},
        {"t_start_ns", offsetof(oe::oe_frame_hdr_t, t_start_ns)},
        {"t_end_ns", offsetof(oe::oe_frame_hdr_t, t_end_ns)},
        {"seq_first", offsetof(oe::oe_frame_hdr_t, seq_first)},
        {"seq_last", offsetof(oe::oe_frame_hdr_t, seq_last)},
        {"dims", offsetof(oe::oe_frame_hdr_t, dims)},
        {"acq_id", offsetof(oe::oe_frame_hdr_t, acq_id)},
        {"quality_flags", offsetof(oe::oe_frame_hdr_t, quality_flags)},
        {"payload_bytes", offsetof(oe::oe_frame_hdr_t, payload_bytes)},
        {"ring_slot", offsetof(oe::oe_frame_hdr_t, ring_slot)},
        {"time_base_version", offsetof(oe::oe_frame_hdr_t, time_base_version)}}}};
  auto ring = json{
      {"size", sizeof(oe::oe_ring_ctrl_t)},
      {"max_slots", oe::OE_MAX_SLOTS},
      {"cq_entry_size", sizeof(oe::oe_cq_entry_t)},
      {"offsets",
       {{"magic", offsetof(oe::oe_ring_ctrl_t, magic)},
        {"slot_size", offsetof(oe::oe_ring_ctrl_t, slot_size)},
        {"free_head", offsetof(oe::oe_ring_ctrl_t, free_head)},
        {"free_tail", offsetof(oe::oe_ring_ctrl_t, free_tail)},
        {"cq_head", offsetof(oe::oe_ring_ctrl_t, cq_head)},
        {"cq_tail", offsetof(oe::oe_ring_ctrl_t, cq_tail)},
        {"blocks_produced", offsetof(oe::oe_ring_ctrl_t, blocks_produced)}}}};
  json out{{"block", block}, {"frame", frame}, {"ring", ring},
           {"block_magic", oe::OE_BLOCK_MAGIC}, {"ring_magic", oe::OE_RING_MAGIC}};
  const std::string s = out.dump();
  write_all_stdout(s.data(), s.size());
  return 0;
}

int cmd_emit_block() {
  auto b = canonical_block();
  write_all_stdout(&b, sizeof(b));
  return 0;
}
int cmd_echo_block() {
  auto in = read_all_stdin();
  if (in.size() != sizeof(oe::oe_block_hdr_t)) return 2;
  oe::oe_block_hdr_t b{};
  std::memcpy(&b, in.data(), sizeof(b));
  write_all_stdout(&b, sizeof(b));
  return 0;
}
int cmd_emit_frame() {
  auto f = canonical_frame();
  write_all_stdout(&f, sizeof(f));
  return 0;
}
int cmd_echo_frame() {
  auto in = read_all_stdin();
  if (in.size() != sizeof(oe::oe_frame_hdr_t)) return 2;
  oe::oe_frame_hdr_t f{};
  std::memcpy(&f, in.data(), sizeof(f));
  write_all_stdout(&f, sizeof(f));
  return 0;
}

void emit_cbor(const json& j) {
  const auto buf = json::to_cbor(j);
  write_all_stdout(buf.data(), buf.size());
}

int cmd_emit_hk() {
  emit_cbor(json{{"component", "oe-contracts"},
                 {"pid", 1234},
                 {"mode", oe::OE_MODE_IMAGING},
                 {"heartbeat", 99},
                 {"ts_wall_ns", 777},
                 {"ts_mission_ns", 555},
                 {"fields", {{"k", 1}}}});
  return 0;
}
int cmd_emit_time() {
  emit_cbor(json{{"t", oe::OE_FC_TIME},
                 {"mission_time_ns", 1735689600000000000ull},
                 {"time_base_version", 1},
                 {"fpga_offset_ns", -500},
                 {"fpga_drift_ppm", 12.5},
                 {"rate", 20.0}});
  return 0;
}
int cmd_emit_chunk() {
  json::binary_t data{std::vector<uint8_t>{1, 2, 3, 4}};
  emit_cbor(json{{"t", oe::OE_PKT_CHUNK},
                 {"product_id", 0x1122334455667788ull},
                 {"pass_id", 7},
                 {"idx", 3},
                 {"total", 10},
                 {"len", 4},
                 {"crc32c", 0xABCDu},
                 {"data", data}});
  return 0;
}
int cmd_echo_cbor() {
  auto in = read_all_stdin();
  json j = json::from_cbor(in);
  emit_cbor(j);
  return 0;
}

}  // namespace

int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr, "usage: oe-contracts <layout|emit-*|echo-*>\n");
    return 2;
  }
  const std::string cmd = argv[1];
  if (cmd == "layout") return cmd_layout();
  if (cmd == "emit-block") return cmd_emit_block();
  if (cmd == "echo-block") return cmd_echo_block();
  if (cmd == "emit-frame") return cmd_emit_frame();
  if (cmd == "echo-frame") return cmd_echo_frame();
  if (cmd == "emit-hk") return cmd_emit_hk();
  if (cmd == "emit-time") return cmd_emit_time();
  if (cmd == "emit-chunk") return cmd_emit_chunk();
  if (cmd == "echo-cbor") return cmd_echo_cbor();
  std::fprintf(stderr, "unknown command: %s\n", cmd.c_str());
  return 2;
}
