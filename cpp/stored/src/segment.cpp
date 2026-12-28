#include "oe/stored/segment.hpp"

#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <stdexcept>

#include "oe/crc32c.hpp"
#include "oe/ids.h"
#include "oe/stored/fsutil.hpp"

namespace oe::store {

uint32_t idx_entry_crc(const IdxEntry& e) { return crc32c(&e, offsetof(IdxEntry, entry_crc)); }

void SegmentStats::add(const IdxEntry& e, uint64_t tbv) {
  if (frames == 0) {
    seq_first = e.seq_first;
    t_start = e.t_start;
  }
  seq_last = e.seq_last;
  t_start = std::min(t_start, e.t_start);
  t_end = std::max(t_end, e.t_end);
  flags |= e.flags;
  gaps += (e.flags & OE_QF_GAP_BEFORE) ? 1 : 0;
  crc_errors += (e.flags & OE_QF_CRC_ERROR) ? 1 : 0;
  bytes = e.offset + record_size(e.len);
  if (tbv) time_base_version = tbv;
  ++frames;
}

namespace {
std::runtime_error sys_err(const std::string& what) {
  return std::runtime_error(what + ": " + std::strerror(errno));
}
}  // namespace

SegmentWriter::SegmentWriter(std::string bin_path, std::string idx_path, bool o_direct)
    : bin_path_(std::move(bin_path)), idx_path_(std::move(idx_path)) {
  const int base = O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC;
  if (o_direct) {
    bin_fd_ = ::open(bin_path_.c_str(), base | O_DIRECT, 0644);
    o_direct_ = bin_fd_ >= 0;
  }
  if (bin_fd_ < 0) bin_fd_ = ::open(bin_path_.c_str(), base, 0644);
  if (bin_fd_ < 0) throw sys_err("open " + bin_path_);
  idx_fd_ = ::open(idx_path_.c_str(), base | O_APPEND, 0644);
  if (idx_fd_ < 0) throw sys_err("open " + idx_path_);
}

SegmentWriter::~SegmentWriter() {
  if (bin_fd_ >= 0) ::close(bin_fd_);
  if (idx_fd_ >= 0) ::close(idx_fd_);
  std::free(bounce_);
}

void SegmentWriter::reopen_buffered() {
  ::close(bin_fd_);
  bin_fd_ = ::open(bin_path_.c_str(), O_WRONLY | O_CLOEXEC);
  if (bin_fd_ < 0) throw sys_err("reopen " + bin_path_);
  o_direct_ = false;
}

void SegmentWriter::write_all(const uint8_t* p, size_t n, uint64_t off) {
  size_t done = 0;
  while (done < n) {
    const ssize_t w = ::pwrite(bin_fd_, p + done, n - done, static_cast<off_t>(off + done));
    if (w < 0) {
      if (errno == EINTR) continue;
      if (errno == EINVAL && o_direct_) {  // the filesystem refused direct I/O after all
        reopen_buffered();
        continue;
      }
      throw sys_err("write " + bin_path_);
    }
    done += static_cast<size_t>(w);
  }
}

bool SegmentWriter::append(const oe_frame_hdr_t& f, const uint8_t* payload, uint32_t len) {
  if (have_seq_ && f.seq_first <= stats_.seq_last) {
    ++dups_;
    return false;
  }
  const uint64_t rec = record_size(len);
  if (rec > bounce_cap_) {
    std::free(bounce_);
    bounce_ = nullptr;
    if (posix_memalign(reinterpret_cast<void**>(&bounce_), kRecordAlign, rec) != 0) {
      throw std::runtime_error("posix_memalign failed");
    }
    bounce_cap_ = rec;
  }
  std::memcpy(bounce_, &f, sizeof(f));
  std::memcpy(bounce_ + sizeof(f), payload, len);
  std::memset(bounce_ + sizeof(f) + len, 0, rec - sizeof(f) - len);
  write_all(bounce_, rec, off_);
  fault_point("seg.after_append_bin");

  IdxEntry e{};
  e.offset = off_;
  e.seq_first = f.seq_first;
  e.seq_last = f.seq_last;
  e.t_start = f.t_start_ns;
  e.t_end = f.t_end_ns;
  e.len = len;
  e.flags = f.quality_flags;
  e.crc32c = crc32c(payload, len);
  e.entry_crc = idx_entry_crc(e);
  if (::write(idx_fd_, &e, sizeof(e)) != static_cast<ssize_t>(sizeof(e))) {
    throw sys_err("write " + idx_path_);
  }
  sha_.update(bounce_, rec);
  off_ += rec;
  stats_.add(e, f.time_base_version);
  have_seq_ = true;
  return true;
}

void SegmentWriter::start_writeback() {
  if (!o_direct_) ::sync_file_range(bin_fd_, 0, 0, SYNC_FILE_RANGE_WRITE);
}

Sha256Digest SegmentWriter::seal() {
  fsync_fd(bin_fd_, bin_path_);
  fsync_fd(idx_fd_, idx_path_);
  return sha_.final();
}

std::vector<IdxEntry> SegmentWriter::read_index(const std::string& idx_path) {
  const auto raw = read_file(idx_path);
  std::vector<IdxEntry> out(raw.size() / sizeof(IdxEntry));
  if (!out.empty()) std::memcpy(out.data(), raw.data(), out.size() * sizeof(IdxEntry));
  return out;
}

SegmentWriter::Recovered SegmentWriter::recover(const std::string& bin_path,
                                                const std::string& idx_path) {
  Recovered r;
  std::vector<IdxEntry> entries = exists(idx_path) ? read_index(idx_path) : std::vector<IdxEntry>{};
  const uint64_t idx_bytes = exists(idx_path) ? file_size(idx_path) : 0;
  const uint64_t bin_bytes = exists(bin_path) ? file_size(bin_path) : 0;
  const int fd = ::open(bin_path.c_str(), O_RDWR | O_CREAT | O_CLOEXEC, 0644);
  if (fd < 0) throw sys_err("open " + bin_path);

  std::vector<uint8_t> buf;
  uint64_t expect_off = 0;
  for (const auto& e : entries) {
    if (idx_entry_crc(e) != e.entry_crc || e.offset != expect_off) break;
    const uint64_t rec = record_size(e.len);
    if (e.offset + rec > bin_bytes) break;
    buf.resize(rec);
    if (::pread(fd, buf.data(), rec, static_cast<off_t>(e.offset)) != static_cast<ssize_t>(rec)) break;
    oe_frame_hdr_t h{};
    std::memcpy(&h, buf.data(), sizeof(h));
    if (h.seq_first != e.seq_first || h.payload_bytes != e.len ||
        crc32c(buf.data() + sizeof(h), e.len) != e.crc32c) {
      break;
    }
    r.stats.add(e, h.time_base_version);
    expect_off += rec;
    ++r.kept;
  }
  r.dropped_entries = entries.size() - r.kept;
  const uint64_t keep_bin = expect_off;
  r.dropped_bytes = (bin_bytes - std::min(bin_bytes, keep_bin)) +
                    (idx_bytes - std::min(idx_bytes, r.kept * sizeof(IdxEntry)));
  if (::ftruncate(fd, static_cast<off_t>(keep_bin)) != 0) {
    ::close(fd);
    throw sys_err("truncate " + bin_path);
  }
  fsync_fd(fd, bin_path);
  if (exists(idx_path)) {
    if (::truncate(idx_path.c_str(), static_cast<off_t>(r.kept * sizeof(IdxEntry))) != 0) {
      ::close(fd);
      throw sys_err("truncate " + idx_path);
    }
    fsync_path(idx_path);
  }
  // Hash what remains.
  Sha256 h;
  buf.resize(1 << 20);
  uint64_t off = 0;
  while (off < keep_bin) {
    const auto n = static_cast<size_t>(std::min<uint64_t>(buf.size(), keep_bin - off));
    if (::pread(fd, buf.data(), n, static_cast<off_t>(off)) != static_cast<ssize_t>(n)) {
      ::close(fd);
      throw sys_err("read " + bin_path);
    }
    h.update(buf.data(), n);
    off += n;
  }
  ::close(fd);
  r.sha256 = h.final();
  r.stats.bytes = keep_bin;
  return r;
}

}  // namespace oe::store
