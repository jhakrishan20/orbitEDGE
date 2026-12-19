"""Python mirror of contracts/include/oe/api_ops.h (store API, BRIEF §6.4)."""
from __future__ import annotations

# --- Op names ---
OP_OPEN_SEGMENT = "open_segment"
OP_APPEND_FRAME = "append_frame"
OP_SEAL_SEGMENT = "seal_segment"
OP_BEGIN_PRODUCT = "begin_product"
OP_COMMIT = "commit"
OP_ABORT = "abort"
OP_PUT_ANCILLARY = "put_ancillary"
OP_QUERY = "query"
OP_OPEN = "open"
OP_SUBSCRIBE = "subscribe"
OP_SET_STATE = "set_state"
OP_SET_PRIORITY = "set_priority"
OP_TAG_ACQUISITION = "tag_acquisition"
OP_PIN = "pin"
OP_UNPIN = "unpin"
OP_DELETE = "delete"
OP_APPLY_POLICY = "apply_policy"
OP_USAGE = "usage"

OPS = (
    OP_OPEN_SEGMENT, OP_APPEND_FRAME, OP_SEAL_SEGMENT, OP_BEGIN_PRODUCT, OP_COMMIT,
    OP_ABORT, OP_PUT_ANCILLARY, OP_QUERY, OP_OPEN, OP_SUBSCRIBE, OP_SET_STATE,
    OP_SET_PRIORITY, OP_TAG_ACQUISITION, OP_PIN, OP_UNPIN, OP_DELETE, OP_APPLY_POLICY,
    OP_USAGE,
)

# --- Error codes ---
ERR_PERM = "E_PERM"
ERR_NOENT = "E_NOENT"
ERR_EXISTS = "E_EXISTS"
ERR_HASH = "E_HASH"
ERR_NOSPACE = "E_NOSPACE"
ERR_STATE = "E_STATE"
ERR_POLICY = "E_POLICY"
ERR_INTERNAL = "E_INTERNAL"

ERRORS = (
    ERR_PERM, ERR_NOENT, ERR_EXISTS, ERR_HASH, ERR_NOSPACE, ERR_STATE, ERR_POLICY,
    ERR_INTERNAL,
)

# --- Socket roles ---
ROLES = (
    "adapter", "plugin", "pipeline", "downlink", "ground_cmd", "supervisor", "console_ro",
)
