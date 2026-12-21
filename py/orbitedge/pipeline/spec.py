"""Pipeline DAGs and plugin manifests (BRIEF §6.9): loading and validation.

Unknown keys are errors (BRIEF §13), a step may only consume `trigger` or an earlier
step, and every plugin a pipeline names must exist.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cbor2

from orbitedge.common.config import load_yaml


class SpecError(ValueError):
    pass


def _check_keys(where: str, d: dict[str, Any], allowed: set[str], required: set[str]) -> None:
    unknown = set(d) - allowed
    if unknown:
        raise SpecError(f"{where}: unknown keys {sorted(unknown)}")
    missing = required - set(d)
    if missing:
        raise SpecError(f"{where}: missing keys {sorted(missing)}")


@dataclass
class Plugin:
    name: str
    version: str
    entry: str
    kind: str                       # "step" (DAG) or "live" (frame subscriber)
    inputs: list[str]
    outputs: list[str]
    gpu: bool
    mem_mb: int
    cpu_threads: int
    config: dict[str, Any]
    root: Path                      # directory holding the plugin package (on sys.path)

    def config_hash(self, policy_version: int | None) -> str:
        blob = cbor2.dumps({"config": self.config, "policy_version": policy_version},
                           canonical=True)
        return hashlib.sha256(blob).hexdigest()


_PLUGIN_KEYS = {"name", "version", "entry", "kind", "inputs", "outputs", "resources", "config"}
_RES_KEYS = {"gpu", "mem_mb", "cpu_threads"}


def load_plugin(path: Path) -> Plugin:
    d = load_yaml(path)
    _check_keys(str(path), d, _PLUGIN_KEYS, {"name", "version", "entry", "inputs", "outputs"})
    res = d.get("resources", {}) or {}
    _check_keys(f"{path}: resources", res, _RES_KEYS, set())
    kind = str(d.get("kind", "step"))
    if kind not in ("step", "live"):
        raise SpecError(f"{path}: kind must be step|live")
    if d["name"] != path.parent.name:
        raise SpecError(f"{path}: name {d['name']!r} must match its directory")
    return Plugin(name=str(d["name"]), version=str(d["version"]), entry=str(d["entry"]),
                  kind=kind, inputs=[str(x) for x in d["inputs"]],
                  outputs=[str(x) for x in d["outputs"]], gpu=bool(res.get("gpu", False)),
                  mem_mb=int(res.get("mem_mb", 0)), cpu_threads=int(res.get("cpu_threads", 1)),
                  config=dict(d.get("config", {}) or {}), root=path.parent.parent)


def load_plugins(dirs: list[Path]) -> dict[str, Plugin]:
    out: dict[str, Plugin] = {}
    for d in dirs:
        for y in sorted(d.glob("*/plugin.yaml")):
            p = load_plugin(y)
            if p.name in out:
                raise SpecError(f"plugin {p.name} defined twice ({y})")
            out[p.name] = p
    return out


@dataclass
class Step:
    id: str
    plugin: str
    inputs: list[str]
    timeout_s: float


@dataclass
class Pipeline:
    name: str
    trigger_event: str
    trigger_type: str
    steps: list[Step] = field(default_factory=list)


def load_pipeline(path: Path, plugins: dict[str, Plugin]) -> Pipeline:
    d = load_yaml(path)
    _check_keys(str(path), d, {"name", "trigger", "steps"}, {"name", "trigger", "steps"})
    trig = d["trigger"]
    _check_keys(f"{path}: trigger", trig, {"event", "type"}, {"event", "type"})
    if trig["event"] != "committed":
        raise SpecError(f"{path}: only the 'committed' trigger event exists")
    pl = Pipeline(str(d["name"]), str(trig["event"]), str(trig["type"]))
    seen = {"trigger"}
    for i, s in enumerate(d["steps"]):
        _check_keys(f"{path}: step {i}", s, {"id", "plugin", "inputs", "timeout_s"},
                    {"id", "plugin", "inputs", "timeout_s"})
        step = Step(str(s["id"]), str(s["plugin"]), [str(x) for x in s["inputs"]],
                    float(s["timeout_s"]))
        if step.id in seen:
            raise SpecError(f"{path}: duplicate step id {step.id}")
        for ref in step.inputs:
            if ref not in seen:
                raise SpecError(f"{path}: step {step.id} input {ref!r} is not trigger or an "
                                "earlier step")
        plugin = plugins.get(step.plugin)
        if plugin is None:
            raise SpecError(f"{path}: step {step.id} names unknown plugin {step.plugin}")
        if plugin.kind != "step":
            raise SpecError(f"{path}: plugin {step.plugin} is a live plugin, not a step")
        seen.add(step.id)
        pl.steps.append(step)
    return pl


def load_pipelines(d: Path, plugins: dict[str, Plugin]) -> list[Pipeline]:
    return [load_pipeline(p, plugins) for p in sorted(d.glob("*.yaml"))]
