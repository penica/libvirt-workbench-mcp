import asyncio
import hashlib
import io
import json
import xml.etree.ElementTree as ET

import httpx
import pycdlib
import pytest

from libvirt_workbench_mcp import cloudinit, domain, images, server
from libvirt_workbench_mcp.config import Config, load_config
from libvirt_workbench_mcp.errors import CommandError, WorkbenchError
from libvirt_workbench_mcp.forward import Forwarder
from libvirt_workbench_mcp.ops import Workbench
from libvirt_workbench_mcp.run import check, run


def test_domain_xml_keeps_metadata(meta):
    xml = domain.domain_xml("t", meta, virt_type="kvm", bridge="br0", disk="/d&<", seed="/s", console="/c")
    assert domain.parse_meta(xml) == meta
    assert ET.fromstring(xml).find("devices/disk/source").get("file") == "/d&<"


def test_seed_image(tmp_path):
    user = cloudinit.user_data(
        hostname="t",
        user="vm",
        user_keys=["k"],
        root_keys=["r"],
        packages=["curl"],
        host_key="P",
        host_key_public="Q",
    )
    data = json.loads(user.removeprefix("#cloud-config\n"))
    assert data["disable_root"] is False and data["packages"] == ["curl"]
    cloudinit.write_seed(str(tmp_path / "seed.iso"), {"user-data": user, "meta-data": "instance-id: t\n"})
    iso = pycdlib.PyCdlib()
    iso.open(str(tmp_path / "seed.iso"))
    out = io.BytesIO()
    iso.get_file_from_iso_fp(out, rr_path="/user-data")
    assert out.getvalue().decode() == user
    assert iso.pvd.volume_identifier.strip() == b"cidata"
    iso.close()


def test_config(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('subnet = "10.5.0.0/24"\nmax_cpus = 8\n')
    config = load_config(str(path), env={"LWM_PORT": "9999"})
    assert (config.gateway, config.dns, config.port, config.max_cpus) == ("10.5.0.1", ["10.5.0.1"], 9999, 8)
    for bad in ({"address_end": 300}, {"default_cpus": 9}, {"storage_dir": "rel"}, {"share_roots": ["/"]}):
        with pytest.raises(ValueError):
            Config(**bad)
    path.write_text("nope = 1\n")
    with pytest.raises(ValueError):
        load_config(str(path), env={})


def test_run(tmp_path):
    async def go():
        assert (await run(["sh", "-c", "cat; echo e >&2; exit 2"], stdin=b"in")).code == 2
        cut = await run(["printf", "abcdef"], limit=3)
        assert (cut.stdout, cut.truncated) == ("def", True)
        with open(tmp_path / "f", "wb") as file:
            await run(["printf", "x"], stdout_file=file)
        for argv in (["false"], ["no-such-command"]):
            with pytest.raises(CommandError):
                await check(argv)
        with pytest.raises(CommandError, match="timed out"):
            await run(["sleep", "5"], timeout=0.1)

    asyncio.run(go())
    assert (tmp_path / "f").read_bytes() == b"x"


def test_forwarder():
    async def go():
        async def echo(reader, writer):
            writer.write(await reader.read(100))
            writer.close()

        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        probe = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = probe.sockets[0].getsockname()[1]
        probe.close()
        forwarder = Forwarder("127.0.0.1")
        await forwarder.open(port, "127.0.0.1", target.sockets[0].getsockname()[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"hello")
        assert await reader.read() == b"hello"
        writer.close()
        await forwarder.close_all()
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        target.close()

    asyncio.run(go())


@pytest.mark.parametrize("good", [True, False])
def test_image_download_is_verified(config, monkeypatch, good):
    body = b"image"
    digest = hashlib.sha256(body if good else b"other").hexdigest()
    name = config.images["ubuntu-26.04"].rsplit("/", 1)[1]

    def answer(request):
        if request.url.path.endswith("SHA256SUMS"):
            return httpx.Response(200, text=f"{digest} *{name}\n")
        return httpx.Response(200, content=body)

    async def qemu_info(argv, **kwargs):
        return '{"format": "qcow2"}'

    monkeypatch.setattr(images, "check", qemu_info)
    store = images.Images(config, httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    if good:
        assert asyncio.run(store.add("ubuntu-26.04"))["downloaded"]
    else:
        with pytest.raises(WorkbenchError, match="checksum"):
            asyncio.run(store.add("ubuntu-26.04"))
    assert [p.name for p in store.folder.iterdir()] == (["ubuntu-26.04.qcow2"] if good else [])


def test_tools_and_errors(config, wb: Workbench):
    mcp = server.create_server(config, wb)
    assert len(asyncio.run(mcp.list_tools())) == 21
    assert "0.6.0" in str(asyncio.run(mcp.call_tool("version", {})))
    assert server.security_settings(config).allowed_hosts == [
        "127.0.0.1:9310",
        "192.0.3.0:9310",
        "localhost:9310",
    ]


def test_bearer_auth():
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def go():
        transport = httpx.ASGITransport(server.BearerAuth(app, "t"))
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            assert (await client.get("/")).status_code == 401
            assert (await client.get("/", headers={"Authorization": "Bearer t"})).status_code == 200

    asyncio.run(go())


def test_network_config_private_interface():
    plain = json.loads(cloudinit.network_config(mac="a", address="1/24", gateway="g", dns=["g"]))
    assert list(plain["ethernets"]) == ["lan"]
    both = json.loads(
        cloudinit.network_config(mac="a", address="1/24", gateway="g", dns=["g"], private=("b", "2/24"))
    )
    private = both["ethernets"]["private0"]
    assert private["addresses"] == ["2/24"] and private["link-local"] == [] and private["optional"]
    assert "routes" not in private and "nameservers" not in private


@pytest.mark.parametrize(
    "values",
    [
        {"private_subnet": "192.168.150.0/24"},
        {"private_bridges": ["virbr-lwm"]},
        {"private_bridges": ["a", "a"]},
        {"private_bridges": ["a b"]},
    ],
)
def test_private_network_config_refused(values):
    with pytest.raises(ValueError):
        Config(**values)
