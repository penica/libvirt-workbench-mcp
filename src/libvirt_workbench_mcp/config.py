"""Configuration from a TOML file and LWM_* environment variables (environment wins)."""

from __future__ import annotations

import dataclasses
import ipaddress
import os
import re
import tomllib
from pathlib import Path

_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
_DURATIONS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_UBUNTU = "https://cloud-images.ubuntu.com/releases/{0}/release/ubuntu-{0}-server-cloudimg-amd64.img"


def parse_bytes(value: str | int) -> int:
    """'512m', '2g', '2GB' or a number of bytes."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([bkmgt]?)(?:i?b)?\s*", str(value), re.IGNORECASE)
    if not match:
        raise ValueError(f"invalid size: {value!r}")
    return int(float(match[1]) * _UNITS[match[2].lower()])


def parse_duration(value: str | int) -> int:
    """'90s', '12h', '7d' or a number of seconds."""
    match = re.fullmatch(r"\s*(\d+)\s*([smhdw]?)\s*", str(value))
    if not match:
        raise ValueError(f"invalid duration: {value!r}")
    return int(match[1]) * _DURATIONS[match[2] or "s"]


def default_storage() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return f"{base}/libvirt-workbench-mcp"


@dataclasses.dataclass
class Config:
    # libvirt
    uri: str = "qemu:///session"
    virt_type: str = "kvm"  # "qemu" runs without KVM (slow, for testing)
    storage_dir: str = dataclasses.field(default_factory=default_storage)
    images: dict[str, str] = dataclasses.field(
        default_factory=lambda: {f"ubuntu-{v}": _UBUNTU.format(v) for v in ("24.04", "26.04")}
    )
    default_image: str = "ubuntu-26.04"
    # Guest network: an existing bridge; the server assigns static addresses from the subnet
    bridge: str = "virbr0"
    subnet: str = "192.168.122.0/24"
    gateway: str = ""  # default: first address of the subnet
    dns: list[str] = dataclasses.field(default_factory=list)  # default: the gateway
    address_start: int = 200
    address_end: int = 250
    # SSH access from outside the guest network ("" = no forwarding)
    publish_address: str = ""
    forward_port_start: int = 22200
    forward_port_end: int = 22299
    # Projects and file exchange
    project_roots: list[str] = dataclasses.field(default_factory=list)  # empty: any project name
    share_roots: list[str] = dataclasses.field(default_factory=list)  # <root>/<project>/<share_subdir>
    share_subdir: str = "vm-share"
    # Limits
    default_cpus: int = 2
    max_cpus: int = 4
    default_memory: str = "2g"
    max_memory: str = "8g"
    default_disk: str = "15g"
    max_disk: str = "60g"
    max_vms: int = 10
    max_total_memory: str = "16g"  # of running VMs
    max_total_disk: str = "100g"  # provisioned disks, snapshots and base images
    max_snapshots: int = 5
    max_output: str = "200k"
    boot_timeout: str = "10m"
    # Server
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 9310
    path: str = "/mcp"
    auth_token: str = ""
    allowed_hosts: list[str] = dataclasses.field(default_factory=list)
    allowed_origins: list[str] = dataclasses.field(default_factory=list)
    # Portal interface under /api/v1 (HTTP transport only); without api_token, auth_token applies to it
    api_enabled: bool = False
    api_token: str = ""
    # Clean-up ("" = no automatic clean-up)
    cleanup_max_age: str = ""
    cleanup_interval: str = "1h"

    def __post_init__(self) -> None:
        if self.virt_type not in ("kvm", "qemu"):
            raise ValueError("virt_type must be 'kvm' or 'qemu'")
        if self.transport not in ("stdio", "http"):
            raise ValueError("transport must be 'stdio' or 'http'")
        if not os.path.isabs(self.storage_dir):
            raise ValueError("storage_dir must be an absolute path")
        for root in [*self.project_roots, *self.share_roots]:
            if not os.path.isabs(root) or os.path.realpath(root) == "/":
                raise ValueError(f"root must be an absolute path other than /: {root!r}")
        if self.api_enabled and (self.path.rstrip("/") + "/").startswith("/api/"):
            raise ValueError("path must not be under /api/ when the API is enabled")
        network = ipaddress.IPv4Network(self.subnet)
        self.gateway = self.gateway or str(network.network_address + 1)
        self.dns = self.dns or [self.gateway]
        if not 1 < self.address_start <= self.address_end < network.num_addresses - 1:
            raise ValueError("address_start and address_end must be host numbers inside the subnet")
        if not 0 < self.forward_port_start <= self.forward_port_end < 65536:
            raise ValueError("invalid forward port range")
        if not 0 < self.default_cpus <= self.max_cpus:
            raise ValueError("need 0 < default_cpus <= max_cpus")
        for low, high in (("default_memory", "max_memory"), ("default_disk", "max_disk")):
            if not 0 < parse_bytes(getattr(self, low)) <= parse_bytes(getattr(self, high)):
                raise ValueError(f"need 0 < {low} <= {high}")
        for size in (self.max_total_memory, self.max_total_disk, self.max_output):
            parse_bytes(size)
        for duration in (self.boot_timeout, self.cleanup_max_age, self.cleanup_interval):
            if duration:
                parse_duration(duration)


def _convert(field: dataclasses.Field, value: str):
    kind = str(field.type)
    if kind.startswith("list"):
        return [item.strip() for item in value.split(",") if item.strip()]
    if kind.startswith("dict"):
        return dict(item.strip().split("=", 1) for item in value.split(",") if item.strip())
    if kind == "bool":
        if value.lower() in ("1", "true", "yes", "on"):
            return True
        if value.lower() in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"invalid boolean for {field.name}: {value!r}")
    return int(value) if kind == "int" else value


def load_config(path: str | None = None, env: dict[str, str] | None = None, **overrides) -> Config:
    env = dict(os.environ) if env is None else env
    fields = {f.name: f for f in dataclasses.fields(Config)}
    values: dict = {}
    path = path or env.get("LWM_CONFIG")
    if path:
        values = tomllib.loads(Path(path).read_text())
        unknown = set(values) - set(fields)
        if unknown:
            raise ValueError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    for name, field in fields.items():
        if (raw := env.get(f"LWM_{name.upper()}")) is not None:
            values[name] = _convert(field, raw)
    values.update({k: v for k, v in overrides.items() if v is not None})
    return Config(**values)
