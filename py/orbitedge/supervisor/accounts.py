"""Per-service unix accounts (BRIEF §11 M8: users/groups per role).

On the Jetson the supervisor runs as root under systemd and starts each child as its own
user, with a primary group and supplementary groups that grant exactly the store-role
sockets, rings and directories it needs (`deploy/jetson/accounts.conf` creates them). The
children's umask is 007 so rings and sockets they create stay group-only. In dev the
`accounts` map is empty and children run as the supervisor's own user.

Dropping privileges is done by the kernel at exec (Popen user/group/extra_groups); a
child never holds root capabilities.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

CHILD_UMASK = 0o007


@dataclass(frozen=True)
class Account:
    user: str
    group: str
    groups: tuple[str, ...] = field(default_factory=tuple)

    @staticmethod
    def from_config(name: str, d: dict[str, Any]) -> Account:
        unknown = set(d) - {"user", "group", "groups"}
        if unknown:
            raise ValueError(f"accounts.{name}: unknown keys {sorted(unknown)}")
        if not d.get("user") or not d.get("group"):
            raise ValueError(f"accounts.{name}: user and group are required")
        return Account(str(d["user"]), str(d["group"]), tuple(str(g) for g in d.get("groups", [])))


def load_accounts(cfg: dict[str, Any] | None) -> dict[str, Account]:
    return {name: Account.from_config(name, d or {}) for name, d in (cfg or {}).items()}


def check_can_switch(accounts: dict[str, Account]) -> None:
    """Accounts configured but not root: a deployment error, refused at start rather than
    silently running every service as one user."""
    if accounts and os.geteuid() != 0:
        raise PermissionError("supervisor: `accounts` is configured (Jetson profile) but the "
                              "supervisor is not running as root; start it from systemd "
                              "(deploy/jetson) or use the dev profile")


def popen_kwargs(account: Account | None) -> dict[str, Any]:
    if account is None:
        return {}
    return {"user": account.user, "group": account.group,
            "extra_groups": list(account.groups), "umask": CHILD_UMASK}


def child_env(account: Account | None, env: dict[str, str]) -> dict[str, str]:
    """HOME/USER/LOGNAME of the child's account, not root's (Python caches, logs)."""
    if account is None:
        return env
    import pwd

    pw = pwd.getpwnam(account.user)
    return {**env, "HOME": pw.pw_dir, "USER": account.user, "LOGNAME": account.user}
