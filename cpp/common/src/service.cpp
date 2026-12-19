#include "oe/service.hpp"

#include <unistd.h>

#include <csignal>
#include <ctime>

#include "oe/config.hpp"

namespace oe {

namespace {
volatile std::sig_atomic_t g_stop = 0;
void handle_stop(int) { g_stop = 1; }

// Sleep up to `ms`, but wake early if a stop signal arrives. Returns true if
// interrupted by the stop flag.
bool interruptible_sleep_ms(long ms) {
  struct timespec req { ms / 1000, (ms % 1000) * 1'000'000L };
  struct timespec rem {};
  while (nanosleep(&req, &rem) == -1) {
    if (g_stop) return true;
    req = rem;  // EINTR from a non-stop signal: finish the remaining time
  }
  return g_stop != 0;
}
}  // namespace

Service::Service(std::string component)
    : log_(component), component_(std::move(component)) {
  const std::string hk_addr = env_str("OE_HK_ADDR", "127.0.0.1:52001");
  hk_ = std::make_unique<HkEmitter>(component_, hk_addr);
}

int Service::run() {
  struct sigaction sa {};
  sa.sa_handler = handle_stop;
  sigemptyset(&sa.sa_mask);
  sa.sa_flags = 0;  // no SA_RESTART: we want nanosleep to return on signal
  sigaction(SIGTERM, &sa, nullptr);
  sigaction(SIGINT, &sa, nullptr);

  log_.info("service_start", {{"pid", static_cast<int64_t>(::getpid())}, {"mode", mode_}});
  on_start();

  uint64_t heartbeat = 0;
  const long hk_period_ms = env_long("OE_HK_PERIOD_MS", 1000);
  while (!g_stop) {
    on_tick(heartbeat);
    if (!hk_->send(mode_, heartbeat)) {
      log_.warn("hk_send_failed", {{"heartbeat", heartbeat}});
    }
    ++heartbeat;
    if (interruptible_sleep_ms(hk_period_ms)) break;
  }

  on_stop();
  log_.info("service_stop", {{"heartbeats", heartbeat}, {"reason", "signal"}});
  return 0;
}

}  // namespace oe
