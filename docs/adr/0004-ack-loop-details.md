# ADR 0004 — Ack loop: TC bridge placement, probes, late ACKs, link status

- **Status:** proposed at M6 (for review)
- **Brief:** §6.7 (states), §6.10 (resume, NAK, ack timeout), §6.11 (TC, ICD), §5.2 (data flow)

## Context

§6.10 fixes the packets and the rules: NAK, resume from a bitmap, ack timeout, never delete.
It leaves several mechanisms open. This ADR records how each was filled in.

## Decisions

1. **The TC → ground_cmd bridge lives in `oe-downlink`.** The FC routes `TC {tc}` to it. It
   verifies the HMAC and then acts:
   - ACK: `set_state ACKED` with the product hash, on its own `ground_cmd` connection.
   - NAK: handled by the downlink itself, since it is downlink state.
   - PIN / UNPIN / DELETE / POLICY: the matching store ops.

   This keeps NAK, ACK and the transfer state in one process. The two roles stay separate
   store connections.
2. **Ack timeout sends a probe, not a full resend.** After `ack_timeout_passes` without an
   ACK, the product goes back to `QUEUED` and the next pass sends only MANIFEST + EOF. The
   ground answers with an ACK if it has everything, or a NAK naming exactly what is missing.
   After `max_retries` probes the product stays `TRANSMITTED` and is flagged in HK
   (`ack_overdue`). It is never deleted.
3. **`NAK` with `missing: []` means "send the manifest (and EOF) again".** The ground sends it
   when it has every chunk but no usable manifest. A bad signature triggers the same request.
4. **Late ACKs are accepted.** The store now lets `ground_cmd` move `STORED`, `QUEUED` or
   `TRANSMITTING` to `ACKED`, not only `TRANSMITTED`. It still requires the matching hash. A
   genuine ACK can arrive after an ack timeout or a pass end has re-queued the product.
5. **`LINK_STATUS {up, pass_id}`.** The link sends this to the FC, which relays it to
   `oe-downlink`. It stands in for the transceiver's lock indication, so the downlink stops
   transmitting during a cut instead of sending into the void. Chunks lost in flight at the
   moment of the cut are recovered by NAK.
6. **Repairs go next.** Chunks named in a NAK are queued ahead of the rest of the pass. They
   are small, and the product can then be ACKed and freed.
7. **Ack-timeout values come from the signed policy**, through `usage().downlink` (CR-5).

## Consequences

- §6.11 gains one message type (`LINK_STATUS`), requested as a contract change in the M6
  gate report (CR-6).
- I6 holds by construction: the downlink never deletes. Only ACKs (hash-checked), policy
  rules and authenticated DELETE remove products, as in M4.
