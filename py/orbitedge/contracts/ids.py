"""Python mirror of contracts/include/oe/ids.h (BRIEF §6.2–6.12)."""
from __future__ import annotations

# --- Stream ids (§6.3) ---
OE_STREAM_SAR0 = 1
OE_STREAM_MSI0 = 2
OE_STREAM_SAR0_CAL = 10
OE_STREAM_SAR0_NOISE = 11

# --- Block kinds (§6.2) ---
OE_BK_SAR_ECHO = 1
OE_BK_SAR_CAL = 2
OE_BK_SAR_NOISE = 3
OE_BK_MSI_LINES = 4

# --- Block flags (§6.2) ---
OE_BF_END_OF_ACQUISITION = 1 << 0

# --- Frame kinds (§6.3) ---
OE_FK_SAR_ECHO_BLOCK = 1
OE_FK_SAR_CAL = 2
OE_FK_SAR_NOISE = 3
OE_FK_MSI_LINE_BLOCK = 4

# --- Sample formats (§6.3) ---
OE_SF_BAQ4 = 1
OE_SF_U12_IN_U16 = 2

# --- Frame quality flags (§6.3) ---
OE_QF_GAP_BEFORE = 1 << 0
OE_QF_CRC_ERROR = 1 << 1
OE_QF_ORPHAN = 1 << 2
OE_QF_TRUNCATED = 1 << 3

# --- Product levels (§6.5) ---
LEVELS = ("L0", "ANC", "CAL", "L1", "FUSED", "DERIVED", "LOG", "SCRATCH")

# --- Retention classes (§6.7) ---
RETENTION_CLASSES = ("R0", "R1", "R2", "R3", "R4")

# --- Lifecycle states (§6.7) ---
STATES = (
    "STAGING", "STORED", "QUEUED", "TRANSMITTING", "TRANSMITTED",
    "ACKED", "EVICTABLE", "DELETED", "QUARANTINED",
)

# --- Pressure levels (§6.7) ---
PRESSURE = ("green", "amber", "red", "black")

# --- Downlink packet types (§6.10) ---
PKT_CHUNK = "CHUNK"
PKT_MANIFEST = "MANIFEST"
PKT_EOF = "EOF"

# --- Telecommand types (§6.10) ---
TC_ACK = "ACK"
TC_NAK = "NAK"
TC_PIN = "PIN"
TC_UNPIN = "UNPIN"
TC_DELETE = "DELETE"
TC_POLICY = "POLICY"

# --- Flight-computer ICD message types (§6.11) ---
FC_TIME = "TIME"
FC_ORBIT = "ORBIT"
FC_ATTITUDE = "ATTITUDE"
FC_ACQ_CMD = "ACQ_CMD"
FC_CONTACT_PLAN = "CONTACT_PLAN"
FC_MODE = "MODE"
FC_TC = "TC"
FC_HK = "HK"
FC_REQ_NO_L0_ACQ = "REQ_NO_L0_ACQ"
FC_REFUSE_ACQ = "REFUSE_ACQ"

# --- Modes (§6.11) ---
MODES = ("IDLE", "IMAGING", "PROCESSING", "DOWNLINK", "SAFE")
