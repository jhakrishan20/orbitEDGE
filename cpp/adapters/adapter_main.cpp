// oe-adapter-{sar,msi} — shared adapter base (BRIEF §5.1, C2 in §6.3).
// M0: a heartbeating skeleton shared by both adapter executables. The default
// component name is set per-target via OE_ADAPTER_DEFAULT; the supervisor may
// override it with OE_COMPONENT. C2 frame processing arrives in M2.
#include "oe/config.hpp"
#include "oe/service.hpp"

#ifndef OE_ADAPTER_DEFAULT
#define OE_ADAPTER_DEFAULT "oe-adapter"
#endif

int main() {
  oe::Service svc(oe::env_str("OE_COMPONENT", OE_ADAPTER_DEFAULT));
  return svc.run();
}
