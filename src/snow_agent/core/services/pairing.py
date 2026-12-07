"""Pairing and host services.

The caller side stores peers (``host pair/list/show/remove``); the callee side
stores the pairings whose calls this machine accepts (``host paired/unpair``).
"""

from __future__ import annotations

import time
from typing import Any

from ..config import ConfigStore
from ..errors import SnowError
from ..pairing import PairingStore, initiate_pairing, poll_pairing


def start_pairing(address: str, name: str) -> dict[str, Any]:
    """Ask the device at ``address`` for a one-time pairing code.

    Returns everything the caller needs to direct a human to the target
    device's browser; the credential only arrives later, once the target
    device's owner confirms (see :func:`await_pairing`).
    """
    from ..config import RESERVED_HOST_NAMES, validate_host_name

    validate_host_name(name)
    if name in RESERVED_HOST_NAMES:
        raise SnowError(
            "reserved_host_name",
            "'local' is the built-in local execution target and cannot be registered.",
            next_steps=("Choose another alias; 'local' always works without registration.",),
        )
    reply = initiate_pairing(address, name)
    return {
        "address": address,
        "name": name,
        "pairing_code": reply["pairing_code"],
        "caller_ip": reply["caller_ip"],
        "expires_in": reply.get("expires_in"),
        "link": f"{address.rstrip('/')}/pair/{reply['pairing_code']}",
    }


def await_pairing(
    address: str,
    name: str,
    pairing_code: str,
    *,
    timeout_s: float = 600.0,
    poll_interval_s: float = 0.5,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Block until the pairing resolves; save the credential on success.

    The command is expected to print the pairing link before calling this, so
    the wait itself stays quiet. A confirmed pairing hands out its
    credential exactly once; the saved host record replaces any earlier one
    with the same name.
    """
    deadline = time.monotonic() + max(1.0, timeout_s)
    last_status = "pending"
    while True:
        reply = poll_pairing(address, pairing_code)
        last_status = reply.get("status", "pending")
        if last_status == "confirmed":
            token = reply.get("token")
            if not isinstance(token, str) or not token:
                raise SnowError(
                    "pairing_failed",
                    "The pairing was confirmed but no credential was returned.",
                    next_steps=("Start a new pairing with 'snow-agent host pair'.",),
                )
            host = (store or ConfigStore()).pair_host(
                name, address, token, paired_ip=reply.get("paired_ip")
            )
            return {"host": host, "status": "confirmed"}
        if last_status == "denied":
            raise SnowError(
                "pairing_denied",
                "The pairing was denied on the target device.",
                next_steps=(
                    "Confirm the request on the target device, then pair again"
                    " with 'snow-agent host pair'.",
                ),
            )
        if last_status == "expired":
            raise SnowError(
                "pairing_expired",
                "The pairing code expired before it was confirmed.",
                next_steps=(
                    "Pair again with 'snow-agent host pair <address> <name>'.",
                ),
            )
        if time.monotonic() >= deadline:
            raise SnowError(
                "pairing_timeout",
                "The pairing was not confirmed in time.",
                next_steps=(
                    "Open the pairing link on the target device and confirm it,"
                    " then pair again with 'snow-agent host pair'.",
                ),
                details={"status": last_status},
            )
        time.sleep(poll_interval_s)


def list_paired_devices(store: PairingStore | None = None) -> list[dict[str, str]]:
    """Devices whose calls this machine accepts (the callee's view)."""
    return (store or PairingStore()).list_pairings()


def unpair_device(name: str, store: PairingStore | None = None) -> dict[str, str]:
    """Drop one pairing; that device's next call is rejected immediately."""
    return (store or PairingStore()).remove(name)


def list_hosts(store: ConfigStore | None = None) -> list[dict[str, Any]]:
    return (store or ConfigStore()).list_hosts()


def show_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).show_host(name)


def remove_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).remove_host(name)
