"""The LAN pairing listener: pairing flow and the paired-call acceptance matrix.

A real listener runs on an ephemeral port with an isolated pairing store, and
every case speaks plain HTTP over a socket, so the routing, header and
source-IP decisions are exercised exactly as a LAN device would see them.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from snow_agent.core.pairing import (
    PAIRING_HEADER,
    PairingStore,
    initiate_pairing,
    poll_pairing,
)
from snow_agent.core.task_transport import rpc_request_bytes
from snow_agent.runtime.pairing_server import start_listener


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path))
    from snow_agent.core.task_store import TaskStore

    TaskStore().init()  # the daemon initializes the store before listening
    httpd = start_listener(0)
    port = httpd.server_address[1]
    try:
        yield f"http://127.0.0.1:{port}", PairingStore(tmp_path), httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post(url: str, payload: dict | bytes, headers: dict | None = None):
    body = json.dumps(payload).encode() if isinstance(payload, dict) else payload
    request = urllib.request.Request(
        url, data=body, method="POST", headers=headers or {}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def _post_expect_error(url: str, payload: dict | bytes, headers: dict | None = None):
    try:
        _post(url, payload, headers)
    except urllib.error.HTTPError as err:
        body = err.read()
        try:
            return err.code, json.loads(body)
        except json.JSONDecodeError:
            return err.code, {"raw": body.decode("utf-8", "replace")}
    raise AssertionError(f"{url} unexpectedly succeeded")


def _get(url: str, headers: dict | None = None):
    request = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, response.read()


def _pair_headers() -> dict:
    return {"Content-Type": "application/json", PAIRING_HEADER: "1"}


def _confirm(address: str, code: str) -> None:
    status, payload = _post(
        f"{address}/pair/{code}/confirm", b"", {PAIRING_HEADER: "1"}
    )
    assert status == 200 and payload["ok"] is True


def _non_loopback_ip() -> str | None:
    """A local non-loopback IPv4 to reach the listener 'as another device'."""
    candidates: list[str] = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ":" not in ip:
                candidates.append(ip)
    except OSError:
        pass
    return candidates[0] if candidates else None


# ---- pairing happy path -------------------------------------------------------


def test_pairing_flow_over_http(server) -> None:
    address, store, _ = server
    reply = initiate_pairing(address, "backup")
    code = reply["pairing_code"]
    assert reply["caller_ip"] == "127.0.0.1"
    assert reply["confirm_path"] == f"/pair/{code}"

    # The page names the caller and the IP about to be whitelisted.
    status, page = _get(f"{address}/pair/{code}")
    assert status == 200
    page_text = page.decode("utf-8")
    assert "backup" in page_text and "127.0.0.1" in page_text

    _confirm(address, code)

    result = poll_pairing(address, code)
    assert result["status"] == "confirmed"
    token = result["token"]
    assert token

    # The credential alone is stored (hashed) on the callee.
    listing = store.list_pairings()
    assert listing == [
        {"name": "backup", "ip": "127.0.0.1", "paired_at": listing[0]["paired_at"]}
    ]

    # A paired caller can use the delegation surface.
    status, payload = _post(
        f"{address}/v1/rpc",
        rpc_request_bytes("list", {}, "req-1"),
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 200 and payload["ok"] is True and "tasks" in payload


def test_pairing_deny_reports_denied(server) -> None:
    address, _, _ = server
    code = initiate_pairing(address, "backup")["pairing_code"]
    status, payload = _post(f"{address}/pair/{code}/deny", b"", {PAIRING_HEADER: "1"})
    assert status == 200
    assert poll_pairing(address, code)["status"] == "denied"


def test_pairing_code_is_one_time(server) -> None:
    address, _, _ = server
    code = initiate_pairing(address, "backup")["pairing_code"]
    _confirm(address, code)
    poll_pairing(address, code)  # token handed out

    # The consumed code answers a uniform invalid page and cannot confirm.
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(f"{address}/pair/{code}")
    assert err.value.code == 404
    status, payload = _post_expect_error(
        f"{address}/pair/{code}/confirm", b"", {PAIRING_HEADER: "1"}
    )
    assert status == 403
    assert payload["error"]["code"] == "pairing_code_invalid"

    # Re-pairing with the same name replaces the pairing.
    code2 = initiate_pairing(address, "backup")["pairing_code"]
    _confirm(address, code2)
    assert poll_pairing(address, code2)["status"] == "confirmed"


def test_pairing_status_unknown_code_is_expired(server) -> None:
    address, _, _ = server
    assert poll_pairing(address, "no-such-code")["status"] == "expired"


# ---- browser and webpage protections ---------------------------------------------


def test_confirm_without_pairing_header_gets_no_service(server) -> None:
    address, _, _ = server
    code = initiate_pairing(address, "backup")["pairing_code"]
    status, payload = _post_expect_error(f"{address}/pair/{code}/confirm", b"", {})
    assert status == 404
    assert "not found" in json.dumps(payload)
    # The pairing is still pending: nothing was consumed by the probe.
    assert poll_pairing(address, code)["status"] == "pending"


def test_initiate_without_pairing_header_gets_no_service(server) -> None:
    address, _, _ = server
    status, payload = _post_expect_error(
        f"{address}/v1/pair/initiate", {"name": "x"}, {}
    )
    assert status == 404


def test_foreign_host_header_is_refused(server) -> None:
    """DNS rebinding: a hostname Host header never reaches any endpoint."""
    address, _, _ = server
    status, payload = _post_expect_error(
        f"{address}/v1/pair/initiate",
        {"name": "x"},
        {PAIRING_HEADER: "1", "Host": "evil.example.com"},
    )
    assert status == 404


def test_unknown_paths_answer_uniform_404(server) -> None:
    address, _, _ = server
    status, payload = _post_expect_error(f"{address}/v1/other", b"{}", {})
    assert status == 404
    with pytest.raises(urllib.error.HTTPError) as err:
        _get(f"{address}/some/page")
    assert err.value.code == 404


@pytest.mark.skipif(
    _non_loopback_ip() is None, reason="no non-loopback IPv4 on this machine"
)
def test_confirm_from_another_device_fails(server) -> None:
    address, store, httpd = server
    lan_ip = _non_loopback_ip()
    lan_address = f"http://{lan_ip}:{httpd.server_address[1]}"
    code = initiate_pairing(lan_address, "backup")["pairing_code"]
    assert poll_pairing(lan_address, code)["status"] == "pending"

    # The page renders without the confirm buttons for a non-local browser.
    _, page = _get(f"{lan_address}/pair/{code}")
    assert "decide('confirm')" not in page.decode("utf-8")

    status, payload = _post_expect_error(
        f"{lan_address}/pair/{code}/confirm", b"", {PAIRING_HEADER: "1"}
    )
    assert status == 403
    assert payload["error"]["code"] == "pairing_confirm_local_only"
    assert store.list_pairings() == []  # nothing was created


# ---- paired-call access control ----------------------------------------------------


def _paired_token(server, name: str = "backup", ip: str | None = None) -> str:
    address, store, _ = server
    if ip is None:
        code = initiate_pairing(address, name)["pairing_code"]
        _confirm(address, code)
        return poll_pairing(address, code)["token"]
    return store.confirm(name, ip)


def test_rpc_without_credential_gets_no_info(server) -> None:
    address, _, _ = server
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}):
        status, payload = _post_expect_error(
            f"{address}/v1/rpc", rpc_request_bytes("list", {}, "r"), headers
        )
        assert status == 404, headers
        assert "not found" in json.dumps(payload)


def test_rpc_with_wrong_credential_gets_no_info(server) -> None:
    address, _, _ = server
    status, payload = _post_expect_error(
        f"{address}/v1/rpc",
        rpc_request_bytes("list", {}, "r"),
        {"Authorization": "Bearer not-a-real-token"},
    )
    assert status == 404
    assert "not found" in json.dumps(payload)


def test_rpc_with_credential_from_wrong_ip_demands_repair(server) -> None:
    address, _, _ = server
    # A pairing whose whitelisted IP is not the loopback the test dials from.
    token = _paired_token(server, name="moved", ip="192.168.1.77")
    status, payload = _post_expect_error(
        f"{address}/v1/rpc",
        rpc_request_bytes("list", {}, "r"),
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 403
    assert payload["error"]["code"] == "pairing_ip_changed"
    assert "host pair" in " ".join(payload["error"]["next_steps"])


def test_unpaired_ip_probes_and_unpair_rejects(server) -> None:
    address, store, _ = server
    token = _paired_token(server)

    # Unpairing takes effect on the very next call, without a restart.
    store.remove("backup")
    status, payload = _post_expect_error(
        f"{address}/v1/rpc",
        rpc_request_bytes("list", {}, "r"),
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 404


def test_rpc_op_whitelist_blocks_models_and_unknown_ops(server) -> None:
    address, _, _ = server
    token = _paired_token(server)
    for op, params in (
        ("models", {"agent": "codex"}),
        ("bogus", {}),
    ):
        status, payload = _post(
            f"{address}/v1/rpc",
            rpc_request_bytes(op, params, "r"),
            {"Authorization": f"Bearer {token}"},
        )
        assert status == 200
        assert payload["ok"] is False
        assert payload["error"]["code"] == "rpc_op_not_allowed"


def test_rpc_business_errors_pass_through(server) -> None:
    address, _, _ = server
    token = _paired_token(server)
    status, payload = _post(
        f"{address}/v1/rpc",
        rpc_request_bytes("show", {"task_id": "t-0000000000000000"}, "r"),
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 200
    assert payload["ok"] is False
    assert payload["error"]["code"] == "task_not_found"


def test_rpc_invalid_requests_are_structured(server) -> None:
    address, _, _ = server
    token = _paired_token(server)
    status, payload = _post(
        f"{address}/v1/rpc", b"not json", {"Authorization": f"Bearer {token}"}
    )
    assert status == 200
    assert payload["error"]["code"] == "rpc_request_invalid"

    status, payload = _post(
        f"{address}/v1/rpc",
        json.dumps(
            {"schema_version": 2, "op": "list", "request_id": "r", "params": {}}
        ).encode(),
        {"Authorization": f"Bearer {token}"},
    )
    assert status == 200
    assert payload["error"]["code"] == "rpc_request_invalid"


def test_pairing_initiate_validates_payload(server) -> None:
    address, _, _ = server
    status, payload = _post_expect_error(
        f"{address}/v1/pair/initiate", {"schema_version": 1}, _pair_headers()
    )
    assert status == 400
    assert payload["error"]["code"] == "rpc_request_invalid"

    status, payload = _post_expect_error(
        f"{address}/v1/pair/initiate",
        {"schema_version": 1, "name": "bad name!"},
        _pair_headers(),
    )
    assert status == 400
    assert payload["error"]["code"] == "invalid_host_name"


def test_append_replay_uses_transport_request_id(server, tmp_path):
    from snow_agent.core import delegation

    address, _, _ = server
    token = _paired_token(server)
    task_id = delegation.submit_task(
        cwd=str(tmp_path), workflow="free", agent="snow", input_text="original",
        idempotency_key="paired",
    )["task_id"]
    for forged in ("a", "b"):
        data = rpc_request_bytes(
            "append", {"task_id": task_id, "message": "secret", "request_id": forged}, "same",
        )
        status, payload = _post(f"{address}/v1/rpc", data, {"Authorization": f"Bearer {token}"})
        assert status == 200 and payload["ok"] and payload["seq"] == 1
        assert "secret" not in str(payload)
    assert delegation.show_task(task_id)["addenda"]["count"] == 1

    # Even retention between execution and transport retry preserves the receipt.
    from snow_agent.core import task_archive
    from snow_agent.core.task_store import TaskStore

    store = TaskStore()
    store.mark_terminal(task_id, "cancelled")
    task_archive.archive_task(store, store.get_task(task_id))
    _, replay = _post(f"{address}/v1/rpc", data, {"Authorization": f"Bearer {token}"})
    assert replay == payload
