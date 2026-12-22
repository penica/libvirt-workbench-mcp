# Configuration

A TOML file (`--config` or `LWM_CONFIG`) and `LWM_<KEY>` environment variables; the environment wins.
`--transport`, `--host` and `--port` win over both. Unknown keys are an error.
See [config.example.toml](../config.example.toml).

| Key | Default | Meaning |
|---|---|---|
| `transport` | `stdio` | `stdio` or `http` (Streamable HTTP) |
| `host`, `port`, `path` | `127.0.0.1`, `9310`, `/mcp` | HTTP listener |
| `auth_token` | empty | bearer token; empty means no authentication |
| `allowed_hosts`, `allowed_origins` | localhost, `host`, `publish_address`; none | accepted headers |
| `api_enabled`, `api_token` | `false`, empty | [portal API](PORTAL-INTERFACE.md) under `/api/v1` and its token |
| `uri` | `qemu:///session` | libvirt connection |
| `virt_type` | `kvm` | `qemu` runs without KVM (very slow) |
| `storage_dir` | `~/.local/share/libvirt-workbench-mcp` | base images, VM disks, keys |
| `images` | Ubuntu 24.04, 26.04 | table of name = image URL; `SHA256SUMS` must be next to the image |
| `default_image` | `ubuntu-26.04` | used when none is named |
| `bridge`, `subnet` | `virbr0`, `192.168.122.0/24` | guest network |
| `gateway`, `dns` | first address; the gateway | given to guests |
| `address_start`, `address_end` | `200`, `250` | host numbers for static guest addresses |
| `publish_address` | empty | forward SSH to guests from this address; empty: no forwarding |
| `forward_port_start`, `forward_port_end` | `22200`, `22299` | ports for that |
| `project_roots` | none | if set, a project must be a folder under one of them |
| `share_roots`, `share_subdir` | none, `vm-share` | `<root>/<project>/<subdir>` for file copies |
| `default_cpus`, `max_cpus` | `2`, `4` | vCPUs per VM |
| `default_memory`, `max_memory` | `2g`, `8g` | memory per VM |
| `default_disk`, `max_disk` | `15g`, `60g` | virtual disk per VM (4g or more) |
| `max_vms` | `10` | VMs in total |
| `max_total_memory` | `16g` | memory of running VMs |
| `max_total_disk` | `100g` | provisioned disks, snapshots and base images |
| `max_snapshots` | `5` | per VM |
| `max_output` | `200k` | output of `vm_exec` and the console log |
| `boot_timeout` | `10m` | wait for SSH and cloud-init |
| `cleanup_max_age`, `cleanup_interval` | empty, `1h` | delete VMs created longer ago; `keep` VMs stay |
