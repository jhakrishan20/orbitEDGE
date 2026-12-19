# Dev keys (gitignored)

Development-only keys live here and are **never committed** (`.gitignore` tracks only this
README). They are generated on first build by the signing tooling (M4):

- `policy_ed25519` / `policy_ed25519.pub` — Ed25519 keypair used by `tools/sign-policy` to sign
  the mission policy and by the ground gateway to verify manifests (BRIEF §6.5, §6.8, §6.10).
- `cmd_hmac.key` — HMAC-SHA256 key standing in for command-link authentication (BRIEF §6.10).

These are **dev-only stand-ins** for real flight key management. Generation happens in M4;
M0 only reserves the directory.
