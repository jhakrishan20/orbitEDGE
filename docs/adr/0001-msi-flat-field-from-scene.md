# ADR 0001 — msi_l1 estimates the flat-field from the scene, not from a CAL table

- **Status:** proposed at M5 (for review)
- **Brief:** §8 `msi_l1`: "flat-field (PRNU table from CAL)"; §7.2 MSI scene content

## Context

The brief has `msi_l1` take its per-pixel gain (PRNU) table from a CAL product. The MSI
simulator (`oe-scenegen`, frozen at M1 with byte-identical scene hashes) has no MSI
calibration stream: its scenes contain only `MSI_LINES` blocks. It also draws the PRNU from
each scene's own seed, so `msi_coast_cloudy` and `msi_coast_clear` have different gain
patterns. No fixed table can match both. And onboard code may not read the simulator's
internals or the truth (§0.5).

## Decision

`msi_l1` estimates the column gains from the scene itself (on-orbit relative calibration).
In a pushbroom imager every pixel in a column comes from the same detector element.
For each line, the plugin divides each pixel by the mean of its 8 neighbours on either side.
It takes the median of that ratio over all lines (this rejects lines where an edge crosses
the window), pools all 7 bands (they share the detector line), and inverts the neighbour
averaging by fixed-point iteration. This recovers the stripe frequencies. The slowly
varying part of the gain cannot be told apart from the scene, and is left at 1.

The dark offsets and the band line delays stay as sensor characterisation values in the
plugin config, versioned by `cal_version` (`sim-msi-char-1`). They are constant across
scenes, like a ground-measured characterisation would be.

## Consequences

- Measured on both scenes: column stripes are reduced 9.1–13.2× (acceptance: ≥ 5×). The
  metric is the column std of L1 divided by the noise-free scene, so scene structure does
  not count as stripes.
- If a later sensor model emits an MSI CAL stream (flat-field captures), `msi_l1` can take
  the table from it. The pipeline already resolves companion inputs by type, so the change
  is local to the plugin.
- Alternatives rejected: changing the simulator to add an MSI CAL stream would change the
  M1 scene hashes (gate evidence). Reading the PRNU from the generator would break the
  ground-truth rule.
