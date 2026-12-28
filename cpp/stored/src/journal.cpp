#include "oe/stored/journal.hpp"

#include <dirent.h>
#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <stdexcept>

#include "oe/cbor_canon.hpp"
#include "oe/crc32c.hpp"
#include "oe/stored/fsutil.hpp"

namespace oe::store {

Journal::Journal(std::string dir, uint64_t max_file_bytes)
    : dir_(std::move(dir)), max_bytes_(max_file_bytes) {}

Journal::~Journal() {
  if (fd_ >= 0) ::close(fd_);
}

std::string Journal::path_for(int index) const {
  char name[32];
  std::snprintf(name, sizeof(name), "wal-%06d.log", index);
  return dir_ + "/" + name;
}

std::vector<uint8_t> Journal::frame(const nlohmann::json& rec) {
  const auto body = cbor_canonical(rec);
  const auto len = static_cast<uint32_t>(body.size());
  const uint32_t crc = crc32c(body.data(), body.size());
  std::vector<uint8_t> out(8 + body.size());
  std::memcpy(out.data(), &len, 4);
  std::memcpy(out.data() + 4, &crc, 4);
  std::memcpy(out.data() + 8, body.data(), body.size());
  return out;
}

Journal::ReplayStats Journal::open_and_replay(
    const std::function<void(const nlohmann::json&)>& fn) {
  mkdirs(dir_);
  std::vector<int> files;
  if (DIR* d = ::opendir(dir_.c_str())) {
    while (auto* e = ::readdir(d)) {
      int n = 0;
      if (std::sscanf(e->d_name, "wal-%d.log", &n) == 1) files.push_back(n);
    }
    ::closedir(d);
  }
  std::sort(files.begin(), files.end());

  ReplayStats st;
  bool stop = false;
  for (size_t fi = 0; fi < files.size(); ++fi) {
    const std::string path = path_for(files[fi]);
    if (stop) {  // anything after a corrupt record is unreachable history
      st.dropped_bytes += file_size(path);
      ::unlink(path.c_str());
      continue;
    }
    const auto data = read_file(path);
    ++st.files;
    size_t off = 0;
    while (off < data.size()) {
      uint32_t len = 0, crc = 0;
      bool ok = off + 8 <= data.size();
      if (ok) {
        std::memcpy(&len, data.data() + off, 4);
        std::memcpy(&crc, data.data() + off + 4, 4);
        ok = off + 8 + len <= data.size() && crc32c(data.data() + off + 8, len) == crc;
      }
      nlohmann::json rec;
      if (ok) {
        try {
          rec = nlohmann::json::from_cbor(data.begin() + static_cast<long>(off) + 8,
                                          data.begin() + static_cast<long>(off + 8 + len));
        } catch (const std::exception&) {
          ok = false;
        }
      }
      if (!ok) {
        // First bad record: cut the file here; later files are dropped above.
        st.truncated_tail = true;
        st.dropped_bytes += data.size() - off;
        if (::truncate(path.c_str(), static_cast<off_t>(off)) != 0) {
          throw std::runtime_error("journal truncate " + path + ": " + std::strerror(errno));
        }
        fsync_path(path);
        stop = true;
        break;
      }
      fn(rec);
      ++st.records;
      off += 8 + len;
    }
  }
  if (stop) fsync_path(dir_);
  open_file(files.empty() ? 1 : files.back());
  return st;
}

void Journal::open_file(int index) {
  if (fd_ >= 0) ::close(fd_);
  index_ = index;
  const std::string path = path_for(index);
  const bool fresh = !exists(path);
  fd_ = ::open(path.c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
  if (fd_ < 0) throw std::runtime_error("journal open " + path + ": " + std::strerror(errno));
  size_ = file_size(path);
  if (fresh) fsync_path(dir_);
}

void Journal::append(const nlohmann::json& rec, bool sync) {
  const auto buf = frame(rec);
  if (size_ > 0 && size_ + buf.size() > max_bytes_) {
    fsync_fd(fd_, "journal");
    open_file(index_ + 1);
  }
  size_t off = 0;
  while (off < buf.size()) {
    const ssize_t n = ::write(fd_, buf.data() + off, buf.size() - off);
    if (n < 0) {
      if (errno == EINTR) continue;
      throw std::runtime_error(std::string("journal write: ") + std::strerror(errno));
    }
    off += static_cast<size_t>(n);
  }
  size_ += buf.size();
  ++written_;
  if (sync) fsync_fd(fd_, "journal");
}

}  // namespace oe::store
