// OrbitEdge frozen contracts — shared identifiers and vocabulary (BRIEF §6.2–6.12).
// Numeric ids/kinds/flags are wire values used in the binary headers; the string
// constants are CBOR map values (op names, product levels, message types, ...).
// Mirrored in py/orbitedge/contracts/ids.py.
#pragma once
#include <cstdint>

namespace oe {

// --- Stream ids (BRIEF §6.3) ---
enum StreamId : uint32_t {
  OE_STREAM_SAR0 = 1,       // SAR sensor
  OE_STREAM_MSI0 = 2,       // MSI sensor
  OE_STREAM_SAR0_CAL = 10,  // SAR calibration (split out by the adapter)
  OE_STREAM_SAR0_NOISE = 11,
};

// --- Block kinds (BRIEF §6.2 block header `kind`) ---
enum BlockKind : uint16_t {
  OE_BK_SAR_ECHO = 1,
  OE_BK_SAR_CAL = 2,
  OE_BK_SAR_NOISE = 3,
  OE_BK_MSI_LINES = 4,
};

// --- Block flags (BRIEF §6.2 block header `flags`) ---
enum BlockFlags : uint16_t {
  OE_BF_END_OF_ACQUISITION = 1u << 0,
};

// --- Frame kinds (BRIEF §6.3 frame header `kind`) ---
enum FrameKind : uint8_t {
  OE_FK_SAR_ECHO_BLOCK = 1,
  OE_FK_SAR_CAL = 2,
  OE_FK_SAR_NOISE = 3,
  OE_FK_MSI_LINE_BLOCK = 4,
};

// --- Sample formats (BRIEF §6.3 frame header `sample_fmt`) ---
enum SampleFmt : uint8_t {
  OE_SF_BAQ4 = 1,        // SAR: 4-bit I + 4-bit Q, block-float
  OE_SF_U12_IN_U16 = 2,  // MSI: 12-bit DN in 16-bit little-endian
};

// --- Frame quality flags (BRIEF §6.3 frame header `quality_flags`) ---
enum QualityFlags : uint32_t {
  OE_QF_GAP_BEFORE = 1u << 0,
  OE_QF_CRC_ERROR = 1u << 1,
  OE_QF_ORPHAN = 1u << 2,
  OE_QF_TRUNCATED = 1u << 3,
};

// --- Product levels (BRIEF §6.5) — CBOR string values ---
inline constexpr const char* OE_LEVEL_L0 = "L0";
inline constexpr const char* OE_LEVEL_ANC = "ANC";
inline constexpr const char* OE_LEVEL_CAL = "CAL";
inline constexpr const char* OE_LEVEL_L1 = "L1";
inline constexpr const char* OE_LEVEL_FUSED = "FUSED";
inline constexpr const char* OE_LEVEL_DERIVED = "DERIVED";
inline constexpr const char* OE_LEVEL_LOG = "LOG";
inline constexpr const char* OE_LEVEL_SCRATCH = "SCRATCH";

// --- Retention classes (BRIEF §6.7) ---
inline constexpr const char* OE_RC_R0 = "R0";
inline constexpr const char* OE_RC_R1 = "R1";
inline constexpr const char* OE_RC_R2 = "R2";
inline constexpr const char* OE_RC_R3 = "R3";
inline constexpr const char* OE_RC_R4 = "R4";

// --- Lifecycle states (BRIEF §6.7) ---
inline constexpr const char* OE_ST_STAGING = "STAGING";
inline constexpr const char* OE_ST_STORED = "STORED";
inline constexpr const char* OE_ST_QUEUED = "QUEUED";
inline constexpr const char* OE_ST_TRANSMITTING = "TRANSMITTING";
inline constexpr const char* OE_ST_TRANSMITTED = "TRANSMITTED";
inline constexpr const char* OE_ST_ACKED = "ACKED";
inline constexpr const char* OE_ST_EVICTABLE = "EVICTABLE";
inline constexpr const char* OE_ST_DELETED = "DELETED";
inline constexpr const char* OE_ST_QUARANTINED = "QUARANTINED";

// --- Pressure levels (BRIEF §6.7) ---
inline constexpr const char* OE_PRESSURE_GREEN = "green";
inline constexpr const char* OE_PRESSURE_AMBER = "amber";
inline constexpr const char* OE_PRESSURE_RED = "red";
inline constexpr const char* OE_PRESSURE_BLACK = "black";

// --- Downlink packet types (BRIEF §6.10) ---
inline constexpr const char* OE_PKT_CHUNK = "CHUNK";
inline constexpr const char* OE_PKT_MANIFEST = "MANIFEST";
inline constexpr const char* OE_PKT_EOF = "EOF";

// --- Telecommand types (BRIEF §6.10) ---
inline constexpr const char* OE_TC_ACK = "ACK";
inline constexpr const char* OE_TC_NAK = "NAK";
inline constexpr const char* OE_TC_PIN = "PIN";
inline constexpr const char* OE_TC_UNPIN = "UNPIN";
inline constexpr const char* OE_TC_DELETE = "DELETE";
inline constexpr const char* OE_TC_POLICY = "POLICY";

// --- Flight-computer ICD message types (BRIEF §6.11) ---
inline constexpr const char* OE_FC_TIME = "TIME";
inline constexpr const char* OE_FC_ORBIT = "ORBIT";
inline constexpr const char* OE_FC_ATTITUDE = "ATTITUDE";
inline constexpr const char* OE_FC_ACQ_CMD = "ACQ_CMD";
inline constexpr const char* OE_FC_CONTACT_PLAN = "CONTACT_PLAN";
inline constexpr const char* OE_FC_MODE = "MODE";
inline constexpr const char* OE_FC_TC = "TC";
inline constexpr const char* OE_FC_HK = "HK";
inline constexpr const char* OE_FC_REQ_NO_L0_ACQ = "REQ_NO_L0_ACQ";
inline constexpr const char* OE_FC_REFUSE_ACQ = "REFUSE_ACQ";

// --- Modes (BRIEF §6.11 MODE) ---
inline constexpr const char* OE_MODE_IDLE = "IDLE";
inline constexpr const char* OE_MODE_IMAGING = "IMAGING";
inline constexpr const char* OE_MODE_PROCESSING = "PROCESSING";
inline constexpr const char* OE_MODE_DOWNLINK = "DOWNLINK";
inline constexpr const char* OE_MODE_SAFE = "SAFE";

}  // namespace oe
