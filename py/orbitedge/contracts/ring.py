"""Python mirror of C1 ring constants (contracts/include/oe/ring.h, BRIEF §6.1).

The ring control block is used C++<->C++ (sim FPGA producer, adapter consumer); Python
only needs the constants and the field offsets, which tests validate against the C++
`oe-contracts layout` output. The single-writer atomics are each on their own 64-byte
cache line.
"""
OE_RING_MAGIC = 0x4F45524E  # "OERN"
OE_RING_VERSION = 1
OE_MAX_SLOTS = 256
CQ_ENTRY_SIZE = 16

# Offsets validated against C++ in tests (the atomics are 64-aligned).
OFFSETS = {
    "magic": 0,
    "slot_size": 16,
    "free_head": 64,
    "free_tail": 128,
    "cq_head": 1216,
    "cq_tail": 1280,
    "blocks_produced": 5440,
}
