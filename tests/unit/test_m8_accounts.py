"""M8: per-service accounts (supervisor) agree with deploy/jetson/accounts.conf, and the
store / adapter socket groups exist in it."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from orbitedge.common.config import build_service_config, repo_root
from orbitedge.supervisor.accounts import (
    CHILD_UMASK,
    Account,
    check_can_switch,
    load_accounts,
    popen_kwargs,
)


def _conf() -> tuple[set[str], dict[str, tuple[str, set[str]]]]:
    groups: set[str] = set()
    users: dict[str, tuple[str, set[str]]] = {}
    for line in (repo_root() / "deploy/jetson/accounts.conf").read_text().splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        if parts[0] == "groups:":
            groups.update(parts[1:])
        elif parts[0] == "user:":
            users[parts[1]] = (parts[2], set(parts[3:]))
    return groups, users


def _jetson_accounts() -> dict[str, Account]:
    return load_accounts(build_service_config("supervisor", "jetson")["accounts"])


def test_dev_profile_has_no_accounts() -> None:
    assert load_accounts(build_service_config("supervisor", "dev")["accounts"]) == {}


def test_every_service_has_an_account_matching_accounts_conf() -> None:
    groups, users = _conf()
    accounts = _jetson_accounts()
    services = [s["name"] for s in build_service_config("supervisor", "jetson")["services"]]
    assert set(services) <= set(accounts), set(services) - set(accounts)
    for name, acc in accounts.items():
        assert acc.user in users, f"{name}: user {acc.user} not in accounts.conf"
        prim, extra = users[acc.user]
        assert acc.group == prim, f"{name}: group {acc.group} != accounts.conf {prim}"
        assert set(acc.groups) <= extra | {prim}, f"{name}: {set(acc.groups) - extra}"
        assert {acc.group, *acc.groups} <= groups
    assert "root" not in {a.user for a in accounts.values()}


def test_socket_groups_are_held_by_server_and_clients() -> None:
    groups, users = _conf()
    accounts = _jetson_accounts()
    sock = build_service_config("oe-stored", "jetson")["store"]["socket_groups"]
    store_groups = {accounts["oe-stored"].group, *accounts["oe-stored"].groups}
    for role, g in sock.items():
        assert g in groups, f"socket group {g} ({role}) not created"
        assert g in store_groups, f"oe-stored cannot chown its {role} socket to {g}"
    # Clients reach their role socket through the group.
    assert sock["adapter"] in accounts["oe-adapter-sar"].groups
    assert sock["pipeline"] in accounts["oe-pipeline"].groups
    assert sock["plugin"] in accounts["oe-pipeline"].groups   # steps run as oe-pipeline
    assert sock["downlink"] in accounts["oe-downlink"].groups
    assert sock["ground_cmd"] in accounts["oe-downlink"].groups
    live = build_service_config("oe-adapter-sar", "jetson")["adapter"]["sub_socket_group"]
    assert live in accounts["oe-pipeline"].groups and live in accounts["oe-adapter-msi"].groups


def test_ring_group_shared_by_producer_and_adapters() -> None:
    a = _jetson_accounts()
    assert a["oe-sim-fpga"].group == a["oe-adapter-sar"].group == a["oe-adapter-msi"].group


def test_cmd_key_readers() -> None:
    a = _jetson_accounts()
    for svc in ("oe-downlink", "oe-ground-gw"):
        assert "oe-cmdkey" in a[svc].groups
    for svc in ("oe-pipeline", "oe-sim-fpga", "oe-adapter-sar", "oe-stored"):
        assert "oe-cmdkey" not in a[svc].groups


def test_popen_kwargs_and_validation() -> None:
    assert popen_kwargs(None) == {}
    kw = popen_kwargs(Account("u", "g", ("a", "b")))
    assert kw == {"user": "u", "group": "g", "extra_groups": ["a", "b"], "umask": CHILD_UMASK}
    with pytest.raises(ValueError):
        load_accounts({"x": {"user": "u"}})
    with pytest.raises(ValueError):
        load_accounts({"x": {"user": "u", "group": "g", "shell": "/bin/sh"}})


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX only")
def test_refuses_accounts_when_not_root() -> None:
    check_can_switch({})
    if os.geteuid() == 0:
        check_can_switch({"x": Account("u", "g")})
    else:
        with pytest.raises(PermissionError):
            check_can_switch({"x": Account("u", "g")})


def test_onboard_install_never_ships_truth() -> None:
    text = Path(repo_root() / "deploy/jetson/install.sh").read_text()
    assert "truth" not in text.split("never *.truth.json")[0].split("cp ")[-1]
    assert '*.oescene "$PREFIX/scenes/"' in text
