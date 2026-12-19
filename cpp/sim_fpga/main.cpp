// oe-sim-fpga — sim payload FPGA / PCIe DMA (BRIEF §5.1).
// M0: a heartbeating skeleton. Scene replay into shm rings (C1) arrives in M2.
#include "oe/config.hpp"
#include "oe/service.hpp"

int main() {
  oe::Service svc(oe::env_str("OE_COMPONENT", "oe-sim-fpga"));
  return svc.run();
}
