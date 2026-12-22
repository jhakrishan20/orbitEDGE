# Image compression: on the Jetson, decompressed at the ground

> **Status: planned.** The MVP brief specifies downlink chunk compression `none | zstd` (M6). The
> Jetson-accelerated codecs below are planned on top of that and get benchmarked on the board at
> M8. nvCOMP is outside BRIEF §10, so it will be listed in that gate report as a new dependency.

## Why

A SAR or multispectral scene is hundreds of MB to GB, and a ground pass gives only minutes of
downlink. Compressing onboard multiplies what each pass can carry. Doing it on the Orin's
accelerators keeps the CPU free for processing.

## Design

| | Onboard (Jetson Orin NX) | Ground |
|---|---|---|
| **Science products** (L0 raw, L1 rasters, SAR imagery) | Lossless, GPU-accelerated with NVIDIA **nvCOMP** (e.g. zstd, LZ4, deflate, Bitcomp). Every bit is kept. | The gateway decompresses (nvCOMP on a GPU, or standard CPU codecs for zstd/LZ4/deflate) and checks the SHA-256 against the signed manifest |
| **Previews and quick-looks** (RGB preview, SAR quick-look, alert chips) | **Hardware JPEG** on the Orin's NVJPG engine (Jetson Multimedia API) | A standard JPEG decoder; the console shows the image right away |

## Rules

- **Compression is recorded in the manifest.** The manifest records the codec, its parameters,
  and the sizes before and after, so the ground knows exactly how to restore each product.
- **It runs after commit and off the fast path.** The raw product is committed first, and
  ingest never waits on the encoder.
- **Integrity is end to end.** The ground checks the decompressed result against the hash taken
  onboard *before* compression. A product is ACKed only if it matches, and only then can onboard
  eviction free its space.
- **The same interface works in dev.** Without a Jetson, the codec interface falls back to CPU
  implementations (zstd; JPEG via a CPU encoder). Hardware paths sit behind the interface, like
  every other part of the platform.
