# libvirt-workbench-mcp

An MCP server that gives coding agents **disposable KVM virtual machines** through libvirt, for tests that
need a whole machine: systemd as PID 1, root, apt, reboot and a reset to a clean state. It works inside a
policy you configure: its own VMs only, base images from a fixed list, limits per VM and in total.

For testing, not for production.

> **Security warning:** by default there is no authentication. Anyone who can reach the server's port has full
> control: they can create and delete its VMs and run commands as root in them. Keep it on `127.0.0.1` unless
> a private network and a firewall protect it. See [Security model and limits](docs/SECURITY.md).

## Install with an AI agent
```text
Install libvirt-workbench-mcp on this host by following docs/INSTALL-FOR-AI.md from
https://github.com/penica/libvirt-workbench-mcp (use the latest release). Stop and ask me before any step
marked ASK HUMAN.
```

## Requirements
- Linux with KVM, libvirt (`virsh`), `qemu-img`, OpenSSH client; Python 3.11 or newer.
- A bridge for the guests, with a subnet the server assigns static addresses from.
- The server runs on the libvirt host: it reads disks and reaches the guests over that bridge.

## Install and run
```sh
uv tool install .            # or: python3 -m venv venv && venv/bin/pip install .
libvirt-workbench-mcp --config config.toml                               # stdio by default
libvirt-workbench-mcp --config config.toml --transport http --port 9310  # Streamable HTTP, path /mcp
```

## Connect a client
For a running HTTP server (replace the address if it is not on this machine).

**Claude Code**
```sh
claude mcp add --transport http --scope user libvirt-workbench http://127.0.0.1:9310/mcp
```
**Codex** (`~/.codex/config.toml`)
```toml
[mcp_servers.libvirt-workbench]
url = "http://127.0.0.1:9310/mcp"
```
**Pi**
```sh
pi mcp add libvirt-workbench --url http://127.0.0.1:9310/mcp
```
**Other clients** (generic `mcpServers` JSON; key names vary between clients)
```json
{"mcpServers": {"libvirt-workbench": {"type": "http", "url": "http://127.0.0.1:9310/mcp"}}}
```

## Tools
- VMs: `vm_create`, `vm_list`, `vm_info`, `vm_start`, `vm_stop`, `vm_reboot`, `vm_reset`, `vm_delete`,
  `vm_set_keep`, `vm_extend`, `vm_console_log`
- Snapshots: `vm_snapshot_create`, `vm_snapshot_revert`, `vm_snapshot_delete`
- In the guest: `vm_exec`, `vm_copy_in`, `vm_copy_out`
- Other: `image_list`, `image_add`, `prune`, `version`

With `idle_cleanup = true`, VMs that are not used are shut down and later deleted, after a notice;
`vm_extend` postpones the shutdown and `keep=true` prevents deletion. See [what counts as activity](docs/CONFIGURATION.md#idle-clean-up).

Typical use: `image_add` once, then `vm_create` with your SSH public key, `vm_snapshot_create`, test,
`vm_snapshot_revert`, and `vm_delete` at the end.

Tests that need a disk of their own (file systems, storage servers) add one with `extra_disk="4g"`: blank,
at `/dev/disk/by-id/virtio-lwm-extra` in the guest.

VMs of one project that need to talk to each other are created with `private_network=true`: an isolated
[private network](docs/CONFIGURATION.md#private-networks), off until its bridges are set up on the host.

## Documentation
- [Configuration](docs/CONFIGURATION.md), [sample file](config.example.toml)
- [Installation guide for agents](docs/INSTALL-FOR-AI.md), [deployment notes](docs/DEPLOYMENT.md)
- [Security model and limits](docs/SECURITY.md)
- [Portal interface](docs/PORTAL-INTERFACE.md)

## Development
```sh
uv run pytest                                               # unit tests with a fake host
LWM_TEST_URL=http://host:9310/mcp uv run pytest tests/integration   # against a deployed server
```
Version: `src/libvirt_workbench_mcp/__init__.py` (SemVer), see [CHANGELOG.md](CHANGELOG.md).

License: Apache-2.0.
