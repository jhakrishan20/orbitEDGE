# OrbitEdge target (Jetson Orin NX 16GB)

> **Template.** Fill this in on the Jetson at M8 by running `scripts/detect-target.sh --write`,
> which overwrites this file with the probed values. Until then the fields below are blank.

## Detected platform
- **L4T release** (`/etc/nv_tegra_release`): _TBD_ — R36.x = JetPack 6, R39.x = JetPack 7
- **JetPack meta-package** (`dpkg-query --show nvidia-jetpack`): _TBD_
- **Ubuntu** (`lsb_release -a`): _TBD_ — 22.04 (JP 6.2.x) / 24.04 (JP 7.2.x)
- **CUDA** (`nvcc --version` / `/usr/local/cuda`): _TBD_
- **Kernel** (`uname -r`): _TBD_
- **CPUs** (`nproc`): _TBD_
- **Memory** (`free -h`): _TBD_
- **Root FS** (`df -h /`): _TBD_
- **Power mode** (`nvpmodel -q`): _TBD_

## Decisions that follow from the above (fill at M8)
- Python version in use: _TBD_ (≥ 3.10 required)
- CuPy wheel attempted / result (`OE_GPU` path): _TBD_ — do not block any milestone on the GPU
- Store image: `/var/lib/orbitedge/store.img` (8 GiB ext4) mounted at `/srv/orbitedge/store`

## Notes
- Support both lines (JetPack 6.2.x / 7.2.x). C++20 must build with GCC 11+; Python ≥ 3.10.
- Runtime on the Jetson is native under systemd (not containerised) for the MVP.
