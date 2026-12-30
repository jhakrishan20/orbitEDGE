# Image processing: from image to inference

How an image goes from "looks right" to "ready for a model", what a model can then realistically
find in it, and which architectures, classes, libraries and models suit each job. How raw sensor
data becomes an image in the first place, and how plugins run, is in
[data_processing.md](data_processing.md).

Code that exists today: [plugins/](../plugins/) (`msi_l1`, `sar_quicklook`, `cloud_screen`,
`ship_detect`).

> **How to read this page.** Each stage and subject is marked **Built** or **Proposed**. No neural
> network is built or trained yet, and no model has been chosen. Proposed libraries and models
> would be new dependencies, to be listed in a gate report first.

**Contents**
1. [At a glance](#1-at-a-glance)
2. [The images we start from](#2-the-images-we-start-from)
3. [What a pixel can show](#3-what-a-pixel-can-show)
4. [The stages, end to end](#4-the-stages-end-to-end)
5. [Preparing an image for inference](#5-preparing-an-image-for-inference)
6. [What can be inferred](#6-what-can-be-inferred)
7. [What cannot be inferred](#7-what-cannot-be-inferred)
8. [Architecture](#8-architecture)
9. [Classes](#9-classes)
10. [Models](#10-models)
11. [Libraries](#11-libraries)
12. [Training data](#12-training-data)
13. [After the model: from output to product](#13-after-the-model-from-output-to-product)
14. [How to judge a model](#14-how-to-judge-a-model)
15. [Build order and gaps](#15-build-order-and-gaps)

---

## 1. At a glance

- **Resolution decides what is possible.** At 3.6 m per pixel the optical image shows fields,
  roads, buildings and ships. It does not show people, and a parked car is about one pixel.
- **Two sensors, two jobs.** The optical image (MSI) is best for land, crops, water and
  infrastructure. The radar image (SAR) is best for ships and floods, at night and through cloud.
- **An image is not ready for a model as it is.** It has to be masked, scaled the way the model
  was trained, and cut into tiles.
- **One shared network per sensor, several small outputs.** New subjects are added as outputs, not
  as whole new models.
- **Combine answers before combining pixels.** Each sensor's model runs alone; results are then
  matched by place and time.
- **Start with a land-cover map.** It suits this resolution, and public training data exists at a
  similar one.

---

## 2. The images we start from

| | Optical (MSI) | Radar (SAR) |
|---|---|---|
| **Product** | `msi.l1.toa` | `sar.l1.quicklook` |
| **What a pixel holds** | Reflected sunlight in 7 bands | Strength of the radar echo |
| **Detail** | 3.6 m per pixel | Quick-look: about 6 m on the ground |
| **Bands** | PAN, coastal blue, blue, green, red, red edge, NIR | One: X-band |
| **Night, cloud** | No | **Yes** |
| **Looks like** | A photograph | Grainy; metal is bright, calm water is dark |

**Finer images the payload class can offer, not simulated yet:** SAR **spotlight** mode, down to
about 0.9 m over a small area, and **fused** SAR and optical imagery at about 1.8 m. A fused image
looks sharper, but its colour information still comes from 3.6 m pixels.

**Bands that are missing matter too.** There is no short-wave infrared (SWIR) and no thermal band,
which rules out some subjects (§7). PAN has the same resolution as the colour bands, so it cannot
be used to sharpen them.

---

## 3. What a pixel can show

A rule of thumb: an object needs to be about **5 pixels** long to be found reliably, and about
**10 or more** to say what kind it is. Contrast helps: a bright ship on dark sea is easier than a
grey car on a grey road.

| Object | Real size | Pixels at 3.6 m | Pixels at 0.9 m (SAR spotlight) | Verdict |
|---|---|---|---|---|
| Person | 0.5 m | 0.1 | 0.6 | ❌ Not possible |
| Car | 4.5 × 1.8 m | 1.3 × 0.5 | 5 × 2 | ❌ Optical. ⚠️ Spotlight, open areas only |
| Truck | 16 × 2.5 m | 4.4 × 0.7 | 18 × 3 | ⚠️ Hint in optical; better in spotlight |
| Fishing boat | 15 m | 4 | 17 | ⚠️ Found on calm sea; type unknown |
| Airliner | 40 m | 11 | 44 | ✅ Found; rough size class |
| Cargo ship | 200 m | 56 | 222 | ✅ Found, and type likely |
| Major road | 15–30 m wide | 4–8 | 17–33 | ✅ Optical |
| Narrow street | 6 m wide | 1.7 | 7 | ⚠️ Broken lines at best |
| Large building | 50 m | 14 | 56 | ✅ |
| Field | 100 m or more | 28 or more | — | ✅ |

---

## 4. The stages, end to end

```
 1 IMAGE          2 MASK            3 LOCATE         4 NORMALISE      5 TILE
 calibrated  ──►  cloud, shadow, ─► pixel ► lat/lon ─► scale, pick ──► 512 × 512
 or focused       missing data      map grid          bands            with overlap
 (Built)          (cloud: Built)    (Proposed)        (Proposed)       (Proposed)
                                                                          │
      ┌───────────────────────────────────────────────────────────────────┘
      ▼
 6 INFER          7 MERGE           8 CLEAN          9 PRODUCT
 model on    ──►  tiles back to ──► thresholds, ──►  map, objects,
 each tile        one scene         small blobs      labels, alert
 (Proposed)       (Proposed)        (Proposed)       (ships, clouds: Built)
```

Today's two detectors take a shortcut through this: they work on the whole image with fixed
formulas, so they need no normalising or tiling.

---

## 5. Preparing an image for inference

### Optical (MSI)

| Stage | What is done | Why | Status |
|---|---|---|---|
| **Calibrate and register** | Dark level, stripes, band alignment, reflectance scale | The same surface gives the same value in every scene | **Built** (`msi_l1`) |
| **Mask cloud** | Mark cloudy pixels; reject the scene above 60% | A model would otherwise label cloud as snow, sand or roof | **Built** (`cloud_screen`) |
| **Mask shadow and missing lines** | Mark cloud shadow, gaps and saturated pixels | Shadow looks like water | Proposed |
| **Locate** | Give each pixel a latitude and longitude, corrected for terrain | Needed for maps, change detection and fusion | Proposed |
| **Correct for haze** | Turn top-of-atmosphere into surface reflectance | Makes dates comparable; matters most in the blue bands | Proposed |
| **Add indices** | NDVI, NDWI, NDRE (below) | Useful alone, and as extra model inputs | Proposed |
| **Normalise** | `(value − mean) / std` for each band, with the training values | A model fails quietly on differently scaled input | Proposed |
| **Tile** | 512 × 512 px, 64 px overlap | Models take fixed sizes; overlap avoids seams | Proposed |

**Tiling example.** A 4024 × 2048 px scene, moving 448 px at a time, gives 9 × 5 = **45 tiles**.
Tiles that are nearly all cloud are skipped.

**Indices from our bands**

| Index | Formula | Shows |
|---|---|---|
| **NDVI** | (NIR − red) / (NIR + red) | Green vegetation |
| **NDWI** | (green − NIR) / (green + NIR) | Open water |
| **NDRE** | (NIR − red edge) / (NIR + red edge) | Crop condition, once a canopy is dense |

### Radar (SAR)

| Stage | What is done | Why | Status |
|---|---|---|---|
| **Focus and multilook** | Raw echoes to an image | See [data_processing.md](data_processing.md) §4 | **Built** (`sar_quicklook`) |
| **Calibrate** | Brightness to a physical unit (σ⁰), corrected for viewing angle | Scenes become comparable; needed for floods and change | Proposed |
| **Reduce speckle** | Lee filter, or averaging | Grain confuses models. Skip it for small ships: it can erase them | Proposed |
| **Locate** | Side-looking geometry to map position, corrected for terrain | Hills lean towards the radar and cast shadows | Proposed |
| **Mask land** | Coastline mask | Keeps the ship detector off the shore | Proposed |
| **Normalise and tile** | Decibels, clipped to a fixed range; then tiles | Radar brightness spans a very wide range | Proposed |

A model must **not** use the quick-look's 8-bit values directly: the scale is set per scene, so
the same number means different brightness in different images. Convert back to decibels first.

---

## 6. What can be inferred

**Confidence** is our judgement for this resolution and these bands, not a measurement.

### From the optical image

| Subject | What we would get | Method | Confidence |
|---|---|---|---|
| **Land cover** | Class for every pixel | Segmentation | High |
| **Water bodies** | Lakes, rivers, reservoirs and their area | NDWI, segmentation | High |
| **Crops and vegetation** | Field outlines, condition, greenness over time | Indices, segmentation | High. Crop *type* needs several dates |
| **Built-up area** | City extent and growth | Segmentation, change | High |
| **Large buildings** | Footprints | Segmentation | Medium. Small houses merge |
| **Major roads, runways, railways** | Network map | Segmentation, then tracing lines | Medium. Trees and shadows cause breaks |
| **Infrastructure** | Ports, airports, tank farms, solar farms, bridges, dams | Detection, scene label | High for large sites |
| **Large aircraft, ships** | Position, length | Detection | Medium to high |
| **Forest loss, mining, construction** | Changed areas between two dates | Change detection | High for large changes |
| **Burn scars** | Burnt area | Drop in NIR and NDVI between dates | Medium. Severity needs SWIR |
| **Flood extent (clear sky)** | Flooded area | NDWI against a normal date | High, if cloud allows |
| **Algae, muddy water** | Relative maps in coastal and inland water | Band ratios, red edge | Low to medium |

### From the radar image

| Subject | What we would get | Method | Confidence |
|---|---|---|---|
| **Ships** | Position, length, count, day and night | CFAR (**Built**), then a classifier | High at sea; medium near shore |
| **"Dark" ships** | Ships that do not broadcast their position | Match detections with AIS ship reports | High, if AIS data is available |
| **Floods through cloud** | Flooded open ground | Dark, smooth areas against a normal date | High in the open; low in cities and under trees |
| **Oil slicks** | Dark patches on the sea | Segmentation | Medium. Calm water looks alike |
| **Built-up areas, large structures** | Extent, change | Segmentation, change | Medium |
| **Damage after a disaster** | Changed areas, any weather | Change against an earlier image | Medium; same viewing angle needed |
| **Vehicles** (spotlight only) | Rough counts in open car parks or yards | Detection | Low to medium |

### From both

| Subject | How the two help each other |
|---|---|
| **Flood map** | Radar gives the extent under cloud; optical gives the normal land cover |
| **Ship confirmation** | Radar finds it; optical helps tell a ship from a platform or rock |
| **Land cover in cloudy regions** | Radar fills in where the optical image is hidden |
| **Port and site activity** | More frequent looks, because one of the two nearly always works |

---

## 7. What cannot be inferred

| Subject | Why not |
|---|---|
| **People, crowds, faces, licence plates** | Far smaller than a pixel, in every mode. No model can restore detail that was never captured |
| **Parked cars in optical images** | About one pixel |
| **Live traffic** | A satellite passes over in seconds; it cannot keep watching a place |
| **Active fires, heat, temperature** | No thermal band |
| **Burn severity, soil and leaf moisture** | Need SWIR |
| **Reliable cloud against snow** | Normally separated with SWIR. Shape and texture help only partly |
| **Ground sinking by millimetres** | Needs repeat radar passes and the signal's phase, which the quick-look does not keep |
| **Building height** | Not from one ordinary image; shadows give a rough guess |

### Moving vehicles: a special case

Published work does find **moving** vehicles in 3 m imagery. The bands are captured at slightly
different moments, so a moving car leaves a short coloured trail. One study reports a shift of
about 4 pixels at 15 m/s ([Van Etten, 2024](https://arxiv.org/abs/2406.06320)).

**It would not work with the band timing we simulate.** Our first and last bands are 72 lines
apart, at 1960 lines per second:

```
72 / 1960 = 0.037 s        15 m/s × 0.037 s = 0.55 m = 0.15 pixel     (too small to see)
```

A real camera may have a longer gap. This is worth checking on the actual instrument, because it
decides whether traffic *flow* on highways is possible.

---

## 8. Architecture

**Proposed.** One network per sensor. Each has a shared part (the *encoder*) that learns what
things look like, and small parts (*heads*) that answer one question each.

```
                                     ┌─► land-cover head ───► class map
 MSI ─► prepare ─► MSI ENCODER ──────┼─► object head ───────► ships, aircraft, sites ──┐
        (§5)       (shared)          ├─► scene head ────────► "port", "farmland" …     │
                                     └─► change head ───────► what is new              │
                       ▲                      ▲                                        ▼
                       │                 earlier image                          MATCH BY PLACE
                 cloud mask: Built       of the same place                        AND TIME
                                                                                       ▲
 SAR ─► prepare ─► CFAR: Built ─► chips ─► SHIP CLASSIFIER ─► ship / not a ship ───────┤
           │                                                                           │
           └─────► SAR ENCODER ──────┬─► flood head ────────► flood map ───────────────┤
                                     └─► change head ───────► what is new ─────────────┘
                                                                                       │
                                                                                       ▼
                                                                       combined answer, alert
```

| Choice | Reason |
|---|---|
| **Shared encoder, several heads** | The image is analysed once. A new subject is a new small head, not a new model |
| **Separate encoders for MSI and SAR** | The images behave differently, and each must work when the other is missing |
| **CFAR stays first for ships** | It is explainable and needs no training. The network only judges its candidates |
| **Combine answers, not pixels, at first** | Needs only a shared map position. Pixel fusion needs near-perfect alignment and paired training data |
| **Each head can be updated alone** | A new version goes up as a small file, if the encoder is unchanged |

**Three ways to combine the sensors**

| Way | What is combined | When to use it |
|---|---|---|
| **Late** | Finished answers | **First.** Simple, and still works with one sensor |
| **Middle** | Features inside the network | Later, for floods and land cover, once paired data exists |
| **Early** | Pixels, as one image with extra bands | Last. A small misalignment hurts, and a missing sensor breaks it |

---

## 9. Classes

Start with few classes that look clearly different. Rare or similar classes can be split later.

**Land cover (each pixel gets one)**

| Class | Includes | Often confused with |
|---|---|---|
| Water | Sea, lakes, rivers | Shadow |
| Forest | Dense trees | Shrub, orchards |
| Cropland | Fields, planted or bare | Grassland, bare soil |
| Grass and shrub | Pasture, scrub | Cropland |
| Bare ground | Soil, sand, rock | Cropland after harvest, bright roofs |
| Built-up | Buildings, paved areas | Bare ground |
| Major road | Highways, runways | Built-up, canals |
| Wetland | Marsh, mangrove | Forest, water |
| Snow and ice | Snow, glaciers | Cloud |
| *Ignore* | Cloud, shadow, missing data | Not scored |

**Objects (each gets a box, position and confidence)**

| Group | Classes |
|---|---|
| Sea | Ship: small (under 50 m), medium (50–150 m), large (over 150 m) · offshore platform |
| Air | Large aircraft |
| Infrastructure | Bridge · large storage tank · dam · solar farm · stadium |

**Scene labels (a tile can have several):** port, airport, dense city, suburb, industry, farmland,
forest, coast, river, mine, desert.

**Change:** new building or paved area, cleared forest, new water or flood, burnt area, other.

---

## 10. Models

All **Proposed**. "First choice" is where we would start, not a tested result.

| Job | First choice | Alternatives | Why |
|---|---|---|---|
| **Land cover, water, floods** | **U-Net** with a small ResNet encoder | DeepLabV3+, SegFormer | Simple, proven, learns from limited data, keeps edges sharp |
| **Roads** | Same U-Net with a road head | D-LinkNet | Then trace the mask into lines |
| **Objects** | **RT-DETR** | YOLO family; versions with rotated boxes for ships and aircraft | Finds many objects in one go |
| **Ship or not (chips)** | **Small ResNet** | EfficientNet, MobileNet | A 64 × 64 px chip is an easy, small task |
| **Scene label** | Small head on the shared encoder | ConvNeXt | Little extra work |
| **Change** | Two-image U-Net (shared weights) | ChangeFormer | Compares features, so it copes better with light and season than subtracting pixels |

### Pretrained Earth-observation models

These have already learned from large amounts of satellite imagery, so they need fewer labels.

| Model | Relevant to us | Check first |
|---|---|---|
| [Clay](https://github.com/Clay-foundation/model) | Takes bands by wavelength, so it can accept our 7 bands. Trained on satellite and sub-metre aerial images | Licence of the weights: sources disagree (Apache-2.0 or OpenRAIL-M) |
| [Prithvi-EO-2.0](https://arxiv.org/abs/2412.02732) | Strong on multi-date tasks | Trained at 30 m, on bands that include SWIR, which we lack |
| DOFA | Trained across several sensors, including about 1 m imagery | Licence, and fit to our bands |
| TerraMind | Built for several image types together, so of interest for fusion | Licence, and results at 3–4 m |

**Suggested approach:** train the U-Net first as the baseline. Then try one pretrained model on
the same test. Keep the larger one only if it is clearly better; it can also be used on the ground
to teach a smaller model that flies.

**Licences matter.** Ultralytics YOLO is AGPL-3.0: a closed product needs a paid licence. RT-DETR
is reported as Apache-2.0. Confirm each licence at its source before use.

---

## 11. Libraries

| Library | Job | Where | Status |
|---|---|---|---|
| **NumPy** | Calibration, masks, CFAR | Onboard | **Built** |
| **CuPy, cuFFT** | SAR focusing | Onboard | **Built**, not yet run on the board |
| **Pillow** | PNG previews | Onboard | **Built** |
| **TensorRT** | Runs a trained network on the Jetson | Onboard | Proposed |
| **VPI** | NVIDIA image operations: resize, warp, filter | Onboard | Proposed, if stages 3–5 need it |
| **PyTorch** | Training | Ground | Proposed |
| **TorchGeo** | Satellite datasets, sampling, pretrained weights | Ground | Proposed |
| **TerraTorch** | Fine-tuning Earth-observation models such as Prithvi | Ground | Proposed |
| **segmentation-models-pytorch** | Ready-made U-Net and DeepLabV3+ | Ground | Proposed |
| **ONNX** | The file format between training and TensorRT | Both | Proposed |
| **GDAL, rasterio** | Map projections, terrain, GeoTIFF | Ground | Proposed |

```
 GROUND   labelled images ─► PyTorch: train ─► test (§14) ─► export ONNX
                                                                 │  uplink or install
 ONBOARD                              TensorRT engine ◄──────────┘
                                             │
                     tiles (§5) ─────────────┴─► results (§13)
```

After converting to TensorRT, **run the tests again on the converted model**: lower number
precision can change results slightly.

---

## 12. Training data

Public data gets us started. The closer its resolution is to 3.6 m, the better it transfers.

| Dataset | Content | Resolution | Fit for us |
|---|---|---|---|
| [DynamicEarthNet](https://arxiv.org/abs/2203.12560) | Land cover, 7 classes, monthly labels; blue, green, red, NIR | 3 m | **Very good** for land cover and change |
| [SpaceNet 7](https://arxiv.org/abs/2102.04420) | Building footprints, monthly over about 2 years | ~4 m | **Very good** for buildings and urban growth |
| [OpenEarthMap](https://arxiv.org/abs/2210.10732) | Land cover, 8 classes, 44 countries | 0.25–0.5 m | Usable after reducing to 3.6 m. Licences vary by region |
| [xView3-SAR](https://arxiv.org/abs/2206.00897) | Ships in 991 Sentinel-1 radar scenes | Coarser than ours | Good for ships in general; different radar band |
| HRSID | Ships in high-resolution radar, 5,604 images | High, several satellites | **Good** for ship chips; includes X-band |
| Sen1Floods11 | Floods, radar and optical | 10 m | Fair; coarser, different radar band |
| [SpaceNet 6](https://arxiv.org/abs/2004.06500) | Buildings, X-band radar with optical | 0.25 m, from an aircraft | Fair; useful for fusion experiments |

**Rules**
- **Match the sensor.** Reduce sharper images to 3.6 m before training, never enlarge coarser ones.
- **Our simulated scenes are for testing the software, not for training.** A model would learn the
  simulator.
- **Label our own images.** Even a few hundred tiles from the real camera, across seasons and
  regions, are needed for the final tuning and for an honest test.
- **Split by place, not by tile.** Neighbouring tiles look alike; mixing them between training and
  test makes results look better than they are.

---

## 13. After the model: from output to product

| Step | What is done |
|---|---|
| **Merge tiles** | Average the scores where tiles overlap, so no seams show |
| **Remove duplicates** | Keep one box when overlapping tiles find the same object |
| **Apply thresholds** | One per class, chosen on test data. Below it, answer "unsure" |
| **Clean up** | Remove tiny blobs; trace roads into lines and fields into outlines |
| **Attach position** | Pixel to latitude and longitude, once stage 3 exists |
| **Combine sensors** | Match by place and time; raise confidence when both agree |

**Products a model plugin would write** (names are proposals; new types go through a gate review)

| Product | Content | Today |
|---|---|---|
| `mask.cloud` | Cloud mask and fraction | **Built** |
| `det.ships`, `alert.ship` | Ships, with image chips | **Built** |
| `map.landcover` | Class for every pixel, with confidence | Proposed |
| `det.objects` | Boxes, classes, confidence | Proposed |
| `scene.labels` | Labels for the scene | Proposed |
| `map.change` | Changed areas between two dates | Proposed |

Each would record the model's name, version and file hash, so any answer can be traced to the
model that gave it.

---

## 14. How to judge a model

| Job | Measure | In plain words |
|---|---|---|
| **Land cover, floods** | IoU for each class, and the mean | How well the drawn area overlaps the true area |
| **Objects** | Precision, recall, mAP | How many alarms were right; how many objects were found |
| **Ships** | Recall, and false alarms per km² | A missed ship and a false alert both cost something |
| **Change** | F1 score for each type | Balance of misses and false alarms |

**Rules**
- **Beat the simple method first.** A water model must beat NDWI; a ship model must beat CFAR, on
  the same real images.
- **Report every class,** not only the average. A good average can hide a class that never works.
- **Test on places and seasons the model has never seen.**
- **Check the confidence:** of the answers given at 80%, about 80% should be right.

---

## 15. Build order and gaps

| Order | Step | Depends on |
|---|---|---|
| 1 | **Locate:** latitude and longitude for both images | Recorded orbit and attitude |
| 2 | **Prepare:** normalise and tile, as shared code for all plugins | — |
| 3 | **Land-cover model** on MSI; proves the whole train → convert → run path | 2, public data |
| 4 | **Ship classifier** behind CFAR | 2, public radar ship data |
| 5 | **Objects and scene labels** on MSI | 3 |
| 6 | **Flood map** on SAR | SAR calibration, 1 |
| 7 | **Change detection** | 1, and an earlier image of the same place |
| 8 | **Combining the sensors** | 1, 3, 4 |

**Gaps today**

| Gap | Effect |
|---|---|
| **No image is map-located onboard** | No onboard maps, change detection or fusion ([ADR 0002](adr/0002-ship-geolocation-needs-anc.md)) |
| **No real images from the camera yet** | Accuracy on real data is unknown for every subject here |
| **SAR brightness is not calibrated** | Radar scenes cannot be compared with each other |
| **Spotlight and fused images are not simulated** | Vehicle detection and pixel fusion cannot be tried |
| **No labelled data of our own** | Needed before any model can be trusted |
