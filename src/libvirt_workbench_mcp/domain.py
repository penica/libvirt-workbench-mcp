"""Domain XML. The server's metadata in it is the only record of a VM."""

from __future__ import annotations

import dataclasses
import xml.etree.ElementTree as ET

NAMESPACE = "urn:libvirt-workbench-mcp:1"
KEY = "lwm"
ET.register_namespace(KEY, NAMESPACE)


@dataclasses.dataclass
class Meta:
    project: str
    image: str
    cpus: int
    memory: int  # bytes
    disk: int  # bytes
    mac: str
    ip: str
    ssh_port: int  # 0: not forwarded
    user: str
    root_login: bool
    keep: bool
    created: str  # RFC 3339


def meta_element(meta: Meta, tag: str = f"{{{NAMESPACE}}}vm") -> ET.Element:
    element = ET.Element(tag)
    for field in dataclasses.fields(Meta):
        value = getattr(meta, field.name)
        element.set(field.name, str(int(value)) if isinstance(value, bool) else str(value))
    return element


def meta_xml(meta: Meta) -> str:
    """For 'virsh metadata --set', which adds the namespace itself and refuses one in the element."""
    return ET.tostring(meta_element(meta, "vm"), encoding="unicode")


def parse_meta(xml: str) -> Meta | None:
    """The server's metadata, or None for a domain it did not create."""
    element = ET.fromstring(xml).find(f"metadata/{{{NAMESPACE}}}vm")
    if element is None:
        return None
    values = {}
    for field in dataclasses.fields(Meta):
        raw = element.get(field.name, "")
        kind = str(field.type)
        values[field.name] = raw == "1" if kind == "bool" else int(raw) if kind == "int" else raw
    return Meta(**values)


def _add(parent: ET.Element, tag: str, text: str | None = None, **attributes) -> ET.Element:
    element = ET.SubElement(parent, tag, {k: str(v) for k, v in attributes.items()})
    element.text = text
    return element


def domain_xml(
    name: str, meta: Meta, *, virt_type: str, bridge: str, disk: str, seed: str, console: str
) -> str:
    root = ET.Element("domain", type=virt_type)
    _add(root, "name", name)
    _add(root, "metadata").append(meta_element(meta))
    _add(root, "memory", str(meta.memory // 1024), unit="KiB")
    _add(root, "vcpu", str(meta.cpus))
    system = _add(root, "os")
    _add(system, "type", "hvm", arch="x86_64", machine="q35")
    _add(system, "boot", dev="hd")
    features = _add(root, "features")
    _add(features, "acpi")
    _add(features, "apic")
    if virt_type == "kvm":
        _add(root, "cpu", mode="host-passthrough")
    _add(root, "on_reboot", "restart")
    devices = _add(root, "devices")
    for path, kind, target, bus, device in (
        (disk, "qcow2", "vda", "virtio", "disk"),
        (seed, "raw", "sda", "sata", "cdrom"),
    ):
        element = _add(devices, "disk", type="file", device=device)
        _add(element, "driver", name="qemu", type=kind)
        _add(element, "source", file=path)
        _add(element, "target", dev=target, bus=bus)
        if device == "cdrom":
            _add(element, "readonly")
    interface = _add(devices, "interface", type="bridge")
    _add(interface, "source", bridge=bridge)
    _add(interface, "mac", address=meta.mac)
    _add(interface, "model", type="virtio")
    serial = _add(devices, "serial", type="file")
    _add(serial, "source", path=console, append="on")
    _add(devices, "console", type="file").append(ET.Element("source", path=console, append="on"))
    _add(_add(devices, "rng", model="virtio"), "backend", "/dev/urandom", model="random")
    return ET.tostring(root, encoding="unicode")
