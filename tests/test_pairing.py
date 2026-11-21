"""Pairing foundations: stores, one-time codes, credentials and validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snow_agent.core.config import validate_pairing_address
from snow_agent.core.errors import SnowError
from snow_agent.core.pairing import (
    PairingRecord,
    PairingRegistry,
    PairingStore,
    hash_credential,
    lan_addresses,
    new_credential,
    new_pairing_code,
    render_pairing_invalid_page,
    render_pairing_page,
)

# ---- address validation ----------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "http://192.168.1.10:8801",
        "http://127.0.0.1:80",
        "http://my-mac.local:9000",
        "http://[fe80::1]:8801",
    ],
)
def test_valid_pairing_addresses(address: str) -> None:
    assert validate_pairing_address(address) == address


@pytest.mark.parametrize(
    "address",
    [
        "",
        "192.168.1.10:8801",
        "https://192.168.1.10:8801",
        "http://192.168.1.10",  # no explicit port
        "http://user:pw@192.168.1.10:8801",
        "http://192.168.1.10:8801/pair",
        "http://192.168.1.10:8801?x=1",
        "http://192.168.1.10:8801#f",
    ],
)
def test_invalid_pairing_addresses(address: str) -> None:
    with pytest.raises(SnowError) as err:
        validate_pairing_address(address)
    assert err.value.code == "invalid_pairing_address"


def test_lan_addresses_are_ipv4_and_deduped() -> None:
    addresses = lan_addresses()
    assert addresses, "at least one address must be usable"
    assert len(addresses) == len(set(addresses))
    for ip in addresses:
        assert ":" not in ip


# ---- PairingStore ----------------------------------------------------------------


def test_pairing_store_confirms_and_authorizes(tmp_path: Path) -> None:
    store = PairingStore(tmp_path)
    token = store.confirm("backup", "192.168.1.5")

    record = store.authorize(token)
    assert isinstance(record, PairingRecord)
    assert (record.name, record.ip) == ("backup", "192.168.1.5")

    assert store.authorize(new_credential()) is None
    assert store.authorize(token + "x") is None


def test_pairing_store_persists_credential_hash_only(tmp_path: Path) -> None:
    store = PairingStore(tmp_path)
    token = store.confirm("backup", "192.168.1.5")

    raw = (tmp_path / "pairings.json").read_text(encoding="utf-8")
    assert token not in raw
    assert hash_credential(token) in raw
    doc = json.loads(raw)
    assert doc["schema_version"] == 1
    assert doc["pairings"][0]["name"] == "backup"

    # A fresh store instance sees the same pairing (daemon restart keeps it).
    assert PairingStore(tmp_path).authorize(token) is not None


def test_pairing_store_replaces_by_name(tmp_path: Path) -> None:
    store = PairingStore(tmp_path)
    old_token = store.confirm("backup", "192.168.1.5")
    new_token = store.confirm("backup", "192.168.1.7")

    assert store.authorize(old_token) is None  # replaced, not accumulated
    record = store.authorize(new_token)
    assert record.ip == "192.168.1.7"
    assert len(store.list_pairings()) == 1


def test_pairing_store_remove_and_unknown(tmp_path: Path) -> None:
    store = PairingStore(tmp_path)
    token = store.confirm("backup", "192.168.1.5")
    assert store.remove("backup") == {"removed": "backup"}
    assert store.authorize(token) is None

    with pytest.raises(SnowError) as err:
        store.remove("backup")
    assert err.value.code == "pairing_not_found"


def test_pairing_store_rejects_invalid_names(tmp_path: Path) -> None:
    with pytest.raises(SnowError) as err:
        PairingStore(tmp_path).confirm("bad name", "192.168.1.5")
    assert err.value.code == "invalid_host_name"


def test_pairing_store_lists_public_fields_only(tmp_path: Path) -> None:
    store = PairingStore(tmp_path)
    store.confirm("backup", "192.168.1.5")
    listing = store.list_pairings()
    assert listing == [
        {"name": "backup", "ip": "192.168.1.5", "paired_at": listing[0]["paired_at"]}
    ]
    assert "token" not in listing[0] and "token_hash" not in listing[0]


# ---- PairingRegistry ---------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_registry_hands_the_credential_out_once() -> None:
    clock = FakeClock()
    registry = PairingRegistry(clock=clock)
    entry = registry.create("backup", "192.168.1.5")

    assert registry.status(entry.code) == {
        "status": "pending",
        "name": "backup",
        "expires_in": 600.0,
    }
    registry.confirm(entry.code, mint=lambda: "tok")
    status = registry.status(entry.code)
    assert status["status"] == "confirmed"
    assert status["token"] == "tok"
    assert status["paired_ip"] == "192.168.1.5"

    # The code is consumed: further polls see it as gone.
    assert registry.status(entry.code) == {"status": "expired"}


def test_registry_confirm_without_mint_mints_a_credential() -> None:
    registry = PairingRegistry()
    entry = registry.create("backup", "192.168.1.5")
    confirmed = registry.confirm(entry.code)
    assert confirmed.token and len(confirmed.token) >= 32


def test_registry_deny_and_double_confirm() -> None:
    registry = PairingRegistry()
    entry = registry.create("backup", "192.168.1.5")

    registry.deny(entry.code)
    assert registry.status(entry.code)["status"] == "denied"

    with pytest.raises(SnowError) as err:
        registry.confirm(entry.code)
    assert err.value.code == "pairing_code_invalid"


def test_registry_codes_expire() -> None:
    clock = FakeClock()
    registry = PairingRegistry(ttl_s=30.0, clock=clock)
    entry = registry.create("backup", "192.168.1.5")
    clock.advance(31.0)

    with pytest.raises(SnowError) as err:
        registry.confirm(entry.code)
    assert err.value.code == "pairing_code_invalid"
    assert registry.status(entry.code) == {"status": "expired"}


def test_registry_caps_pending_pairings() -> None:
    clock = FakeClock()
    registry = PairingRegistry(max_pending=2, clock=clock)
    registry.create("a", "10.0.0.1")
    registry.create("b", "10.0.0.2")
    with pytest.raises(SnowError) as err:
        registry.create("c", "10.0.0.3")
    assert err.value.code == "pairing_busy"

    # Expiring one frees the slot again.
    clock.advance(601.0)
    registry.create("c", "10.0.0.3")


def test_registry_rejects_invalid_names() -> None:
    with pytest.raises(SnowError) as err:
        PairingRegistry().create("bad!", "10.0.0.1")
    assert err.value.code == "invalid_host_name"


def test_registry_unknown_code_is_indistinguishable_from_expired() -> None:
    registry = PairingRegistry()
    assert registry.status(new_pairing_code()) == {"status": "expired"}


def test_pending_cap_counts_pending_only() -> None:
    clock = FakeClock()
    registry = PairingRegistry(max_pending=1, clock=clock)
    entry = registry.create("a", "10.0.0.1")
    registry.confirm(entry.code)
    registry.status(entry.code)  # consumes the entry
    registry.create("b", "10.0.0.2")  # slot free again


# ---- pages -------------------------------------------------------------------------


def test_pairing_page_content_by_source() -> None:
    clock = FakeClock()
    registry = PairingRegistry(clock=clock)
    entry = registry.create("dev-laptop", "192.168.1.5<b>")  # ip is free text here

    loopback = render_pairing_page(entry, loopback=True).decode("utf-8")
    assert "dev-laptop" in loopback
    assert "192.168.1.5&lt;b&gt;" in loopback
    assert "decide('confirm')" in loopback
    assert "X-Snow-Pairing" in loopback

    remote = render_pairing_page(entry, loopback=False).decode("utf-8")
    assert "decide('confirm')" not in remote
    assert "被调用方本机" in remote

    invalid = render_pairing_invalid_page("配对码无效").decode("utf-8")
    assert "配对码无效" in invalid


def test_credential_entropy() -> None:
    assert len(new_credential()) >= 32
    assert new_credential() != new_credential()
    assert new_pairing_code() != new_pairing_code()
