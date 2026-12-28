#include "oe/stored/fsutil.hpp"

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <stdexcept>

namespace oe::store {

namespace {
std::runtime_error sys_err(const std::string& what) {
  return std::runtime_error(what + ": " + std::strerror(errno));
}
}  // namespace

void fsync_fd(int fd, const std::string& what) {
  if (::fsync(fd) != 0) throw sys_err("fsync " + what);
}

void fsync_path(const std::string& path) {
  const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) throw sys_err("open for fsync " + path);
  const int rc = ::fsync(fd);
  const int err = errno;
  ::close(fd);
  if (rc != 0) {
    errno = err;
    throw sys_err("fsync " + path);
  }
}

void mkdirs(const std::string& path) {
  std::error_code ec;
  std::filesystem::create_directories(path, ec);
  if (ec) throw std::runtime_error("mkdir " + path + ": " + ec.message());
}

std::string parent_dir(const std::string& path) {
  const auto p = std::filesystem::path(path).parent_path().string();
  return p.empty() ? "." : p;
}

void atomic_write(const std::string& path, const std::vector<uint8_t>& data) {
  const std::string tmp = path + ".tmp";
  const int fd = ::open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
  if (fd < 0) throw sys_err("open " + tmp);
  size_t off = 0;
  while (off < data.size()) {
    const ssize_t n = ::write(fd, data.data() + off, data.size() - off);
    if (n < 0) {
      ::close(fd);
      throw sys_err("write " + tmp);
    }
    off += static_cast<size_t>(n);
  }
  fsync_fd(fd, tmp);
  ::close(fd);
  if (::rename(tmp.c_str(), path.c_str()) != 0) throw sys_err("rename " + tmp);
  fsync_path(parent_dir(path));
}

std::vector<uint8_t> read_file(const std::string& path) {
  const int fd = ::open(path.c_str(), O_RDONLY | O_CLOEXEC);
  if (fd < 0) throw sys_err("open " + path);
  std::vector<uint8_t> out;
  uint8_t buf[65536];
  for (;;) {
    const ssize_t n = ::read(fd, buf, sizeof(buf));
    if (n < 0) {
      ::close(fd);
      throw sys_err("read " + path);
    }
    if (n == 0) break;
    out.insert(out.end(), buf, buf + n);
  }
  ::close(fd);
  return out;
}

bool exists(const std::string& path) {
  struct stat st {};
  return ::stat(path.c_str(), &st) == 0;
}

uint64_t file_size(const std::string& path) {
  struct stat st {};
  if (::stat(path.c_str(), &st) != 0) throw sys_err("stat " + path);
  return static_cast<uint64_t>(st.st_size);
}

void durable_rename(const std::string& from, const std::string& to) {
  if (::rename(from.c_str(), to.c_str()) != 0) throw sys_err("rename " + from + " -> " + to);
  fsync_path(parent_dir(to));
  if (parent_dir(from) != parent_dir(to)) fsync_path(parent_dir(from));
}

void fault_point(const char* name) {
  static const char* target = std::getenv("OE_FAULT_CRASH_POINT");
  if (!target || std::strcmp(target, name) != 0) return;
  static long remaining = [] {
    const char* n = std::getenv("OE_FAULT_CRASH_NTH");
    return n ? std::atol(n) : 1L;
  }();
  if (--remaining <= 0) ::raise(SIGKILL);
}

}  // namespace oe::store
