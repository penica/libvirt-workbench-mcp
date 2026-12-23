"""Against a deployed server: LWM_TEST_URL=http://host:9310/mcp uv run pytest tests/integration

Creates VMs in the project given by LWM_TEST_PROJECT (two at a time for the private network) and deletes them.
The SSH login from this machine uses a key pair made for the test.
"""

import asyncio
import json
import os
import subprocess

import httpx
import pytest
from mcp import Client

URL = os.environ.get("LWM_TEST_URL")
PROJECT = os.environ.get("LWM_TEST_PROJECT", "libvirt-workbench-mcp")
pytestmark = pytest.mark.skipif(not URL, reason="set LWM_TEST_URL")


def test_package_test_vm(tmp_path):
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)

    async def portal(vm):
        """The calls the landing page makes, within its time limits."""
        base = URL.rsplit("/", 1)[0] + "/api/v1"
        async with httpx.AsyncClient(base_url=base, timeout=60) as api:

            async def post(path, **kwargs):
                response = await api.post(f"/vms/{vm}/{path}", **kwargs)
                assert response.status_code == 200, response.text
                return response.json()

            listed = (await api.get("/vms", timeout=2)).json()["vms"]
            assert any(v["id"] == vm and v["state"] == "running" and v["ports"] for v in listed)
            await post("snapshot", json={"name": "portal"})
            await post("revert", json={"name": "portal"})
            await post("reboot?timeout=10")
            await asyncio.sleep(20)
            assert (await post("stop?timeout=10"))["state"] == "stopped"
            assert (await post("start"))["state"] == "running"
            assert (await api.get(f"/vms/{vm}/console?tail=200")).json()["logs"]
            await asyncio.sleep(30)

    async def go():
        async with Client(URL, read_timeout_seconds=1800) as client:

            async def call(tool, **arguments):
                result = await client.call_tool(tool, arguments)
                text = result.content[0].text if result.content else ""
                assert not result.is_error, text
                return result.structured_content or json.loads(text)

            async def run(*command):
                return await call("vm_exec", vm=vm, command=list(command))

            await call("image_add", name="ubuntu-26.04")
            created = await call(
                "vm_create",
                project=PROJECT,
                ssh_keys=[key.with_suffix(".pub").read_text()],
                root_login=True,
            )
            vm = created["name"]
            try:
                ssh = created["ssh"]
                login = subprocess.run(
                    [
                        "ssh",
                        "-F",
                        "/dev/null",
                        "-i",
                        str(key),
                        "-p",
                        str(ssh["port"]),
                        "-o",
                        "BatchMode=yes",
                        "-o",
                        "StrictHostKeyChecking=no",
                        "-o",
                        "UserKnownHostsFile=/dev/null",
                        f"root@{ssh['host']}",
                        "systemctl is-system-running --wait; cat /proc/1/comm",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                assert "systemd" in login.stdout, login.stderr
                assert (await run("apt-get", "update"))["exit_code"] == 0  # outbound HTTPS and DNS
                await call("vm_snapshot_create", vm=vm, snapshot="clean")
                await run("touch", "/root/marker")
                await call("vm_snapshot_revert", vm=vm, snapshot="clean")
                assert (await run("test", "-e", "/root/marker"))["exit_code"] != 0
                await run("touch", "/root/marker")
                await call("vm_reboot", vm=vm)
                assert (await run("test", "-e", "/root/marker"))["exit_code"] == 0
                await call("vm_set_keep", vm=vm, keep=True)
                assert (await call("vm_info", vm=vm))["keep"]
                await call("vm_copy_in", vm=vm, target="/root/copied", content="hello", mode="0600")
                assert (await run("stat", "-c", "%a %s", "/root/copied"))["stdout"].split() == ["600", "5"]
                await call("vm_stop", vm=vm)
                await call("vm_set_keep", vm=vm, keep=False)
                await call("vm_snapshot_create", vm=vm, snapshot="off")
                await call("vm_start", vm=vm)
                await run("rm", "/root/copied")
                await call("vm_stop", vm=vm)
                await call("vm_snapshot_revert", vm=vm, snapshot="off")
                await call("vm_start", vm=vm)
                assert (await run("test", "-e", "/root/copied"))["exit_code"] == 0
                await call("vm_snapshot_delete", vm=vm, snapshot="off")
                assert "Cloud-init" in (await call("vm_console_log", vm=vm, tail=500))["result"]
                await call("vm_reset", vm=vm)
                assert (await run("test", "-e", "/root/marker"))["exit_code"] != 0
                if share := os.environ.get("LWM_TEST_SHARE"):
                    source = os.path.join(share, f"{vm}.in")
                    with open(source, "w") as file:
                        file.write("from the share")
                    try:
                        await call("vm_copy_in", vm=vm, source=source, target="/root/in")
                        await call("vm_copy_out", vm=vm, source="/root/in", target=source + ".out")
                        with open(source + ".out") as file:
                            assert file.read() == "from the share"
                    finally:
                        for path in (source, source + ".out"):
                            if os.path.exists(path):
                                os.unlink(path)
                if os.environ.get("LWM_TEST_API"):
                    await portal(vm)
                # The LAN and the host must not be reachable from the guest.
                for target in os.environ.get("LWM_TEST_BLOCKED", "").split():
                    host, port = target.rsplit(":", 1)
                    probe = await run("timeout", "5", "bash", "-c", f"</dev/tcp/{host}/{port}")
                    assert probe["exit_code"] != 0, f"guest reaches {target}"
            finally:
                await call("vm_delete", vm=vm)

    asyncio.run(go())


@pytest.mark.skipif(not os.environ.get("LWM_TEST_PRIVATE"), reason="set LWM_TEST_PRIVATE (bridges set up)")
def test_private_network():
    async def go():
        async with Client(URL, read_timeout_seconds=1800) as client:

            async def call(tool, **arguments):
                result = await client.call_tool(tool, arguments)
                text = result.content[0].text if result.content else ""
                assert not result.is_error, text
                return result.structured_content or json.loads(text)

            async def run(vm, *command):
                return (await call("vm_exec", vm=vm["name"], command=list(command)))["exit_code"]

            await call("image_add", name="ubuntu-26.04")
            vms = []
            try:
                for _ in range(2):
                    vms.append(await call("vm_create", project=PROJECT, private_network=True))
                server, client_vm = vms
                address = server["private_network"]["address"]
                assert await run(client_vm, "ping", "-c3", "-W2", address) == 0
                probe = f"</dev/tcp/{address}/22"
                assert await run(client_vm, "bash", "-c", probe) == 0  # TCP
                # That interface leads nowhere else. (What the normal one reaches is the host firewall's job.)
                assert await run(client_vm, "ping", "-c1", "-W2", "-I", "private0", "1.1.1.1") != 0
            finally:
                for vm in vms:
                    await call("vm_delete", vm=vm["name"])

    asyncio.run(go())
