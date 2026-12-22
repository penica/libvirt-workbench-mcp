import itertools
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from libvirt_workbench_mcp import domain, ops
from libvirt_workbench_mcp.config import Config
from libvirt_workbench_mcp.errors import CommandError
from libvirt_workbench_mcp.run import Result

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIexample agent@example"


class FakeHost:
    """virsh, qemu-img, ssh-keygen and ssh, in memory."""

    def __init__(self):
        self.domains: dict[str, dict] = {}
        self.commands: list[list[str]] = []
        self.ssh: list[str] = []
        self.ssh_result = Result(0, "ok\n")
        self.boots = itertools.count(1)
        self.boot = 0

    async def check(self, argv, **kwargs):
        self.commands.append(argv)
        if argv[0] == "ssh-keygen":
            path = Path(argv[-1])
            path.write_text("PRIVATE\n")
            path.with_name(path.name + ".pub").write_text(KEY + "\n")
            return ""
        if argv[0] == "qemu-img":
            if argv[1] == "create":
                Path(argv[-2]).write_bytes(b"disk")
                return ""
            return '{"format": "qcow2"}'
        return self.virsh(*argv[3:])

    def virsh(self, command, *args):
        if command == "list":
            return "".join(f"{n}\n" for n in self.domains)
        if command == "define":
            xml = Path(args[0]).read_text()
            name = ET.fromstring(xml).findtext("name")
            self.domains[name] = {"xml": xml, "state": "shut off", "snapshots": []}
            return ""
        if command == "version":
            return "libvirt 12\n"
        name = args[0]
        if name not in self.domains:
            raise CommandError(f"failed to get domain '{name}'")
        vm = self.domains[name]
        if command == "dumpxml":
            return vm["xml"]
        if command == "domstate":
            return vm["state"] + "\n"
        if command in ("start", "resume"):
            vm["state"] = "running"
        elif command in ("destroy", "shutdown"):
            vm["state"] = "shut off"
        elif command == "reboot":
            self.boot = next(self.boots)
        elif command == "undefine":
            del self.domains[name]
        elif command == "snapshot-list":
            return "".join(f"{s}\n" for s in vm["snapshots"])
        elif command == "snapshot-create-as":
            vm["snapshots"].append(args[1])
        elif command == "snapshot-delete":
            vm["snapshots"].remove(args[1])
        elif command == "snapshot-revert":
            assert args[1] in vm["snapshots"]
        elif command == "metadata":
            new = args[args.index("--set") + 1]
            assert new.startswith("<vm ") and "xmlns" not in new  # as libvirt requires
            vm["xml"] = re.sub(r"<lwm:vm [^>]*/>", new.replace("<vm ", "<lwm:vm ", 1), vm["xml"])
        return ""

    async def run(self, argv, **kwargs):
        line = argv[-1]
        self.ssh.append(line)
        if "boot_id" in line:
            return Result(0, f"boot-{self.boot}\n")
        if stdout := kwargs.get("stdout_file"):
            stdout.write(b"from guest")
        if line in ("true",) or "cloud-init" in line:
            return Result(0)
        return self.ssh_result


@pytest.fixture
def host(monkeypatch):
    fake = FakeHost()
    monkeypatch.setattr(ops, "check", fake.check)
    monkeypatch.setattr(ops, "run", fake.run)
    return fake


class FakeForwarder:
    def __init__(self):
        self.ports: dict[int, str] = {}
        self.taken: set[int] = set()

    async def open(self, port, host, target_port=22):
        if port in self.taken:
            raise OSError("in use")
        self.ports[port] = host

    async def close(self, port):
        self.ports.pop(port, None)

    async def close_all(self):
        self.ports.clear()


@pytest.fixture
def config(tmp_path):
    (tmp_path / "projects" / "demo").mkdir(parents=True)
    (tmp_path / "share" / "demo" / "vm-share").mkdir(parents=True)
    return Config(
        storage_dir=str(tmp_path / "storage"),
        project_roots=[str(tmp_path / "projects")],
        share_roots=[str(tmp_path / "share")],
        publish_address="192.0.2.1",
        max_total_disk="100g",
        max_total_memory="6g",
    )


@pytest.fixture
def wb(config, host):
    bench = ops.Workbench(config, FakeForwarder())
    bench.images.folder.mkdir(parents=True)
    (bench.images.folder / "ubuntu-26.04.qcow2").write_bytes(b"base")
    return bench


@pytest.fixture
def meta():
    return domain.Meta(
        "demo",
        "ubuntu-26.04",
        2,
        2**31,
        2**34,
        "52:54:00:00:00:01",
        "192.168.122.200",
        22200,
        "vm",
        True,
        False,
        "2026-01-01T00:00:00+00:00",
    )
