"""Config overlay merge (BRIEF §13)."""
from orbitedge.common.config import apply_profile, load_service_config


def test_apply_profile_deep_merge():
    raw = {
        "a": 1,
        "b": {"x": 1, "y": 2},
        "profiles": {"dev": {"b": {"y": 20}, "c": 3}},
    }
    merged = apply_profile(raw, "dev")
    assert merged == {"a": 1, "b": {"x": 1, "y": 20}, "c": 3}
    assert "profiles" not in merged


def test_apply_profile_unknown_profile_is_base():
    raw = {"a": 1, "profiles": {"dev": {"a": 2}}}
    assert apply_profile(raw, "jetson") == {"a": 1}


def test_load_supervisor_config_dev_and_jetson():
    dev = load_service_config("supervisor", "dev")
    assert dev["bin_dir"] == "build/bin"
    names = [s["name"] for s in dev["services"]]
    assert "oe-sim-fc" in names and "oe-stored" in names

    jetson = load_service_config("supervisor", "jetson")
    assert jetson["bin_dir"] == "/opt/orbitedge/bin"
