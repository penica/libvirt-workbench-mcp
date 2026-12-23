"""The portal API against the fake host."""

import asyncio

import httpx
import pytest

from libvirt_workbench_mcp.server import create_server, http_app


@pytest.fixture
def call(config, wb):
    config.api_enabled = True

    def request(method, path, token=None, host="127.0.0.1:9310", **kwargs):
        async def go():
            app = http_app(config, create_server(config, wb), wb)
            headers = {"Host": host, **kwargs.pop("headers", {})}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://x") as client:
                return await client.request(method, path, headers=headers, **kwargs)

        return asyncio.run(go())

    return request


@pytest.fixture
def vm(wb):
    asyncio.run(wb.create("demo", name="t1"))
    return "t1"


def test_list_with_foreign_domain(call, host, vm):
    host.domains["other"] = {"xml": "<domain/>", "state": "running", "snapshots": []}
    first, second = call("GET", "/api/v1/vms").json()["vms"]
    assert (first["id"], first["project"], first["state"]) == ("t1", "demo", "running")
    assert first["ports"] == [
        {"host_ip": "192.0.3.0", "host_port": 22200, "container_port": 22, "protocol": "tcp"}
    ]
    assert (second["project"], second["ports"], second["disk_bytes"]) == (None, [], None)
    assert [v["id"] for v in call("GET", "/api/v1/vms?project=demo").json()["vms"]] == ["t1"]
    for method, path in (("GET", "/console"), ("POST", "/stop"), ("DELETE", "?force=true")):
        assert call(method, f"/api/v1/vms/other{path}").status_code == 403
    assert host.domains["other"]["state"] == "running"


def test_actions_as_the_portal_sends_them(call, host, vm):
    assert call("DELETE", "/api/v1/vms/t1?force=false").json()["error"]["code"] == "conflict"
    assert call("POST", "/api/v1/vms/t1/snapshot", json={"name": "s1"}).json() == {
        "id": "t1",
        "snapshot": "s1",
    }
    assert call("POST", "/api/v1/vms/t1/revert", json={"name": "s1"}).json()["state"] == "running"
    assert call("POST", "/api/v1/vms/t1/reboot?timeout=10").status_code == 200
    assert call("POST", "/api/v1/vms/t1/stop?timeout=10").json() == {"id": "t1", "state": "stopped"}
    assert call("POST", "/api/v1/vms/t1/reboot").status_code == 409
    assert call("POST", "/api/v1/vms/t1/start").json()["state"] == "running"
    assert call("POST", "/api/v1/vms/t1/reset").status_code == 200
    call("POST", "/api/v1/vms/t1/stop")
    assert call("DELETE", "/api/v1/vms/t1?force=false").json() == {"removed": "t1"}
    assert call("GET", "/api/v1/vms").json() == {"vms": []}


def test_errors(call, vm):
    assert call("POST", "/api/v1/vms/nope/start").status_code == 404
    assert call("GET", "/api/v1/nope").json()["error"]["code"] == "not_found"
    assert call("GET", "/api/v1/vms/t1/start").status_code == 405
    assert call("POST", "/api/v1/vms/t1/snapshot").status_code == 400
    for body in ({"name": 1}, {"name": "a", "x": 1}, []):
        assert call("POST", "/api/v1/vms/t1/snapshot", json=body).status_code == 400
    assert call("DELETE", "/api/v1/vms/t1?force=yes").status_code == 400
    assert call("GET", "/api/v1/vms", host="evil.example").json()["error"]["code"] == "forbidden"


def test_extend_and_keep(call, vm):
    def post(action, body):
        return call("POST", f"/api/v1/vms/t1/{action}", json=body)

    until = post("extend", {"hours": 2, "reason": "test run"}).json()["extended_until"]
    assert post("keep", {"keep": True}).json() == {"id": "t1", "keep": True}
    [entry] = call("GET", "/api/v1/vms").json()["vms"]
    assert (entry["keep"], entry["extended_until"], entry["extend_reason"]) == (True, until, "test run")
    assert entry["last_action"] == "vm_set_keep"
    for action, body in (("extend", {"hours": True, "reason": "x"}), ("keep", {"keep": 1})):
        assert post(action, body).status_code == 400
    assert post("extend", {"hours": 100, "reason": "x"}).status_code == 403


def test_off_by_default_and_token(call, config):
    config.api_token = "secret"
    assert call("GET", "/api/v1/info").status_code == 401
    assert call("GET", "/api/v1/info", token="secret").json()["version"] == "0.6.0"
    config.api_enabled = False
    assert call("GET", "/api/v1/info").status_code == 404
