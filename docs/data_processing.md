# Data processing: from raw data to products and detections

How OrbitEdge turns raw sensor data into an image, and how plugins then run over that image to
find clouds and ships. It also covers **which Jetson libraries** do the work and **which models**
are used for inference. File formats are in [interface_contract.md](interface_contract.md) §9–10.
Where products are kept is in [storage.md](storage.md). Memory use is in
[memory_utilization.md](memory_utilization.md).

Code: [py/orbitedge/pipeline/](../py/orbitedge/pipeline/) (`oe-pipeline`: triggers, steps,
limits), [plugins/](../plugins/) (the algorithms), [py/orbitedge/sdk/](../py/orbitedge/sdk/)
(what a plugin sees: inputs, outputs, GPU shim). Config:
[config/pipelines/](../config/pipelines/) and
[config/services/oe-pipeline.yaml](../config/services/oe-pipeline.yaml).

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The two chains](#2-the-two-chains)
3. [What raw data looks like](#3-what-raw-data-looks-like)
4. [SAR: from echoes to an image](#4-sar-from-echoes-to-an-image)
5. [MSI: from raw lines to an image](#5-msi-from-raw-lines-to-an-image)
6. [How a plugin runs](#6-how-a-plugin-runs)
7. [Inference: what the detectors do](#7-inference-what-the-detectors-do)
8. [From detection to priority](#8-from-detection-to-priority)
9. [Jetson libraries](#9-jetson-libraries)
10. [Measured results](#10-measured-results)
11. [Not built yet: learned models](#11-not-built-yet-learned-models)
12. [Known limits](#12-known-limits)

---

## 1. At a glance

- **Processing starts by itself.** When the store commits a raw product, `oe-pipeline` runs the
  chain for that sensor. Nobody has to ask for it.
- **Two stages.** First the raw data becomes an image (`sar_quicklook`, `msi_l1`). Then a
  detector plugin reads that image (`ship_detect`, `cloud_screen`).
- **Inference uses classical algorithms, not neural networks.** Ships are found with a CFAR
  detector, clouds with spectral thresholds. There are no trained models or weight files in the
  system today (§7, §11).
- **One step uses the GPU:** SAR focusing, through **CuPy** on CUDA. Every other step runs on the
  CPU with NumPy (§9).
- **The GPU is optional.** The same code runs on NumPy if CuPy is missing. The GPU path has not
  been run on the board yet, so there are no GPU timings.
- **Each step is its own process,** with a time limit and a memory limit. A crash fails one run,
  not the system.
- **Raw data is never modified.** Each step writes a new product that records what it came from.

---

## 2. The two chains

```
 SAR   sar.l0.echo ──► sar_quicklook ──► sar.l1.quicklook ──► ship_detect ──► det.ships
       sar.l0.cal  ──►  (focusing)         (the image)         (inference)    alert.ship
                                                                                  │
                                                                                  ▼
                                                                             prioritiser
                                                                                  ▲
                                                                                  │
 MSI   msi.l0.lines ─► msi_l1 ─────────► msi.l1.toa ────────► cloud_screen ─► mask.cloud
                       (calibration)     msi.l1.rgb_preview    (inference)

       raw (L0)        image formation   image (L1)            detector       result (DERIVED)
```

| Chain | Starts when this is committed | Steps (time limit) |
|---|---|---|
| **`sar_chain`** | `sar.l0.echo` | `sar_quicklook` (180 s) → `ship_detect` (60 s) → `prioritiser` (10 s) |
| **`msi_chain`** | `msi.l0.lines` | `msi_l1` (120 s) → `cloud_screen` (60 s) → `prioritiser` (10 s) |

---

## 3. What raw data looks like

Raw products (L0) are the sensor's own samples, stored as a run of frames. Each frame has an
88-byte header (sequence number, time, dimensions, quality flags) and a payload. The sizes below
are for the simulated scenes used in the demo.

| | SAR (`sar.l0.echo`) | MSI (`msi.l0.lines`) |
|---|---|---|
| **One sample is** | A complex radar echo (I and Q), 4 bits each | A brightness count, 12 bits in a `uint16` |
| **Scene size** | 8192 pulses × 4096 range samples | 4096 lines × 7 bands × 2048 pixels |
| **Raw size** | ~34 MB | ~117 MB |
| **Encoding** | BAQ4: one `float16` scale per 128 samples | None |
| **Can you see the scene in it?** | No. Each target is smeared over many pulses and samples | Roughly, but striped and with the bands out of line |

`sar.l0.cal` comes with each SAR acquisition. It holds a copy of the transmitted pulse (the
**replica**), which focusing needs.

If blocks were lost or damaged on the way in, the image carries a flag: `input_gaps`,
`input_crc_errors` or `input_truncated`.

---

## 4. SAR: from echoes to an image

Plugin: [sar_quicklook](../plugins/sar_quicklook/core.py). This is a **range-Doppler** processor.
It gathers the energy of each target, which is spread across the raw data, back into one point.

```
 BAQ4 bytes ─► 1 decode ─► 2 range ─► 3 azimuth ─► 4 range cell ─► 5 azimuth ─► 6 multilook ─► image
               (CPU)       compress    FFT          migration      compress     + log scale    uint8
                           └───────────────── GPU (CuPy) or CPU (NumPy) ─────────────────┘
```

| Step | What it does | How |
|---|---|---|
| **1. Decode** | Unpacks 4-bit I/Q into complex numbers | Nibble lookup × the block's scale → `complex64` |
| **2. Range compression** | Sharpens targets across the track (range) | FFT of each pulse × the replica's conjugate spectrum (Hamming weighted) → inverse FFT |
| **3. Azimuth FFT** | Moves to the range-Doppler domain, where the next corrections are simple | FFT down each column |
| **4. Range cell migration correction** | Straightens the curve a target draws as the satellite passes it | A phase ramp per Doppler row, calculated at the middle range |
| **5. Azimuth compression** | Sharpens targets along the track (azimuth) | Matched filter for each range, over 70% of the Doppler band → inverse FFT |
| **6. Multilook and scale** | Reduces speckle and fits the image into 8 bits | Mean of 4 azimuth lines; log scale covering 60 dB |

**Result:** `sar.l1.quicklook`, a 2048 × 4096 `uint8` image (~8 MB from ~34 MB of raw data). The
dB scale is stored with it, so a later step can get back to signal strength, up to 8-bit rounding.

The work is done in chunks of 512 rows or columns, so memory stays close to one copy of the echo
data (256 MiB).

---

## 5. MSI: from raw lines to an image

Plugin: [msi_l1](../plugins/msi_l1/core.py). All on the CPU with NumPy.

```
 raw lines ─► 1 assemble ─► 2 dark ─► 3 flat-field ─► 4 register ─► 5 scale ─┬─► msi.l1.toa
              by band       subtract  (stripes)       the bands              └─► msi.l1.rgb_preview
```

| Step | What it does | How |
|---|---|---|
| **1. Assemble** | Puts frames in order as one cube per band | Missing lines stay 0 and the product is flagged |
| **2. Dark subtract** | Removes the signal the sensor gives with no light | One offset per band, from config |
| **3. Flat-field** | Removes vertical stripes caused by uneven detectors | Gain per column, estimated from the scene itself ([ADR 0001](adr/0001-msi-flat-field-from-scene.md)) |
| **4. Register** | Lines the 7 bands up | Undoes the known delay of each band (0, 12, … 72 lines) |
| **5. Scale** | Converts counts to a top-of-atmosphere reflectance proxy | Divides by full scale (4095) |

**Results**

| Product | What it is | Size |
|---|---|---|
| `msi.l1.toa` | The calibrated image: 7 bands × 4024 lines × 2048 px, `uint16` (reflectance × 10⁴) | ~115 MB |
| `msi.l1.rgb_preview` | A PNG to look at: red, green and blue, every 4th pixel, contrast stretched | 512 × 1006 px |

72 lines are lost at the end of the scene, because not every band covers them after registration.

---

## 6. How a plugin runs

A plugin is a folder with a `plugin.yaml` (inputs, outputs, limits, settings) and a function
`run(ctx)`. `oe-pipeline` runs it; the plugin never talks to the sensors or the disk directly.

```
 oe-stored                    oe-pipeline                       plugin process
     │── committed (raw) ─────────►│                                   │
     │                             │ find the chain for this type      │
     │                             │ wait for the other inputs         │
     │                             │── start: job (CBOR) ─────────────►│ set memory limit
     │                             │                                   │ choose NumPy or CuPy
     │◄────────────────────── open input (read-only) ──────────────────│ map the file
     │                             │                                   │ run(ctx)
     │◄────────────────────── begin_product, write, commit(SHA-256) ───│
     │   check hash, sign manifest │                                   │
     │                             │◄── result: outputs, requests ─────│ exit
     │◄── apply tags, priorities ──│                                   ▼
     │                             │── next step, with those outputs as its inputs
```

| Rule | Value | Why |
|---|---|---|
| **One process per step** | Killed at its time limit | A hung or crashed plugin cannot take the service down |
| **Memory limit** | `mem_mb` in `plugin.yaml` (768 MiB – 3 GiB) | One plugin cannot starve the board. Not applied when a step uses the GPU |
| **Runs at once** | 2 | Keeps memory and CPU bounded |
| **GPU steps at once** | 1 | Two plugins do not compete for GPU memory |
| **Inputs are read-only** | Memory-mapped from the store | No extra copy, and raw data cannot be changed |
| **Plugins only request** | Tags and priorities are applied by `oe-pipeline` | A plugin cannot delete or reorder data on its own |

**Traceable results.** Every product's signed manifest records its inputs (`derived_from`), the
plugin version and a hash of the settings used.

**If a step fails** (error, crash, time limit, memory limit, missing input), nothing half-written
is kept. The failure is stored as a `log.pipeline.step_failed` product, which goes to the ground
with top priority, and the later steps are skipped. The raw data is not touched.

**After a restart,** `oe-pipeline` looks for raw products that were never processed and runs them.

---

## 7. Inference: what the detectors do

| Plugin | Question it answers | Method ("model") | Trained? | Runs on |
|---|---|---|---|---|
| [`ship_detect`](../plugins/ship_detect/core.py) | Where are the ships? | **CA-CFAR** detector + connected components | No | CPU (NumPy) |
| [`cloud_screen`](../plugins/cloud_screen/core.py) | How cloudy is this scene? | **Spectral thresholds** on 4 bands | No | CPU (NumPy) |

Both are fixed formulas with settings in `plugin.yaml`. The same input always gives the same
answer, and every decision can be explained from the numbers.

### Ships: CA-CFAR

A ship is much brighter than the sea around it, but the brightness of the sea varies. CFAR
(constant false-alarm rate) therefore compares each pixel with **its own surroundings** instead
of using one fixed threshold.

```
   ┌───────────────────────────┐
   │  training cells           │   average = brightness of the sea here
   │     ┌───────────────┐     │
   │     │  guard cells  │     │   skipped: the ship itself may spill into them
   │     │      ┌─┐      │     │
   │     │      │█│      │     │   the pixel being tested
   │     │      └─┘      │     │
   │     └───────────────┘     │   detection if   pixel > α × average
   └───────────────────────────┘
        41 × 41 window, 9 × 9 guard area, 1600 training cells
```

1. **Undo the log scale** to get signal power back.
2. **Test every pixel:** detection if `power > α × local mean`. The factor α follows from the
   accepted false-alarm probability `pfa` and the number of training cells `N`:

   ```
   α = N × (pfa^(−1/N) − 1)      N = 1600, pfa = 10⁻⁶   →   α ≈ 13.9  (11.4 dB above the sea)
   ```

3. **Group touching pixels** into one ship (8-connected components).
4. **Measure each ship:** centre, peak, size in pixels, strength over the background (dB),
   distance along the track, and slant range.
5. **Write the results:** `det.ships` always, even with zero ships. `alert.ship` only if there is
   at least one, with a 64 × 64 image chip of each ship.

The window average uses an integral image, so its cost does not depend on the window size.

### Clouds: spectral thresholds

Clouds are bright in blue and look about the same in red and near infrared (NIR). Clear water is
dark in NIR; vegetation is much brighter in NIR than in red. A pixel is cloud if **either** test
passes:

| Test | Rule | Catches |
|---|---|---|
| **Bright** | blue > 0.166 **and** coastal blue > 0.130 | Cloud over land and water |
| **Flat** | NIR > 0.049 **and** NIR / red < 1.2 | Haze or cloud over water; thick cloud over vegetation |

The result is `mask.cloud` (1 bit per pixel) and the **cloud fraction** of the scene. Above 0.6
the plugin asks for the acquisition to be tagged `rejected_scene`.

---

## 8. From detection to priority

Results decide what is sent first. The last step of each chain, `prioritiser`, uses the formula
from the signed mission policy:

```
priority = class base + weight × score + weight × age       (× 0.1 if the scene was rejected)
```

| Result | Score | Effect |
|---|---|---|
| Ships found | 1.0 | The alert is class R0 and leads the pass |
| No ships | 0.0 | The detection result scores 0 |
| Cloud fraction *c* | 1 − *c* | The clearer the scene, the sooner it is sent |
| Cloud above 0.6 | 1 − *c*, tagged `rejected_scene` | Goes last; its raw data is among the first to be evicted when storage runs short |

How the pass is then filled is in [downlink.md](downlink.md) §6.

---

## 9. Jetson libraries

### Used today

| Library | Used for | Where | Status |
|---|---|---|---|
| **CuPy** | NumPy-style arrays on the GPU | `sar_quicklook`, through the [GPU shim](../py/orbitedge/sdk/gpu.py) | Built. **Not yet run on the board** |
| **cuFFT** (part of CUDA) | All FFTs of SAR focusing: range, azimuth and migration correction | Called by CuPy (`xp.fft`) | As above |
| **CUDA runtime** | GPU memory, running kernels, waiting for them to finish | Called by CuPy | As above |
| **ARMv8 CRC instructions** (CPU) | Fast integrity check of every sensor block | [crc32c.hpp](../cpp/common/include/oe/crc32c.hpp), in the C++ services | Built for ARM |
| **NumPy, Pillow** (CPU) | All other processing; PNG previews | Every plugin | In use |

**Not used:** TensorRT, cuDNN, VPI and DeepStream. There is no neural network to run, and the
filters needed are written directly in NumPy/CuPy.

### One code path for CPU and GPU

SAR focusing is written once against a module called `xp`, which is either NumPy or CuPy:

```python
be = ctx.backend                         # chosen when the step starts
cube = be.to_device(cube)                # copy to the GPU (nothing to do on NumPy)
mag  = focus(be.xp, cube, replica, ...)  # xp.fft.fft → cuFFT on the GPU, NumPy's FFT on the CPU
img  = be.to_host(img)                   # copy the result back
```

| `OE_GPU` | Behaviour | Used by |
|---|---|---|
| `off` | Always NumPy | Development (default) |
| `auto` | CuPy if it loads and a CUDA device answers, otherwise NumPy | **The Jetson profile** |
| `on` | CuPy, or fail with an error | Benchmarks, so they cannot fall back unnoticed |

Each quick-look's manifest records which one was used and how long focusing took (`backend`,
`runtime_s`).

**Why only SAR focusing?** It is the slowest step (§10), and almost all of it is FFTs and
per-element multiplications, which suit a GPU.

**CuPy is not installed by OrbitEdge.** Install a build that matches the board's CUDA version
first; the OrbitEdge environment can see system packages. See the
[Jetson README](../deploy/jetson/README.md).

---

## 10. Measured results

Measured on the four synthetic scenes, in the development container (x86-64, NumPy, no GPU). Full
evidence is in the [M5 gate report](gates/M5.md).

**Quality**

| What | Target | Measured |
|---|---|---|
| Ships found (12-ship scene) | ≥ 90% | **12 of 12** |
| False alarms (12-ship scene) | ≤ 1 | **0** |
| Detections on empty sea | 0 | **0** |
| SAR target position | Within 2 px | **0 px** for all 12 |
| Cloud fraction, cloudy scene | Within 0.10 of truth | **0.830** (truth 0.850) |
| Cloud fraction, clear scene | Within 0.10 of truth | **0.092** (truth 0.100) |
| MSI band alignment | 0 lines off | **0 lines** |
| MSI stripe reduction | ≥ 5× | **9.1–13.2×** |

**Cost per scene**

| Step | Time | Peak memory |
|---|---|---|
| `sar_quicklook` | 5.2 s (focusing 4.1–4.4 s) | 481 MB |
| `msi_l1` | 2.4 s | 1.16 GB |
| `ship_detect` | 0.7 s | 0.5 GB |
| `cloud_screen` | 0.4 s | 128 MB |
| `prioritiser` | 0.3 s | 30 MB |

**Jetson timings: _TBD_.** To measure CPU against GPU on the board, run
`sudo scripts/bench-ingest.sh --jetson` with CuPy installed. If CuPy is missing, the report says
so instead of estimating.

---

## 11. Not built yet: learned models

> **Status: not built, and no model has been chosen.** This section describes where a neural
> network would fit. TensorRT and any model runtime would be new dependencies, to be listed in a
> gate report first.

The pipeline does not care how a plugin reaches its answer, so a trained model would be another
plugin with the same inputs and outputs:

```
 on the ground:  train ─► export (ONNX) ─► build a TensorRT engine for the Orin
                                                       │
 onboard:        image (L1) ─► tiles ─► TensorRT on the GPU ─► merge ─► mask.cloud / det.ships
```

| Candidate | Would do | Could help with |
|---|---|---|
| **Cloud segmentation** (small encoder–decoder network) | Replace the thresholds in `cloud_screen` | Snow, sand and sun glint, which are also bright |
| **Ship classifier** (small CNN on the 64 × 64 chips) | Check each CFAR detection | Rejecting rocks, platforms and wakes, while CFAR stays the first filter |

**What it needs**
- **Real training data.** The current scenes are synthetic. A model trained on them would learn
  the simulator, not the Earth.
- **The same tests.** It has to match or beat the numbers in §10, and be tested on real scenes.
- **GPU settings:** `gpu: true` in `plugin.yaml`. The step then shares the single GPU slot with
  SAR focusing and runs without a memory limit.
- **A traceable model file:** its version and hash in the plugin settings, so the manifest shows
  which model gave each answer.

---

## 12. Known limits

| Limit | Effect |
|---|---|
| **Tested on synthetic scenes only** | Accuracy on real data is unknown |
| **GPU path not run on hardware** | No speed-up can be claimed yet |
| **No ship latitude/longitude** | Position is given in pixels, along-track distance and slant range. Products are flagged `geolocation_unavailable` ([ADR 0002](adr/0002-ship-geolocation-needs-anc.md)) |
| **CFAR finds bright objects, not ships as such** | Platforms, rocks or land would be reported too; there is no land mask |
| **Cloud thresholds are tuned to this sensor model** | Snow, bright sand or sun glint could be taken for cloud |
| **SAR geometry is fixed in config** | Speed and near range are nominal values, not the measured orbit |
