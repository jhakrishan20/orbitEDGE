# OrbitEdge

Reusable **onboard software platform for satellite payload computers** — ingests payload data,
buffers and stores it, processes it with plugins, and prepares prioritised products for downlink.
The MVP proves one end-to-end chain (SAR + 7-band MSI) on a Jetson Orin NX, with every external
part mocked. Full spec: [`docs/MVP_BRIEF.md`](docs/MVP_BRIEF.md).

> **Status: Milestone 0 (skeleton + environment).** See [`docs/gates/M0.md`](docs/gates/M0.md).

## Quick start (dev container — recommended)

Requires Docker Desktop (WSL2 backend on Windows) or Docker on Linux.

```bash
# Bring up the whole service set; each service heartbeats and the FC logs every HK frame.
make dev-up                       # Ubuntu 22.04 image (JetPack 6 line)
UBUNTU_VERSION=24.04 make dev-up  # Ubuntu 24.04 image (JetPack 7 line)
make dev-down
```

Run the checks in a one-off container:

```bash
docker compose -f docker/compose.dev.yml run --rm onboard bash -lc "make build && make test"
```

## Quick start (WSL2 / native Ubuntu)

```bash
make bootstrap    # apt deps (if permitted) + .venv + editable install
make build        # C++ (-> build/bin) + Python package
make test         # ctest + pytest
```

## Python-only checks (any host, incl. Windows)

The pure-Python layer (HK codec, config, supervisor) runs without the C++ toolchain:

```bash
python -m pip install cbor2 pyyaml pytest
python -m pytest tests/unit tests/integration
```

## Layout

See [`CLAUDE.md`](CLAUDE.md) for the repo map and working rules, and
[`docs/MVP_BRIEF.md`](docs/MVP_BRIEF.md) for the contracts (§6) and milestones (§11).

The demo guide (how to run the §2 story end to end) is written at M9.
