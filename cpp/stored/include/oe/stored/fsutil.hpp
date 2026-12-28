// oe-stored: filesystem helpers for the commit protocol (BRIEF §6.6) and fault points.
#pragma once
#include <cstdint>
#include <string>
#include <vector>

namespace oe::store {

// fsync a path (file or directory). Throws on failure.
void fsync_path(const std::string& path);
void fsync_fd(int fd, const std::string& what);
void mkdirs(const std::string& path);
// Write bytes to `path` via <path>.tmp + fsync + rename + fsync(parent).
void atomic_write(const std::string& path, const std::vector<uint8_t>& data);
std::vector<uint8_t> read_file(const std::string& path);
bool exists(const std::string& path);
uint64_t file_size(const std::string& path);  // throws if missing
std::string parent_dir(const std::string& path);
// rename + fsync of both parent directories.
void durable_rename(const std::string& from, const std::string& to);

// Fault injection for the crash suites (BRIEF §12 "faults"): when the environment names
// this point (OE_FAULT_CRASH_POINT) the process SIGKILLs itself on the Nth hit
// (OE_FAULT_CRASH_NTH, default 1). Zero cost otherwise beyond a string compare.
void fault_point(const char* name);

}  // namespace oe::store
