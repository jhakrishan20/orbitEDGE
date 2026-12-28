// oe-adapter-{sar,msi} entry point. Both executables share the Adapter (adapter.cpp);
// the default component name is set per target via OE_ADAPTER_DEFAULT, and the stream
// it serves comes from config (adapter.stream). The supervisor may override the name
// with OE_COMPONENT.
#include <cstdio>

#include "oe/adapters/adapter.hpp"
#include "oe/config.hpp"

#ifndef OE_ADAPTER_DEFAULT
#define OE_ADAPTER_DEFAULT "oe-adapter"
#endif

int main() {
  const std::string name = oe::env_str("OE_COMPONENT", OE_ADAPTER_DEFAULT);
  try {
    oe::Adapter svc(name);
    return svc.run();
  } catch (const std::exception& e) {
    oe::Logger(name).error("fatal", {{"error", e.what()}});
    return 2;
  }
}
