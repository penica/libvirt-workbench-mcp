"""VM operations and policy."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import cloudinit, domain, idle
from .config import Config, parse_bytes, parse_duration
from .errors import CommandError, ConflictError, NotFoundError, PolicyError, WorkbenchError
from .forward import Forwarder
from .images import Images
from .run import Result, check, run

log = logging.getLogger("libvirt_workbench_mcp")

# Terminal control sequences in the serial console
_ESCAPES = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|P[^\x1b]*\x1b\\|.)|\r")
SYSFS_NET = "/sys/class/net"
_EXTRA_DEVICE = f"/dev/disk/by-id/virtio-{domain.EXTRA_SERIAL}"
_STATES = {"shut off": "stopped", "pmsuspended": "paused", "in shutdown": "stopping"}
_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,50}[a-z0-9])?")
_PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]*(=[A-Za-z0-9.+:~-]+)?")
_SSH_KEY = re.compile(r"(ssh-(ed25519|rsa)|ecdsa-sha2-\S+|sk-\S+) [A-Za-z0-9+/=]+( [^\r\n]*)?")


def _match(pattern: re.Pattern, value: str, what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise PolicyError(f"invalid {what}: {value!r}")
    return value


def _random_mac() -> str:
    return "52:54:00:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(3))


def _allocated(path: Path) -> int:
    return path.stat().st_blocks * 512 if path.is_file() else 0


def _span(seconds: float) -> str:
    return f"{seconds / 86400:.1f} days" if seconds >= 86400 else f"{seconds / 3600:.1f} hours"


class Workbench:
    def __init__(self, config: Config, forwarder: Forwarder | None = None, images: Images | None = None):
        self.config = config
        self.storage = Path(config.storage_dir)
        self.forwarder = forwarder or Forwarder(config.publish_address)
        self.images = images or Images(config)
        self._allocation = asyncio.Lock()  # names, addresses, ports and totals
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.records = idle.Records(config)
        self._samples: dict[str, tuple] = {}  # name: time, CPU ns, bridge port, network bytes
        self._ports: dict[tuple[str, str], str] = {}  # name, MAC: that NIC's port on its bridge
        self._load: dict[str, dict] = {}  # name: what the last two samples measured
        self._busy: dict[str, int] = {}  # busy samples in a row
        self._console: dict[str, int] = {}  # size of the console log at the last sample
        self._inflight: Counter[str] = Counter()  # guest calls that are running

    # --- host commands ---

    async def virsh(self, *args: str, timeout: float = 120) -> str:
        try:
            return await check(["virsh", "-c", self.config.uri, *args], timeout=timeout)
        except CommandError as exc:
            if re.search("failed to get domain|snapshot not found", str(exc)):
                raise NotFoundError(str(exc)) from exc
            raise

    def _folder(self, name: str) -> Path:
        return self.storage / "vms" / name

    async def _keypair(self, path: Path, comment: str) -> str:
        """Create an SSH key pair if missing; returns the public key."""
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            await check(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(path)])
        return path.with_name(path.name + ".pub").read_text().strip()

    async def server_key(self) -> str:
        return await self._keypair(self.storage / "keys" / "id_ed25519", "libvirt-workbench-mcp")

    # --- lookup ---

    async def _meta(self, name: str) -> domain.Meta:
        _match(_NAME, name, "VM name")
        meta = domain.parse_meta(await self.virsh("dumpxml", name))
        if not meta:
            raise PolicyError(f"{name!r} was not created by this server and is left alone")
        return meta

    async def _use(self, name: str, action: str) -> domain.Meta:
        """_meta for a call about this VM, which counts as activity."""
        meta = await self._meta(name)
        self._note(name, action)
        return meta

    def _note(self, name: str, action: str) -> None:
        log.info("vm %s: %s", name, action)
        self.records.touch(name, action)

    @contextlib.asynccontextmanager
    async def _guest_call(self, name: str, action: str):
        """A running VM for a call that takes a while: the VM is in use until it returns."""
        self._inflight[name] += 1
        meta = None
        try:
            meta = await self._use(name, action)
            if await self._state(name) != "running":
                raise ConflictError(f"{name} is not running")
            yield meta
        finally:
            self._inflight[name] -= 1
            if meta:
                self.records.touch(name, action)

    async def _all(self) -> dict[str, domain.Meta]:
        result = {}
        for name in await self._names():
            try:
                xml = await self.virsh("dumpxml", name)
            except CommandError:
                if name in await self._names():
                    raise
                continue  # deleted meanwhile
            if meta := domain.parse_meta(xml):
                result[name] = meta
        return result

    async def _names(self) -> list[str]:
        return [n for n in (await self.virsh("list", "--all", "--name")).splitlines() if n.strip()]

    async def _state(self, name: str) -> str:
        return (await self.virsh("domstate", name)).strip()

    async def _snapshots(self, name: str) -> list[str]:
        return (await self.virsh("snapshot-list", name, "--name")).split()

    def _summary(self, name: str, meta: domain.Meta, state: str) -> dict:
        forwarded = bool(meta.ssh_port and self.config.publish_address)
        host = self.config.publish_address if forwarded else meta.ip
        port = meta.ssh_port if forwarded else 22
        private = {"interface": "private0", "address": meta.private_ip} if meta.private_bridge else None
        login = "root" if meta.root_login else meta.user
        return {
            "name": name,
            "project": meta.project,
            "state": state,
            "image": meta.image,
            "cpus": meta.cpus,
            "memory_bytes": meta.memory,
            "disk_bytes": meta.disk,
            "extra_disk": {"size_bytes": meta.extra_disk, "device": _EXTRA_DEVICE}
            if meta.extra_disk
            else None,
            "keep": meta.keep,
            "created": meta.created,
            "load": self._load.get(name),
            **self.records.status(self.records.load(name), running=state != "shut off", keep=meta.keep),
            "address": meta.ip,
            "private_network": private,
            "ssh": {"host": host, "port": port, "user": login, "command": f"ssh -p {port} {login}@{host}"},
        }

    async def list_vms(self, project: str | None = None) -> list[dict]:
        return [
            self._summary(name, meta, await self._state(name))
            for name, meta in (await self._all()).items()
            if project is None or meta.project == project
        ]

    async def info(self, name: str) -> dict:
        await self._use(name, "vm_info")
        return await self._info(name)

    async def _info(self, name: str) -> dict:
        """info for the answer of another call, which already counted."""
        meta = await self._meta(name)
        return {
            **self._summary(name, meta, await self._state(name)),
            "snapshots": await self._snapshots(name),
            "host_key": self._public_host_key(name),
        }

    async def _entry(self, name: str) -> dict | None:
        """One VM for the portal. A domain the server did not create has only its name and state."""
        try:
            meta = domain.parse_meta(await self.virsh("dumpxml", name))
            state = await self._state(name)
            snapshots = await self._snapshots(name) if meta else []
        except NotFoundError:
            return None  # deleted meanwhile
        disks = [self._folder(name) / file for file in ("disk.qcow2", "extra.qcow2")]
        ports = []
        if meta and meta.ssh_port and self.config.publish_address:
            ports.append(
                {
                    "host_ip": self.config.publish_address,
                    "host_port": meta.ssh_port,
                    "container_port": 22,
                    "protocol": "tcp",
                }
            )
        return {
            "id": name,
            "name": name,
            "project": meta.project if meta else None,
            "image": meta.image if meta else None,
            "state": _STATES.get(state, state),
            "exit_code": None,
            "created": meta.created if meta else None,
            "started": None,
            "ports": ports,
            "gpu": False,
            "disk_bytes": sum(map(_allocated, disks)) if meta and disks[0].is_file() else None,
            "keep": meta.keep if meta else False,
            "cpus": meta.cpus if meta else None,
            "memory_bytes": meta.memory if meta else None,
            "address": meta.ip if meta else None,
            "snapshots": snapshots,
            "load": self._load.get(name),
            **self.records.status(
                self.records.load(name) if meta else {},
                running=state != "shut off",
                keep=bool(meta and meta.keep),
            ),
        }

    async def overview(self, project: str | None = None) -> list[dict]:
        entries = await asyncio.gather(*(self._entry(name) for name in await self._names()))
        return [e for e in entries if e and (project is None or e["project"] == project)]

    async def state(self, name: str) -> str:
        await self._meta(name)
        state = await self._state(name)
        return _STATES.get(state, state)

    async def remove(self, name: str, force: bool = False) -> dict:
        if not force and await self.state(name) != "stopped":
            raise ConflictError(f"{name} is not stopped")
        return await self.delete(name)

    def _public_host_key(self, name: str) -> str | None:
        path = self._folder(name) / "host_key.pub"
        return path.read_text().strip() if path.is_file() else None

    # --- limits ---

    def _check_project(self, project: str) -> str:
        _match(_PROJECT, project, "project name")
        roots = self.config.project_roots
        if roots and not any(os.path.isdir(os.path.join(root, project)) for root in roots):
            raise PolicyError(f"no project folder {project!r} under {', '.join(roots)}")
        return project

    def _disk_used(self, vms: dict[str, domain.Meta]) -> int:
        total = self.images.total_bytes()
        for name, meta in vms.items():
            folder = self._folder(name)
            total += max(meta.disk, _allocated(folder / "disk.qcow2"))
            total += max(meta.extra_disk, _allocated(folder / "extra.qcow2"))
        return total

    async def _check_memory(self, vms: dict[str, domain.Meta], extra: int) -> None:
        running = 0
        for name, meta in vms.items():
            if await self._state(name) != "shut off":
                running += meta.memory
        if running + extra > parse_bytes(self.config.max_total_memory):
            raise PolicyError(f"running VMs would exceed {self.config.max_total_memory} of memory")

    def _free_address(self, vms) -> str:
        network = ipaddress.IPv4Network(self.config.subnet)
        used = {meta.ip for meta in vms.values()}
        for number in range(self.config.address_start, self.config.address_end + 1):
            if (address := str(network.network_address + number)) not in used:
                return address
        raise PolicyError("no free guest address")

    def _private_network(self, vms: dict[str, domain.Meta], project: str) -> tuple[str, str]:
        """(bridge, address) for a new member of the project's private network.

        A bridge belongs to a project as long as a VM of the project is on it; nothing else is recorded.
        """
        own = (m.private_bridge for m in vms.values() if m.project == project and m.private_bridge)
        bridge = next(own, "")
        if not bridge:
            used = {meta.private_bridge for meta in vms.values()}
            bridge = next((b for b in self.config.private_bridges if b not in used), "")
            if not bridge:
                raise PolicyError(f"all {len(self.config.private_bridges)} private networks are in use")
        if not os.path.isdir(os.path.join(SYSFS_NET, bridge, "bridge")):
            raise PolicyError(f"the private bridge {bridge!r} does not exist on the host")
        used = {meta.private_ip for meta in vms.values() if meta.private_bridge == bridge}
        hosts = ipaddress.IPv4Network(self.config.private_subnet).hosts()
        address = next((str(h) for n, h in enumerate(hosts) if n >= 9 and str(h) not in used), "")
        if not address:
            raise PolicyError("no free address on the private network")
        return bridge, address

    async def _open_port(self, vms, address: str) -> int:
        if not self.config.publish_address:
            return 0
        used = {meta.ssh_port for meta in vms.values()}
        for port in range(self.config.forward_port_start, self.config.forward_port_end + 1):
            if port in used:
                continue
            try:
                await self.forwarder.open(port, address)
                return port
            except OSError:
                continue
        raise PolicyError("no free SSH forward port")

    async def add_image(self, image: str, refresh: bool = False) -> dict:
        @contextlib.asynccontextmanager
        async def unused():
            async with self._allocation:
                if any(meta.image == image for meta in (await self._all()).values()):
                    raise PolicyError("delete the VMs that use this image before refreshing it")
                yield

        return await self.images.add(image, refresh, unused)

    # --- create and delete ---

    async def create(
        self,
        project: str,
        *,
        name: str | None = None,
        image: str | None = None,
        cpus: int | None = None,
        memory: str | None = None,
        disk: str | None = None,
        user: str = "vm",
        ssh_keys: list[str] | None = None,
        root_login: bool = False,
        packages: list[str] | None = None,
        keep: bool = False,
        wait: bool = True,
        private_network: bool = False,
        extra_disk: str | None = None,
    ) -> dict:
        config = self.config
        self._check_project(project)
        slug = re.sub(r"[^a-z0-9]+", "-", project.lower()).strip("-")[:40] or "vm"
        name = _match(_NAME, name or f"{slug}-{secrets.token_hex(3)}", "VM name")
        image = image or config.default_image
        base = self.images.path(image)
        if not base.is_file():
            raise PolicyError(f"image {image!r} is not downloaded yet; call image_add first")
        cpus = config.default_cpus if cpus is None else cpus
        if not 1 <= cpus <= config.max_cpus:
            raise PolicyError(f"cpus must be between 1 and {config.max_cpus}")
        memory_bytes = parse_bytes(memory or config.default_memory)
        disk_bytes = parse_bytes(disk or config.default_disk)
        if not 256 * 1024**2 <= memory_bytes <= parse_bytes(config.max_memory):
            raise PolicyError(f"memory must be between 256m and {config.max_memory}")
        if not 4 * 1024**3 <= disk_bytes <= parse_bytes(config.max_disk):
            raise PolicyError(f"disk must be between 4g and {config.max_disk}")
        extra_bytes = 0
        if extra_disk is not None:
            extra_bytes = parse_bytes(extra_disk)
            if not 64 * 1024**2 <= extra_bytes <= parse_bytes(config.max_extra_disk):
                raise PolicyError(f"extra_disk must be between 64m and {config.max_extra_disk}")
        _match(_USER, user, "user name")
        if user == "root":
            raise PolicyError("user must not be root; use root_login=true")
        keys = [_match(_SSH_KEY, key.strip(), "SSH public key") for key in ssh_keys or []]
        if root_login and not keys:
            raise PolicyError("root_login needs ssh_keys")
        packages = [_match(_PACKAGE, p, "package name") for p in packages or []]
        if private_network and not config.private_bridges:
            raise PolicyError("private networks are not set up on this server")
        server_key = await self.server_key()

        async with self._locks[name]:
            async with self._allocation:
                vms = await self._all()
                if name in await self._names():
                    raise ConflictError(f"a domain named {name!r} exists already")
                if len(vms) >= config.max_vms:
                    raise PolicyError(f"limit of {config.max_vms} VMs reached")
                if self._disk_used(vms) + disk_bytes + extra_bytes > parse_bytes(config.max_total_disk):
                    raise PolicyError(f"VM disks would exceed {config.max_total_disk}; delete VMs first")
                await self._check_memory(vms, memory_bytes)
                address = self._free_address(vms)
                private_bridge, private_ip = (
                    self._private_network(vms, project) if private_network else ("", "")
                )
                port = await self._open_port(vms, address)
                meta = domain.Meta(
                    project=project,
                    image=image,
                    cpus=cpus,
                    memory=memory_bytes,
                    disk=disk_bytes,
                    mac=_random_mac(),
                    ip=address,
                    ssh_port=port,
                    user=user,
                    root_login=root_login,
                    keep=keep,
                    created=idle.now().isoformat(),
                    private_bridge=private_bridge,
                    private_ip=private_ip,
                    private_mac=_random_mac() if private_bridge else "",
                    extra_disk=extra_bytes,
                )
                folder = self._folder(name)
                try:
                    shutil.rmtree(folder, ignore_errors=True)
                    folder.mkdir(parents=True, mode=0o700)
                    await self._build(name, meta, base, server_key, keys, packages)
                except BaseException:
                    shutil.rmtree(folder, ignore_errors=True)
                    await self.forwarder.close(port)
                    raise
        self._note(name, "vm_create")
        try:
            async with self._locks[name]:
                await self._start(name, meta)
            if wait:
                await self._wait_ready(name, meta)
        except WorkbenchError as exc:
            message = f"VM {name!r} was created but is not ready (vm_delete removes it): {exc}"
            raise CommandError(message) from exc
        return await self._info(name)

    async def _build(self, name, meta, base: Path, server_key, keys, packages) -> None:
        folder = self._folder(name)
        await self._overlay(folder, base, meta.disk)
        await self._blank(folder, meta.extra_disk)
        public = await self._keypair(folder / "host_key", name)
        prefix = ipaddress.IPv4Network(self.config.subnet).prefixlen
        private = None
        if meta.private_bridge:
            private_prefix = ipaddress.IPv4Network(self.config.private_subnet).prefixlen
            private = (meta.private_mac, f"{meta.private_ip}/{private_prefix}")
        cloudinit.write_seed(
            str(folder / "seed.iso"),
            {
                "meta-data": f"instance-id: {name}-{secrets.token_hex(4)}\nlocal-hostname: {name}\n",
                "user-data": cloudinit.user_data(
                    hostname=name,
                    user=meta.user,
                    user_keys=[server_key, *keys],
                    root_keys=keys if meta.root_login else [],
                    packages=packages,
                    host_key=(folder / "host_key").read_text(),
                    host_key_public=public,
                ),
                "network-config": cloudinit.network_config(
                    mac=meta.mac,
                    address=f"{meta.ip}/{prefix}",
                    gateway=self.config.gateway,
                    dns=self.config.dns,
                    private=private,
                ),
            },
        )
        (folder / "known_hosts").write_text(f"{meta.ip} {public}\n")
        xml = domain.domain_xml(
            name,
            meta,
            virt_type=self.config.virt_type,
            bridge=self.config.bridge,
            disk=str(folder / "disk.qcow2"),
            seed=str(folder / "seed.iso"),
            console=str(folder / "console.log"),
            extra=str(folder / "extra.qcow2"),
        )
        with tempfile.NamedTemporaryFile("w", suffix=".xml") as file:
            file.write(xml)
            file.flush()
            await self.virsh("define", file.name)

    async def _overlay(self, folder: Path, base: Path, size: int) -> None:
        await check(
            [
                "qemu-img",
                "create",
                "-q",
                "-f",
                "qcow2",
                "-F",
                "qcow2",
                "-b",
                str(base),
                str(folder / "disk.qcow2"),
                str(size),
            ]
        )

    async def _blank(self, folder: Path, size: int) -> None:
        """The optional second disk, empty."""
        if size:
            path = str(folder / "extra.qcow2")
            await check(["qemu-img", "create", "-q", "-f", "qcow2", path, str(size)])

    async def delete(self, name: str) -> dict:
        async with self._locks[name]:
            await self._delete(name, await self._meta(name))
            log.info("vm %s: deleted", name)
        return {"name": name, "deleted": True}

    async def _delete(self, name: str, meta: domain.Meta) -> None:
        """With the VM's lock held."""
        if await self._state(name) != "shut off":
            await self.virsh("destroy", name)
        await self.virsh("undefine", name, "--snapshots-metadata")
        await self.forwarder.close(meta.ssh_port)
        self.records.withdraw(self.records.load(name))
        shutil.rmtree(self._folder(name), ignore_errors=True)
        self._forget(name)

    def _forget(self, name: str) -> None:
        for samples in (self._samples, self._busy, self._console, self._load):
            samples.pop(name, None)
        for key in [k for k in self._ports if k[0] == name]:
            del self._ports[key]

    async def extend(self, name: str, hours: float, reason: str) -> dict:
        """Postpone the idle shutdown until this long from now."""
        limit = parse_duration(self.config.extend_max) / 3600
        if not 0 < hours <= limit:
            raise PolicyError(f"hours must be more than 0 and at most {limit:g}")
        reason = " ".join(str(reason).split())
        if not 0 < len(reason) <= 200:
            raise PolicyError("give a reason of at most 200 characters")
        async with self._locks[name]:
            await self._use(name, "vm_extend")
            until = idle.later(idle.now().isoformat(), hours * 3600)
            record = {**self.records.load(name), "extended_until": until, "extend_reason": reason}
            self.records.save(name, record)
        log.info("vm %s: shutdown postponed until %s: %s", name, until, reason)
        return {"name": name, "extended_until": until, "reason": reason}

    async def set_keep(self, name: str, keep: bool) -> dict:
        async with self._locks[name]:
            meta = await self._use(name, "vm_set_keep")
            meta.keep = keep
            live = ["--live"] if await self._state(name) != "shut off" else []
            await self.virsh(
                "metadata",
                name,
                domain.NAMESPACE,
                "--key",
                domain.KEY,
                "--config",
                *live,
                "--set",
                domain.meta_xml(meta),
            )
        return {"name": name, "keep": keep}

    # --- lifecycle ---

    async def _start(self, name: str, meta: domain.Meta) -> None:
        state = await self._state(name)
        if state == "paused":
            await self.virsh("resume", name)
        elif state == "shut off":
            async with self._allocation:
                await self._check_memory(await self._all(), meta.memory)
                await self.virsh("start", name)

    async def start(self, name: str, wait: bool = True) -> dict:
        async with self._locks[name]:
            meta = await self._use(name, "vm_start")
            await self._start(name, meta)
        if wait:
            await self._wait_ready(name, meta)
        return await self._info(name)

    async def _shutdown(self, name: str, timeout: int, force: bool) -> None:
        state = await self._state(name)
        if state == "shut off":
            return
        if not force:
            if state == "paused":
                await self.virsh("resume", name)
            await self.virsh("shutdown", name)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if await self._state(name) == "shut off":
                    return
                await asyncio.sleep(1)
        await self.virsh("destroy", name)

    async def stop(self, name: str, timeout: int = 60, force: bool = False) -> dict:
        async with self._locks[name]:
            await self._use(name, "vm_stop")
            await self._shutdown(name, timeout, force)
        return await self._info(name)

    async def reboot(self, name: str, wait: bool = True) -> dict:
        async with self._locks[name]:
            meta = await self._use(name, "vm_reboot")
            if await self._state(name) != "running":
                raise ConflictError("only a running VM can be rebooted")
            before = await self._boot_id(name, meta)
            await self.virsh("reboot", name)
        if wait:
            await self._wait_ready(name, meta, not_boot_id=before)
        return await self._info(name)

    async def reset(self, name: str, wait: bool = True) -> dict:
        """Throw away the disk and every snapshot; boot again from the base image."""
        async with self._locks[name]:
            meta = await self._use(name, "vm_reset")
            base = self.images.path(meta.image)
            if not base.is_file():
                raise PolicyError(f"base image {meta.image!r} is missing")
            await self._shutdown(name, 0, force=True)
            for snapshot in await self._snapshots(name):
                await self.virsh("snapshot-delete", name, snapshot, "--metadata")
            await self._overlay(self._folder(name), base, meta.disk)
            await self._blank(self._folder(name), meta.extra_disk)
            await self._start(name, meta)
        if wait:
            await self._wait_ready(name, meta)
        return await self._info(name)

    # --- snapshots ---

    async def snapshot_create(self, name: str, snapshot: str) -> dict:
        _match(_NAME, snapshot, "snapshot name")
        async with self._locks[name]:
            meta = await self._use(name, "vm_snapshot_create")
            existing = await self._snapshots(name)
            if len(existing) >= self.config.max_snapshots:
                raise PolicyError(f"limit of {self.config.max_snapshots} snapshots reached")
            extra = 0 if await self._state(name) == "shut off" else meta.memory
            async with self._allocation:
                if self._disk_used(await self._all()) + extra > parse_bytes(self.config.max_total_disk):
                    raise PolicyError(f"the snapshot could exceed {self.config.max_total_disk} of disk")
                await self.virsh("snapshot-create-as", name, snapshot, timeout=900)
        return {"name": name, "snapshot": snapshot}

    async def snapshot_revert(self, name: str, snapshot: str) -> dict:
        _match(_NAME, snapshot, "snapshot name")
        async with self._locks[name]:
            meta = await self._use(name, "vm_snapshot_revert")
            async with self._allocation:
                if await self._state(name) == "shut off":
                    await self._check_memory(await self._all(), meta.memory)
                await self.virsh("snapshot-revert", name, snapshot, timeout=900)
            if await self._state(name) == "running":
                # The guest clock stands at the time of the snapshot; apt and TLS need the real one.
                # Best effort: the revert has happened even if the guest does not answer.
                with contextlib.suppress(CommandError):
                    await self._wait_ssh(name, meta, time.monotonic() + 30)
                    await self._ssh(name, meta, f"sudo -n date -u -s @{int(time.time())}", timeout=10)
        return await self._info(name)

    async def snapshot_delete(self, name: str, snapshot: str) -> dict:
        _match(_NAME, snapshot, "snapshot name")
        async with self._locks[name]:
            await self._use(name, "vm_snapshot_delete")
            await self.virsh("snapshot-delete", name, snapshot, timeout=900)
        return {"name": name, "deleted_snapshot": snapshot}

    # --- guest access ---

    async def _ssh(self, name: str, meta: domain.Meta, command: str, **kwargs) -> Result:
        folder = self._folder(name)
        argv = [
            "ssh",
            "-F",
            "/dev/null",
            "-i",
            str(self.storage / "keys" / "id_ed25519"),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={folder / 'known_hosts'}",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "LogLevel=ERROR",
            f"{meta.user}@{meta.ip}",
            command,
        ]
        return await run(argv, **kwargs)

    async def _wait_ssh(self, name: str, meta: domain.Meta, deadline: float) -> None:
        while True:
            result = await self._ssh(name, meta, "true", timeout=20)
            if result.code == 0:
                return
            if await self._state(name) == "shut off":
                raise CommandError(f"{name} shut off while booting; see vm_console_log")
            if time.monotonic() >= deadline:
                raise CommandError(f"SSH not reachable: {result.stderr.strip()}; see vm_console_log")
            await asyncio.sleep(2)

    async def _boot_id(self, name: str, meta: domain.Meta) -> str | None:
        result = await self._ssh(name, meta, "cat /proc/sys/kernel/random/boot_id", timeout=20)
        return result.stdout.strip() if result.code == 0 else None

    async def _wait_ready(self, name: str, meta: domain.Meta, not_boot_id: str | None = None) -> None:
        deadline = time.monotonic() + parse_duration(self.config.boot_timeout)
        while True:
            await self._wait_ssh(name, meta, deadline)
            if not not_boot_id or await self._boot_id(name, meta) not in (None, not_boot_id):
                break
            if time.monotonic() >= deadline:
                raise CommandError(f"{name} did not reboot in time")
            await asyncio.sleep(2)
        remaining = max(30, deadline - time.monotonic())
        result = await self._ssh(name, meta, "sudo -n cloud-init status --wait", timeout=remaining)
        if result.code not in (0, 2):  # 2: finished with recoverable errors
            raise CommandError(f"cloud-init failed: {result.stdout.strip()} {result.stderr.strip()}")

    async def exec(
        self,
        name: str,
        command: list[str],
        *,
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        root: bool = True,
        timeout: int = 600,
    ) -> dict:
        async with self._guest_call(name, "vm_exec") as meta:
            if not command:
                raise PolicyError("command must not be empty")
            for key in env or {}:
                _match(re.compile(r"[A-Za-z_][A-Za-z0-9_]*"), key, "environment variable name")
            argv = ["timeout", "-k", "5", str(timeout), "env"]
            argv += ["-C", workdir] if workdir else []
            argv += [f"{key}={value}" for key, value in (env or {}).items()]
            argv += command
            line = shlex.join(argv)
            if root:
                line = "sudo -n " + line
            result = await self._ssh(
                name,
                meta,
                line,
                stdin=None if stdin is None else stdin.encode(),
                timeout=timeout + 30,
                limit=parse_bytes(self.config.max_output),
            )
            return {
                "exit_code": result.code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "truncated": result.truncated,
            }

    def _share_path(self, meta: domain.Meta, path: str) -> str:
        """A host path inside the VM project's share folder, with symlinks resolved."""
        # Only the root is resolved: a share folder that is itself a symlink leads outside and is refused.
        folders = [
            os.path.join(os.path.realpath(root), meta.project, self.config.share_subdir)
            for root in self.config.share_roots
        ]
        real = os.path.realpath(path)
        if not os.path.isabs(path) or not any(real.startswith(folder + os.sep) for folder in folders):
            allowed = ", ".join(folders) or "none configured"
            raise PolicyError(f"the file must be inside the project's share folder ({allowed})")
        return real

    async def copy_in(
        self,
        name: str,
        target: str,
        source: str | None = None,
        content: str | None = None,
        mode: str = "0644",
    ) -> dict:
        async with self._guest_call(name, "vm_copy_in") as meta:
            if (source is None) == (content is None):
                raise PolicyError("give exactly one of source and content")
            _match(re.compile(r"[0-7]{3,4}"), mode, "mode")
            line = shlex.join(["sudo", "-n", "sh", "-c", 'cat > "$1" && chmod "$2" "$1"', "sh", target, mode])
            if source is None:
                result = await self._ssh(name, meta, line, stdin=content.encode(), timeout=600)
            else:
                with open(self._share_path(meta, source), "rb") as file:
                    result = await self._ssh(name, meta, line, stdin_file=file, timeout=1800)
            if result.code:
                raise CommandError(result.stderr.strip() or "copy failed")
            return {"name": name, "target": target}

    async def copy_out(self, name: str, source: str, target: str) -> dict:
        async with self._guest_call(name, "vm_copy_out") as meta:
            real = self._share_path(meta, target)
            partial = f"{real}.{secrets.token_hex(4)}.part"
            line = shlex.join(["sudo", "-n", "cat", "--", source])
            try:
                with open(partial, "xb") as file:
                    result = await self._ssh(name, meta, line, stdout_file=file, timeout=1800)
                if result.code:
                    raise CommandError(result.stderr.strip() or "copy failed")
                os.replace(partial, real)
            finally:
                Path(partial).unlink(missing_ok=True)
            return {"name": name, "target": real, "bytes": os.path.getsize(real)}

    async def console_log(self, name: str, tail: int = 200) -> str:
        await self._use(name, "vm_console_log")
        path = self._folder(name) / "console.log"
        if not path.is_file():
            return ""
        with open(path, "rb") as file:
            file.seek(max(0, path.stat().st_size - parse_bytes(self.config.max_output)))
            text = file.read().decode(errors="replace")
        return "\n".join(_ESCAPES.sub("", text).splitlines()[-max(1, tail) :])

    # --- upkeep ---

    async def prune(self, project: str | None = None, older_than: str = "0s", dry_run: bool = True) -> dict:
        limit = parse_duration(older_than)
        names = [
            name
            for name, meta in (await self._all()).items()
            if not meta.keep
            and (project is None or meta.project == project)
            and idle.age(self.records.load(name).get("last_activity") or meta.created) >= limit
        ]
        removed, failed = [], {}
        for name in names:
            if dry_run:
                removed.append(name)
                continue
            try:
                log.info("prune: deleting %s", name)
                await self.delete(name)
                removed.append(name)
            except WorkbenchError as exc:
                failed[name] = str(exc)
        return {"removed": removed, "failed": failed, "dry_run": dry_run}

    # --- idle clean-up ---

    async def _port_bytes(self, name: str, meta: domain.Meta) -> tuple[tuple[str, ...], int]:
        """The VM's bridge ports and the bytes they have carried, on the private network too.

        A port is "" if unknown. Ports are found by the guest's MAC addresses. libvirt's own interface
        statistics are not used: in a session it can name a different interface.
        """
        nics = [(meta.mac, self.config.bridge)]
        if meta.private_bridge:
            nics.append((meta.private_mac, meta.private_bridge))
        ports, total = [], 0
        for mac, bridge in nics:
            try:
                entries = json.loads(await check(["bridge", "-j", "fdb", "show", "br", bridge]))
                for entry in entries:
                    if entry.get("mac") == mac and entry.get("ifname") != bridge:
                        self._ports[name, mac] = entry["ifname"]
                # An entry ages out while the guest is silent; the port stays the same while the VM runs
                port = self._ports.get((name, mac), "")
                if port:
                    folder = Path(SYSFS_NET) / port / "statistics"
                    total += sum(int((folder / f"{way}_bytes").read_text()) for way in ("rx", "tx"))
            except (OSError, ValueError, WorkbenchError) as exc:
                log.warning("cannot read network use of %s: %s", name, exc)
                port = ""
            ports.append(port)
        return tuple(ports), total

    async def _activity(self, name: str, meta: domain.Meta, state: str) -> str | None:
        """What uses the VM now: a word for it, "" for nothing, None if that cannot be told yet."""
        ssh = bool(meta.ssh_port) and self.forwarder.used(meta.ssh_port)
        if state == "shut off":
            self._forget(name)
            return "ssh" if ssh else ""
        text = await self.virsh("domstats", name, "--vcpu")
        values = dict(line.strip().split("=", 1) for line in text.splitlines() if "=" in line)
        # What the guest ran. The QEMU process as a whole (cpu.time) uses a few percent even when it is idle.
        cpu = sum(int(v) for k, v in values.items() if re.fullmatch(r"vcpu\.\d+\.time", k))
        ports, net = await self._port_bytes(name, meta)
        log_file = self._folder(name) / "console.log"
        size = log_file.stat().st_size if log_file.is_file() else 0
        previous, self._samples[name] = self._samples.get(name), (time.monotonic(), cpu, ports, net)
        written, self._console[name] = size - self._console.get(name, size), size
        cpu_percent = net_rate = None
        if previous:
            seconds = max(time.monotonic() - previous[0], 0.001)
            cpu_percent = (cpu - previous[1]) / 1e9 / seconds * 100
            if any(ports) and ports == previous[2]:
                net_rate = (net - previous[3]) / seconds
            self._load[name] = {
                "cpu_percent": round(cpu_percent, 2),
                "net_bytes_per_second": None if net_rate is None else int(net_rate),
            }
        if ssh:
            return "ssh"
        if self._inflight[name]:
            return "exec"
        if not previous:
            return None
        used = ""
        if cpu_percent >= self.config.idle_cpu_percent:
            used = "cpu"
        elif net_rate is not None and net_rate >= parse_bytes(self.config.idle_net_rate):
            used = "net"
        elif written >= 1024:
            used = "console"
        self._busy[name] = self._busy.get(name, 0) + 1 if used else 0
        return used if self._busy[name] >= self.config.idle_busy_samples else ""

    async def sweep(self) -> None:
        """One round of the idle clean-up over all VMs."""
        for name, meta in (await self._all()).items():
            try:
                await self._sweep(name, meta)
            except NotFoundError:
                pass  # deleted meanwhile
            except (WorkbenchError, OSError) as exc:
                log.warning("idle clean-up of %s: %s", name, exc)

    async def _sweep(self, name: str, seen: domain.Meta) -> None:
        activity = await self._activity(name, seen, await self._state(name))
        async with self._locks[name]:
            meta = await self._meta(name)  # read again: it may have changed while we waited
            record = self.records.load(name)
            if activity or "last_activity" not in record:
                self.records.touch(name, activity or "found")
                record = self.records.load(name)
            if "last_activity" not in record:
                return  # the VM's folder is gone: nothing to judge by
            running = await self._state(name) != "shut off"
            if meta.keep:
                self._remind(name, meta, record)
                record = self.records.load(name)
            if running and activity is None:
                return  # never stop a VM before its load was measured
            await self._advance(name, meta, record, running)

    def _remind(self, name: str, meta: domain.Meta, record: dict) -> None:
        every = self.config.keep_reminder
        if not every or idle.age(record.get("reminded") or meta.created) < parse_duration(every):
            return
        body = (
            f"VM {name!r} is marked keep and is never deleted automatically. Last activity: "
            f"{record['last_activity']}. Delete it (vm_delete) if you no longer need it."
        )
        self.records.notify(meta.project, f"VM {name} is still kept", body)
        self.records.save(name, {**record, "reminded": idle.now().isoformat()})

    async def _advance(self, name: str, meta: domain.Meta, record: dict, running: bool) -> None:
        """Take the next step that is due: a notice, or the stop or delete it announced."""
        config = self.config
        if running:
            key, other = "stop_noticed", "delete_noticed"
            first, then = config.idle_notify_after, config.idle_stop_after
        else:
            key, other = "delete_noticed", "stop_noticed"
            first, then = config.idle_delete_notify_after, config.idle_delete_after
        if other in record:  # the VM was started or stopped since that notice
            self.records.withdraw(record)
            record = {k: v for k, v in record.items() if k not in (other, "pending")}
            self.records.save(name, record)
        if (not running and meta.keep) or (
            running and (until := record.get("extended_until")) and idle.age(until) < 0
        ):
            return
        if pending := record.get("pending"):
            if self.records.waiting(record):
                log.warning("notice %s for %s is not delivered; nothing further happens", pending, name)
                return
            del record["pending"]
            record[key] = idle.now().isoformat()  # delivered: the grace period starts now
            self.records.save(name, record)
        unused = idle.age(record["last_activity"])
        grace = parse_duration(then) - parse_duration(first)
        if key not in record:
            if unused >= parse_duration(first):
                self._announce(name, meta, record, key, running, unused, grace)
            return
        if idle.age(record[key]) < grace or unused < parse_duration(then):
            return
        if running:
            log.info("idle clean-up: stopping %s, idle %s", name, _span(unused))
            await self._shutdown(name, 60, force=False)
        else:
            log.info("idle clean-up: deleting %s, idle %s", name, _span(unused))
            await self._delete(name, meta)

    def _announce(self, name, meta, record, key, running, unused, grace) -> None:
        due = idle.later(idle.now().isoformat(), grace)
        if running:
            subject = f"VM {name} is idle and will be shut down"
            body = (
                f"VM {name!r} has been idle for {_span(unused)}. It will be SHUT DOWN at {due} or later; "
                f"its disk is kept and vm_start brings it back. To postpone: vm_extend(vm={name!r}, "
                f"hours=..., reason=...). Any use also resets the clock (vm_info, vm_exec, an SSH login). "
                f"keep=true does not prevent the shutdown. No longer needed: vm_delete."
            )
        else:
            subject = f"VM {name} is stopped and will be deleted"
            body = (
                f"VM {name!r} is stopped and has not been used for {_span(unused)}. It will be DELETED with "
                f"its disk and snapshots at {due} or later. To keep it: vm_set_keep(vm={name!r}, keep=true). "
                f"Any use also resets the clock (vm_info, vm_start). No longer needed: vm_delete."
            )
        sent = self.records.notify(meta.project, subject, body)
        record.update({"pending": sent} if sent else {key: idle.now().isoformat()})
        self.records.save(name, record)

    async def restore_forwards(self) -> None:
        """Listen again for the VMs that exist (after a restart of the server)."""
        if not self.config.publish_address:
            return
        for name, meta in (await self._all()).items():
            if meta.ssh_port:
                try:
                    await self.forwarder.open(meta.ssh_port, meta.ip)
                except OSError as exc:
                    log.warning("cannot forward port %s for %s: %s", meta.ssh_port, name, exc)

    async def version(self) -> dict:
        return {"libvirt": (await self.virsh("version")).strip(), "uri": self.config.uri}
