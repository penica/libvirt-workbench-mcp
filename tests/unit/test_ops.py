import asyncio
import json
import os
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from conftest import KEY

from libvirt_workbench_mcp import domain, ops
from libvirt_workbench_mcp.errors import CommandError, PolicyError
from libvirt_workbench_mcp.run import Result


def go(coroutine):
    return asyncio.run(coroutine)


def make(wb, name="t1", **kwargs):
    return go(wb.create("demo", name=name, **kwargs))


def test_create_and_delete(wb, host):
    info = make(wb, ssh_keys=[KEY], root_login=True)
    assert info["state"] == "running" and info["project"] == "demo"
    assert info["ssh"]["command"] == "ssh -p 22200 root@192.0.3.0"
    assert wb.forwarder.ports == {22200: "192.168.150.10"}
    second = make(wb, "t2")
    assert (second["address"], second["ssh"]["port"]) == ("192.168.150.11", 22201)
    assert [v["name"] for v in go(wb.list_vms("demo"))] == ["t1", "t2"]
    go(wb.delete("t1"))
    assert list(host.domains) == ["t2"] and not wb._folder("t1").exists()
    assert wb.forwarder.ports == {22201: "192.168.150.11"}


def test_taken_port_is_skipped(wb):
    wb.forwarder.taken.add(22200)
    assert make(wb)["ssh"]["port"] == 22201


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cpus": 99},
        {"memory": "64g"},
        {"disk": "1t"},
        {"image": "nope"},
        {"image": "ubuntu-24.04"},  # configured, not downloaded
        {"user": "root"},
        {"ssh_keys": ["not a key"]},
        {"ssh_keys": [KEY + "\nssh-rsa AAAA"]},
        {"root_login": True},
        {"packages": ["x; rm -rf /"]},
    ],
)
def test_create_refused(wb, host, kwargs):
    with pytest.raises(PolicyError):
        make(wb, **kwargs)
    assert not host.domains


@pytest.mark.parametrize("project", ["..", "a/b", "missing", ""])
def test_unknown_project(wb, project):
    with pytest.raises(PolicyError):
        go(wb.create(project))


def test_totals(wb, config):
    make(wb, "a", memory="4g")
    with pytest.raises(PolicyError, match="memory"):
        make(wb, "b", memory="4g")
    go(wb.stop("a"))
    make(wb, "b", memory="4g")
    with pytest.raises(PolicyError, match="memory"):
        go(wb.start("a"))
    config.max_total_disk = "40g"
    with pytest.raises(PolicyError, match="disks"):
        make(wb, "c", memory="1g")


def test_failed_define_leaves_nothing(wb, host, monkeypatch):
    def refuse(command, *args, original=host.virsh):
        if command == "define":
            raise CommandError("bad xml")
        return original(command, *args)

    monkeypatch.setattr(host, "virsh", refuse)
    with pytest.raises(CommandError):
        make(wb)
    assert not wb.forwarder.ports and not wb._folder("t1").exists()


def test_foreign_domain_is_left_alone(wb, host):
    host.domains["win11"] = {
        "xml": "<domain><name>win11</name></domain>",
        "state": "running",
        "snapshots": [],
    }
    assert go(wb.list_vms()) == []
    for action in (wb.delete, wb.stop, wb.reset, wb.info):
        with pytest.raises(PolicyError):
            go(action("win11"))
    with pytest.raises(PolicyError):
        make(wb, "win11")
    assert host.domains["win11"]["state"] == "running"


def test_snapshots_and_reset(wb, host, config):
    make(wb)
    go(wb.snapshot_create("t1", "clean"))
    go(wb.snapshot_revert("t1", "clean"))
    assert any(line.startswith("sudo -n date") for line in host.ssh)
    config.max_snapshots = 1
    with pytest.raises(PolicyError):
        go(wb.snapshot_create("t1", "more"))
    assert go(wb.reset("t1"))["snapshots"] == []
    assert host.domains["t1"]["state"] == "running"


def test_reboot_waits_for_new_boot(wb, host):
    make(wb)
    go(wb.reboot("t1"))
    assert host.boot == 1


def test_keep_and_prune(wb):
    make(wb, "a")
    make(wb, "b")
    go(wb.set_keep("a", True))
    assert go(wb.info("a"))["keep"]
    assert go(wb.prune())["removed"] == ["b"]
    assert len(go(wb.list_vms())) == 2  # dry run
    assert go(wb.prune(older_than="1d", dry_run=False))["removed"] == []
    go(wb.prune(dry_run=False))
    assert [v["name"] for v in go(wb.list_vms())] == ["a"]


def test_exec(wb, host):
    make(wb)
    host.ssh_result = Result(3, "out", "err")
    result = go(wb.exec("t1", ["echo", "a b;c"], env={"X": "1 2"}, workdir="/root"))
    assert result["exit_code"] == 3
    assert shlex.split(host.ssh[-1]) == [
        "sudo",
        "-n",
        "timeout",
        "-k",
        "5",
        "600",
        "env",
        "-C",
        "/root",
        "X=1 2",
        "echo",
        "a b;c",
    ]
    go(wb.stop("t1"))
    with pytest.raises(PolicyError):
        go(wb.exec("t1", ["true"]))


def test_copy_stays_in_the_share(wb, config, tmp_path):
    make(wb)
    share = tmp_path / "share" / "demo" / "vm-share"
    (share / "pkg.deb").write_bytes(b"deb")
    go(wb.copy_in("t1", "/tmp/pkg.deb", source=str(share / "pkg.deb")))
    go(wb.copy_out("t1", "/var/log/x", str(share / "x.log")))
    assert (share / "x.log").read_bytes() == b"from guest"
    os.symlink("/etc/hostname", share / "link")
    for path in ("/etc/hostname", str(share / "link"), str(share / ".." / "x")):
        with pytest.raises(PolicyError):
            go(wb.copy_in("t1", "/tmp/x", source=path))
    with pytest.raises(PolicyError):
        go(wb.copy_out("t1", "/etc/shadow", str(tmp_path / "out")))


def test_share_folder_may_not_be_a_symlink(wb, tmp_path):
    make(wb)
    share = tmp_path / "share" / "demo" / "vm-share"
    share.rmdir()
    os.symlink("/etc", share)
    with pytest.raises(PolicyError):
        go(wb.copy_in("t1", "/tmp/x", source=str(share / "hostname")))


def test_console_log(wb):
    make(wb)
    (wb._folder("t1") / "console.log").write_bytes(b"a\r\n\x1b[0;32mb\x1b[0m\r\r\n\x1b]3008;x\x1b\\c\r\n")
    assert go(wb.console_log("t1", 2)) == "b\nc"


def make_in(wb, name, project="demo", **kwargs):
    return asyncio.run(wb.create(project, name=name, memory="1g", **kwargs))


def meta_of(host, name):
    return domain.parse_meta(host.domains[name]["xml"])


def nics(host, name):
    xml = ET.fromstring(host.domains[name]["xml"])
    found = xml.findall("devices/interface")
    return [(i.find("source").get("bridge"), i.find("mac").get("address")) for i in found]


@pytest.fixture
def bridges(config, tmp_path):
    (tmp_path / "projects" / "other").mkdir()
    config.private_bridges = ["virbr-lwp0", "virbr-lwp1"]
    for name in config.private_bridges:
        (Path(ops.SYSFS_NET) / name / "bridge").mkdir(parents=True)


def test_private_network_is_off_by_default(wb, host, bridges):
    info = make_in(wb, "plain")
    assert info["private_network"] is None
    assert [bridge for bridge, _ in nics(host, "plain")] == [wb.config.bridge]


def test_private_network_joins_one_project(wb, host, bridges):
    first = make_in(wb, "one", private_network=True)
    make_in(wb, "two", private_network=True)
    make_in(wb, "three", "other", private_network=True)
    one, two, three = (meta_of(host, n) for n in ("one", "two", "three"))
    assert first["private_network"] == {"interface": "private0", "address": "10.231.0.10"}
    assert one.private_bridge == two.private_bridge == "virbr-lwp0"
    assert three.private_bridge == "virbr-lwp1"
    assert (two.private_ip, three.private_ip) == ("10.231.0.11", "10.231.0.10")
    assert len({one.mac, one.private_mac, two.mac, two.private_mac}) == 4
    assert nics(host, "one") == [(wb.config.bridge, one.mac), ("virbr-lwp0", one.private_mac)]


def test_private_network_limit_and_clean_up(wb, host, config, bridges):
    config.private_bridges = ["virbr-lwp0"]
    make_in(wb, "one", private_network=True)
    with pytest.raises(PolicyError, match="in use"):
        make_in(wb, "two", "other", private_network=True)
    assert "two" not in host.domains
    make_in(wb, "three", private_network=True)  # joining the existing network is not a new one
    asyncio.run(wb.delete("one"))
    with pytest.raises(PolicyError):
        make_in(wb, "two", "other", private_network=True)
    asyncio.run(wb.delete("three"))  # the last member: the bridge is free again
    make_in(wb, "two", "other", private_network=True)
    assert meta_of(host, "two").private_bridge == "virbr-lwp0"


def test_private_network_survives_reset_and_keep(wb, host, bridges):
    make_in(wb, "one", private_network=True)
    before = meta_of(host, "one")
    asyncio.run(wb.set_keep("one", True))
    asyncio.run(wb.snapshot_create("one", "s"))
    asyncio.run(wb.snapshot_revert("one", "s"))
    asyncio.run(wb.reset("one"))
    after = meta_of(host, "one")
    assert (after.private_bridge, after.private_ip, after.private_mac) == (
        before.private_bridge,
        before.private_ip,
        before.private_mac,
    )
    assert len(nics(host, "one")) == 2


@pytest.mark.parametrize("configured", [[], ["virbr-none"]])
def test_private_network_not_set_up(wb, host, config, configured):
    config.private_bridges = configured
    with pytest.raises(PolicyError, match="not set up|does not exist"):
        make_in(wb, "one", private_network=True)
    assert host.domains == {}


def test_private_traffic_counts_as_use(wb, host, bridges, monkeypatch):
    make_in(wb, "one", private_network=True)
    meta = meta_of(host, "one")
    stats = Path(ops.SYSFS_NET) / "tap8" / "statistics"
    stats.mkdir(parents=True)
    real = host.check

    async def check(argv, **kwargs):
        if argv[0] == "bridge" and argv[-1] == "virbr-lwp0":
            return json.dumps([{"mac": meta.private_mac, "ifname": "tap8"}])
        return await real(argv, **kwargs)

    monkeypatch.setattr(ops, "check", check)
    for way in ("rx", "tx"):
        (stats / f"{way}_bytes").write_text("0")
    assert asyncio.run(wb._activity("one", meta, "running")) is None  # first sample
    (stats / "rx_bytes").write_text("100000000")  # the main NIC stays silent
    assert asyncio.run(wb._activity("one", meta, "running")) == "net"


def test_metadata_without_private_fields(meta):
    element = domain.meta_element(meta)
    for name in ("private_bridge", "private_ip", "private_mac"):
        del element.attrib[name]
    root = ET.Element("domain")
    ET.SubElement(root, "metadata").append(element)
    assert domain.parse_meta(ET.tostring(root, encoding="unicode")) == meta


EXTRA = "/dev/disk/by-id/virtio-lwm-extra"


def disks(host, name):
    xml = ET.fromstring(host.domains[name]["xml"])
    return [(d.find("target").get("dev"), d.findtext("serial")) for d in xml.findall("devices/disk")]


def test_extra_disk_is_off_by_default(wb, host):
    info = make(wb)
    assert info["extra_disk"] is None
    assert disks(host, "t1") == [("vda", None), ("sda", None)]
    assert not (wb.storage / "vms" / "t1" / "extra.qcow2").exists()


def test_extra_disk(wb, host):
    info = make(wb, extra_disk="4g")
    assert info["extra_disk"] == {"size_bytes": 4 * 1024**3, "device": EXTRA}
    assert disks(host, "t1") == [("vda", None), ("sda", None), ("vdb", "lwm-extra")]
    path = wb.storage / "vms" / "t1" / "extra.qcow2"
    assert path.is_file()
    path.write_bytes(b"used")
    assert go(wb.reset("t1"))["extra_disk"]["size_bytes"] == 4 * 1024**3
    assert path.read_bytes() == b"disk"  # blank again
    go(wb.delete("t1"))
    assert not path.exists()


@pytest.mark.parametrize("size", ["1m", "21g", "0", "x"])
def test_extra_disk_size_is_limited(wb, host, size):
    with pytest.raises((PolicyError, ValueError)):
        make(wb, extra_disk=size)
    assert not host.domains


def test_extra_disk_counts_in_total(wb, host, config):
    config.max_total_disk = "20g"
    with pytest.raises(PolicyError, match="disks"):
        make(wb, extra_disk="6g")
    make(wb, extra_disk="4g")
    assert wb._disk_used({"t1": meta_of(host, "t1")}) >= 19 * 1024**3


def test_extra_disk_is_removed_when_creation_fails(wb, host, monkeypatch):
    async def fail(argv, **kwargs):
        if "define" in argv:
            raise CommandError("no")
        return await host.check(argv, **kwargs)

    monkeypatch.setattr(ops, "check", fail)
    with pytest.raises(CommandError):
        make(wb, extra_disk="1g")
    assert not (wb.storage / "vms" / "t1").exists()
