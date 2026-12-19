// OrbitEdge frozen contract — store API ops, errors and roles (BRIEF §6.4).
// CBOR string values for the UDS/SOCK_SEQPACKET store API. Request {op, req_id, ...},
// response {req_id, ok, err?, ...}. Mirrored in py/orbitedge/contracts/api_ops.py.
#pragma once
#include "oe/ids.h"

namespace oe {

// --- Op names ---
inline constexpr const char* OE_OP_OPEN_SEGMENT = "open_segment";      // adapter
inline constexpr const char* OE_OP_APPEND_FRAME = "append_frame";      // adapter
inline constexpr const char* OE_OP_SEAL_SEGMENT = "seal_segment";      // adapter
inline constexpr const char* OE_OP_BEGIN_PRODUCT = "begin_product";    // plugin, pipeline
inline constexpr const char* OE_OP_COMMIT = "commit";                  // plugin, pipeline
inline constexpr const char* OE_OP_ABORT = "abort";                    // plugin, pipeline
inline constexpr const char* OE_OP_PUT_ANCILLARY = "put_ancillary";    // supervisor (FC bridge)
inline constexpr const char* OE_OP_QUERY = "query";                    // all
inline constexpr const char* OE_OP_OPEN = "open";                      // all
inline constexpr const char* OE_OP_SUBSCRIBE = "subscribe";            // all
inline constexpr const char* OE_OP_SET_STATE = "set_state";            // downlink, ground_cmd
inline constexpr const char* OE_OP_SET_PRIORITY = "set_priority";      // pipeline, ground_cmd
inline constexpr const char* OE_OP_TAG_ACQUISITION = "tag_acquisition";  // pipeline
inline constexpr const char* OE_OP_PIN = "pin";                        // ground_cmd
inline constexpr const char* OE_OP_UNPIN = "unpin";                    // ground_cmd
inline constexpr const char* OE_OP_DELETE = "delete";                  // ground_cmd
inline constexpr const char* OE_OP_APPLY_POLICY = "apply_policy";      // ground_cmd, supervisor
inline constexpr const char* OE_OP_USAGE = "usage";                    // all

// --- Error codes ---
inline constexpr const char* OE_ERR_PERM = "E_PERM";
inline constexpr const char* OE_ERR_NOENT = "E_NOENT";
inline constexpr const char* OE_ERR_EXISTS = "E_EXISTS";
inline constexpr const char* OE_ERR_HASH = "E_HASH";
inline constexpr const char* OE_ERR_NOSPACE = "E_NOSPACE";  // pressure Black or class quota
inline constexpr const char* OE_ERR_STATE = "E_STATE";      // illegal transition
inline constexpr const char* OE_ERR_POLICY = "E_POLICY";
inline constexpr const char* OE_ERR_INTERNAL = "E_INTERNAL";

// --- Socket roles (one socket per role, BRIEF §6.4) ---
inline constexpr const char* OE_ROLE_ADAPTER = "adapter";
inline constexpr const char* OE_ROLE_PLUGIN = "plugin";
inline constexpr const char* OE_ROLE_PIPELINE = "pipeline";
inline constexpr const char* OE_ROLE_DOWNLINK = "downlink";
inline constexpr const char* OE_ROLE_GROUND_CMD = "ground_cmd";
inline constexpr const char* OE_ROLE_SUPERVISOR = "supervisor";
inline constexpr const char* OE_ROLE_CONSOLE_RO = "console_ro";

}  // namespace oe
