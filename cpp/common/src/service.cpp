#include "oe/service.hpp"

#include <unistd.h>

#include <atomic>
#include <csignal>
#include <ctime>

#include "oe/config.hpp"
#include "oe/time.hpp"

namespace oe {

namespace {
volatile std::sig_atomic_t g_stop = 0;
void handle_stop(int) { g_stop = 1; }
}  // namespace

bool stop_requested() { return g_stop != 0; }

bool interruptible_sleep_ms(long ms) {
  if (ms <= 0) return g_stop != 0;
  struct timespec req { ms / 1000, (ms % 1000) * 1'000'000L };
  struct timespec rem {};
  while (nanosleep(&req, &rem) == -1) {
    if (g_stop) return true;
    req = rem;  // EINTR from a non-stop signal: finish the remaining time
  }
  return g_stop != 0;
}

Service::Service(std::string component)
    : log_(component), component_(std::move(component)) {
  const std::string hk_addr = env_str("OE_HK_ADDR", "127.0.0.1:52001");
  hk_ = std::make_unique<HkEmitter>(component_, hk_addr);
}

int Service::run() {
  struct sigaction sa {};
  sa.sa_handler = handle_stop;
  sigemptyset(&sa.sa_mask);
  sa.sa_flags = 0;  // no SA_RESTART: we want sleeps/polls to return on signal
  sigaction(SIGTERM, &sa, nullptr);
  sigaction(SIGINT, &sa, nullptr);
  std::signal(SIGPIPE, SIG_IGN);

  log_.info("service_start", {{"pid", static_cast<int64_t>(::getpid())}, {"mode", mode_}});
  on_start();

  uint64_t heartbeat = 0;
  const uint64_t period_ns = static_cast<uint64_t>(env_long("OE_HK_PERIOD_MS", 1000)) * 1'000'000ull;
  uint64_t next_hk = mono_ns();
  while (!g_stop) {
    const uint64_t now = mono_ns();
    if (now >= next_hk) {
      on_tick(heartbeat);
      const auto mt = mission_time_ns();
      log_.set_mission_time(mt);
      if (!hk_->send(mode_, heartbeat, mt, hk_fields())) {
        log_.warn("hk_send_failed", {{"heartbeat", heartbeat}});
      }
      ++heartbeat;
      next_hk += period_ns;
      if (next_hk <= now) next_hk = now + period_ns;  // fell behind: don't burst
    }
    const uint64_t t = mono_ns();
    const long budget_ms = next_hk > t ? static_cast<long>((next_hk - t) / 1'000'000ull) : 0;
    on_poll(budget_ms);
  }

  on_stop();
  log_.info("service_stop", {{"heartbeats", heartbeat}, {"reason", "signal"}});
  return 0;
}

}  // namespace oe
