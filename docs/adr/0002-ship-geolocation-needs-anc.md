# ADR 0002 — ship_detect reports lat/lon only once ancillary geometry exists

- **Status:** proposed at M5 (for review)
- **Brief:** §8 `ship_detect`: "pixel → lat/lon from geometry"; §6.11 FC bridge (ANC products)

## Context

Turning a quick-look pixel into lat/lon needs the platform position and attitude at the
acquisition time. In the brief these come from ANC products that the FC bridge inside
`oe-supervisor` records around each acquisition. That bridge does not exist yet, so no
acquisition has ANC. The only other source of a reference point is the scene generator's
fixed tangent-plane origin (13.0° N, 80.0° E), and onboard code must not read that.

## Decision

At M5, every detection carries its quick-look pixel (`az`, `rg`, peak and centroid), its
along-track offset from the scene centre, and its slant range, all from the instrument
constants. `lat` and `lon` are `null`, and `det.ships` / `alert.ship` carry the quality flag
`geolocation_unavailable`. No position is invented.

## Consequences

- The §8 acceptance (recall ≥ 0.9, ≤ 1 false alarm; 0 alerts on empty sea) is in pixels and
  is met: 12/12, 0 false alarms, 0 detections on `sar_empty_sea`.
- Once the FC bridge records `anc.orbit` / `anc.attitude`, `ship_detect` adds them as
  companion inputs (resolved by type for the acquisition), computes lat/lon, and drops the
  flag. The console map (M7) depends on this.
