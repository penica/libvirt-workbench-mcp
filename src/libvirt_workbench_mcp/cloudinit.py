"""The NoCloud seed image. cloud-init reads YAML, and JSON is YAML."""

from __future__ import annotations

import io
import json

import pycdlib


def user_data(
    *,
    hostname: str,
    user: str,
    user_keys: list[str],
    root_keys: list[str],
    packages: list[str],
    host_key: str,
    host_key_public: str,
) -> str:
    users: list = [
        {
            "name": user,
            "shell": "/bin/bash",
            "sudo": "ALL=(ALL) NOPASSWD:ALL",
            "lock_passwd": True,
            "ssh_authorized_keys": user_keys,
        }
    ]
    if root_keys:
        users.append({"name": "root", "ssh_authorized_keys": root_keys})
    data = {
        "hostname": hostname,
        "users": users,
        "disable_root": not root_keys,
        "ssh_pwauth": False,
        "ssh_deletekeys": True,
        "ssh_keys": {"ed25519_private": host_key, "ed25519_public": host_key_public},
    }
    if packages:
        data.update(package_update=True, packages=packages)
    return "#cloud-config\n" + json.dumps(data, indent=1) + "\n"


def network_config(*, mac: str, address: str, gateway: str, dns: list[str]) -> str:
    return json.dumps(
        {
            "version": 2,
            "ethernets": {
                "lan": {
                    "match": {"macaddress": mac},
                    "addresses": [address],
                    "routes": [{"to": "default", "via": gateway}],
                    "nameservers": {"addresses": dns},
                }
            },
        }
    )


def write_seed(path: str, files: dict[str, str]) -> None:
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=4, joliet=3, rock_ridge="1.09", vol_ident="cidata")
    for number, (name, content) in enumerate(files.items()):
        data = content.encode()
        iso.add_fp(io.BytesIO(data), len(data), f"/FILE{number}.;1", rr_name=name, joliet_path=f"/{name}")
    iso.write(path)
    iso.close()
