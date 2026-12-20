# Dev keys (gitignored)

Development-only keys live here and are **never committed** (`.gitignore` tracks only this
README). They are generated on first use:

- `policy_ed25519` / `policy_ed25519.pub` — Ed25519 seed (32 B, mode 0600) + public key.
  `make policy` (`python -m orbitedge.tools.sign_policy`) creates them if absent and signs
  `config/policy/mission-policy.yaml` into `build/policy/mission-policy.signed.cbor`; oe-stored
  verifies every policy against the `.pub` (BRIEF §6.8).
- `onboard_ed25519` / `onboard_ed25519.pub` — the store's manifest-signing key, created by
  oe-stored on first start when `store.dev_keygen` is set (dev only; BRIEF §6.5).
- `cmd_hmac.key` — HMAC-SHA256 key standing in for command-link authentication (BRIEF §6.10).
  Arrives with the ground command path (M6).

These are **dev-only stand-ins** for real flight key management.
