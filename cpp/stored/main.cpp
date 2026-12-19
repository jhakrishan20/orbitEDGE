// oe-stored — product store: the only writer to the store directory (BRIEF §4, §6.4).
// M0: a heartbeating skeleton. L0 writer, commit, journal, index, recovery and the
// UDS/CBOR API arrive in M3.
#include "oe/config.hpp"
#include "oe/service.hpp"

int main() {
  oe::Service svc(oe::env_str("OE_COMPONENT", "oe-stored"));
  return svc.run();
}
