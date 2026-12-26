# OrbitEdge MVP — entry points (BRIEF §10.3). Run inside the dev container or WSL2 Ubuntu.
.DEFAULT_GOAL := help
SHELL := /bin/bash

BUILD_DIR   ?= build
VENV        ?= .venv
PYTHON      ?= python3
VENV_PY     := $(VENV)/bin/python
PIP         := $(VENV_PY) -m pip
CMAKE       ?= cmake
CTEST       ?= ctest
GENERATOR   ?= Ninja
BUILD_TYPE  ?= Debug

# Use the venv python if it exists, otherwise fall back to system python (CI/host).
PY := $(shell [ -x "$(VENV_PY)" ] && echo "$(VENV_PY)" || echo "$(PYTHON)")

.PHONY: help bootstrap build build-cpp build-py test test-cpp test-py \
        lint typecheck fmt-check dev-up dev-down clean test-plugins \
        scenes scenes-check ql-check demo bench fsck test-faults policy test-e2e \
        jetson-install jetson-uninstall jetson-demo powercut-report

help:
	@echo "OrbitEdge make targets:"
	@echo "  bootstrap    install deps (idempotent): apt (if available), .venv, pip -e .[all]"
	@echo "  build        configure+build C++ (-> $(BUILD_DIR)/bin) and install the Python package"
	@echo "  test         C++ ctest + pytest (unit + integration)"
	@echo "  test-plugins plugin acceptance (BRIEF §8) on a real chain run (needs scenes)"
	@echo "  test-e2e     M6 demo pass on real products: alert first, ACK loop (needs scenes)"
	@echo "  lint         ruff check"
	@echo "  typecheck    mypy"
	@echo "  dev-up       bring up the full chain via docker compose (services heartbeat)"
	@echo "  dev-down     tear the chain down"
	@echo "  scenes       generate the four deterministic scenes + truth into scenes/"
	@echo "  scenes-check verify scenes are byte-identical across two runs"
	@echo "  ql-check     dev SAR quick-look: targets focus within 2 px (needs scenes)"
	@echo "  test-faults  200x kill -9 store suite (OE_FAULT_ITERATIONS=n to change)"
	@echo "  demo         M7 gate: run the §2 scenario hands-off (DEMO_ARGS=--keep keeps the console up)"
	@echo "  bench        L0 write rate of oe-stored (BENCH_ARGS=...; M8 adds plugins)"
	@echo "  fsck         offline store check I1-I7 (STORE=<root>, FSCK_ARGS=--deep)"
	@echo "  jetson-install  M8: native install on the Jetson (sudo; deploy/jetson/install.sh)"
	@echo "  jetson-demo  M8: §2 demo on the installed Jetson (sudo; DEMO_ARGS=--ground-url ...)"
	@echo "  powercut-report  M8: table of the power pulls (scripts/powercut-procedure.md)"
	@echo "  clean        remove build artifacts"

# --- Setup ------------------------------------------------------------------
bootstrap:
	@bash scripts/bootstrap-dev.sh

# --- Build ------------------------------------------------------------------
build: build-cpp build-py

build-cpp:
	@$(CMAKE) -S . -B $(BUILD_DIR) -G "$(GENERATOR)" -DCMAKE_BUILD_TYPE=$(BUILD_TYPE)
	@$(CMAKE) --build $(BUILD_DIR) -j

build-py:
	@if [ -x "$(VENV_PY)" ]; then $(PIP) install -e . >/dev/null; \
	 else $(PYTHON) -m pip install -e . >/dev/null; fi
	@echo "python package installed"
	@$(MAKE) --no-print-directory policy

# Signed mission policy for oe-stored (BRIEF §6.8; dev key generated on first use).
policy:
	@$(PY) -m orbitedge.tools.sign_policy

# --- Test -------------------------------------------------------------------
test: test-cpp test-py

test-cpp:
	@if [ -d "$(BUILD_DIR)" ]; then $(CTEST) --test-dir $(BUILD_DIR) --output-on-failure; \
	 else echo "no C++ build dir; run 'make build' first"; exit 1; fi

test-py:
	@$(PY) -m pytest tests/unit tests/integration

# M5 gate: BRIEF §8 acceptance numbers on one real chain run over the four scenes.
test-plugins:
	@$(PY) -m pytest tests/plugins -s --timeout=900

# M6 gate on real products: the demo acquisitions, one pass, alert first, ACK loop.
test-e2e:
	@$(PY) -m pytest tests/e2e -s --timeout=900

lint:
	@$(PY) -m ruff check py tests plugins

typecheck:
	@$(PY) -m mypy py/orbitedge plugins

fmt-check:
	@$(PY) -m ruff format --check py tests plugins

# --- Dev chain --------------------------------------------------------------
dev-up:
	@docker compose -f docker/compose.dev.yml up --build

dev-down:
	@docker compose -f docker/compose.dev.yml down -v

# --- Milestone-gated targets (fail loudly until implemented; never fake) -----
scenes:
	@$(PY) -m orbitedge.tools.scenegen --out scenes

# M1 gate: byte-identical scenes across two runs.
scenes-check:
	@PY="$(PY)" bash scripts/check-scenes.sh

# M1 gate: dev-only SAR quick-look sanity (targets focus within 2 px). Needs `make scenes`.
ql-check:
	@$(PY) -m orbitedge.tools.ql_preview scenes/sar_maritime_12ships.oescene

test-faults:
	@OE_FAULT_ITERATIONS=$(or $(OE_FAULT_ITERATIONS),200) $(PY) -m pytest tests/faults -s --timeout=3600

# M7 gate: the §2 scenario hands-off (needs `make build scenes`). DEMO_ARGS=--keep leaves the
# stack and console (http://localhost:8080/) up afterwards. From the host:
#   docker compose -f docker/compose.dev.yml run --rm --service-ports onboard make demo
demo:
	@$(PY) -m orbitedge.tools.demo $(DEMO_ARGS)

bench:
	@$(PY) -m orbitedge.tools.bench_ingest --bin $(BUILD_DIR)/bin $(BENCH_ARGS)

fsck:
	@$(PY) -m orbitedge.tools.fsck $(if $(STORE),--root $(STORE)) $(FSCK_ARGS)

# --- Jetson (M8) --------------------------------------------------------------
jetson-install:
	@sudo bash deploy/jetson/install.sh $(INSTALL_ARGS)

jetson-uninstall:
	@sudo bash deploy/jetson/uninstall.sh $(UNINSTALL_ARGS)

jetson-demo:
	@sudo bash scripts/run-demo.sh --jetson $(DEMO_ARGS)

powercut-report:
	@set -a; [ -f /etc/orbitedge/orbitedge.env ] && . /etc/orbitedge/orbitedge.env; set +a; \
	  $(PY) -m orbitedge.tools.powercut report $(if $(OUT),--out $(OUT))

# --- Housekeeping -----------------------------------------------------------
clean:
	@rm -rf $(BUILD_DIR)
	@find . -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
	@echo "cleaned"
