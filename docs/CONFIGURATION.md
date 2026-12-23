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
| `bridge`, `subnet` | `virbr-lwm`, `192.168.150.0/24` | guest network |
| `gateway`, `dns` | first address; the gateway | given to guests |
| `address_start`, `address_end` | `10`, `99` | host numbers for static guest addresses |
| `publish_address` | empty | forward SSH to guests from this address; empty: no forwarding |
| `forward_port_start`, `forward_port_end` | `22200`, `22299` | ports for that |
| `private_bridges` | none | bridges for [private networks](#private-networks), one per project at a time; empty: the option is refused |
| `private_subnet` | `10.231.0.0/24` | addresses on them (every network uses the same, they are separate) |
| `project_roots` | none | if set, a project must be a folder under one of them |
| `share_roots`, `share_subdir` | none, `vm-share` | `<root>/<project>/<subdir>` for file copies |
| `default_cpus`, `max_cpus` | `2`, `4` | vCPUs per VM |
| `default_memory`, `max_memory` | `2g`, `8g` | memory per VM |
| `default_disk`, `max_disk` | `15g`, `60g` | virtual disk per VM (4g or more) |
| `max_extra_disk` | `20g` | largest blank second disk (`extra_disk`, 64m or more) |
| `max_vms` | `10` | VMs in total |
| `max_total_memory` | `16g` | memory of running VMs |
| `max_total_disk` | `100g` | provisioned disks, snapshots and base images |
| `max_snapshots` | `5` | per VM |
| `max_output` | `200k` | output of `vm_exec` and the console log |
| `boot_timeout` | `10m` | wait for SSH and cloud-init |
| `idle_cleanup` | `false` | shut down idle VMs and later delete them, see below |
| `idle_notify_after`, `idle_stop_after` | `1h`, `2h` | running VM: notice, then shutdown |
| `idle_delete_notify_after`, `idle_delete_after` | `2d`, `3d` | stopped VM: notice, then deletion |
| `extend_max` | `24h` | longest postponement per `vm_extend` call |
| `keep_reminder` | `30d` | notice about each `keep` VM; empty: none |
| `notify_dir` | empty | existing folder for notices as JSON files; empty: log only |
| `idle_check_interval` | `5m` | how often VMs are sampled |
| `idle_cpu_percent`, `idle_net_rate` | `2`, `2k` | busy at this CPU use (what the vCPUs ran, in percent of one CPU) or network bytes per second, averaged over the interval |
| `idle_busy_samples` | `1` | busy samples in a row that count as use |

## Extra disk

`vm_create` with `extra_disk="4g"` adds a second, blank and unformatted virtio disk, for tests that need a
block device of their own. In the guest it is `/dev/disk/by-id/virtio-lwm-extra` (usually `/dev/vdb`; use the
`by-id` path). `vm_info` and `vm_list` show it as `extra_disk`. It counts in `max_total_disk`, is part of every
snapshot and revert, is blank again after `vm_reset`, and is deleted with the VM. It cannot be added to,
resized on or removed from an existing VM.

## Private networks

`vm_create` with `private_network=true` gives the VM a second interface, `private0`, on a network shared by the
VMs of the same project that were created with it. It is off unless asked for and cannot be added to or removed
from an existing VM. `vm_info` shows the VM's address there (`private_network.address`), from `.10` up; there
is no gateway and no name service, so use the addresses. Every protocol between members works, including NFS.

Each network is one of the bridges in `private_bridges`. The server has no right to create bridges, so they are
made once on the host, with their firewall rule, by
[`deploy/private-networks/install.sh`](../deploy/private-networks/install.sh) (needs sudo):

```sh
deploy/private-networks/install.sh 4     # virbr-lwp0 .. virbr-lwp3
```

Then set `private_bridges` and restart the server. A bridge belongs to a project from its first such VM until
its last one is deleted; the number of bridges limits how many projects can have a network at a time.
Traffic on it counts as use for the idle clean-up. Do not change `private_subnet` while such a VM exists.

## Idle clean-up

All times count from the **last use** of the VM. Any of these is use; it starts the clock again and cancels
pending steps:

| Use | Shown as `last_action` |
|---|---|
| a call about this VM, by MCP tool or portal (create, info, start, stop, reboot, reset, console log, snapshot create, revert, delete, `vm_set_keep`, `vm_extend`) | the tool's name |
| a command or file copy, for as long as it runs | `vm_exec`, `vm_copy_in`, `vm_copy_out`, `exec` |
| an SSH connection through the forwarded port, for as long as it is open | `ssh` |
| the virtual CPUs ran `idle_cpu_percent` or more, averaged over one check interval | `cpu` |
| network traffic of `idle_net_rate` or more, averaged | `net` |
| 1 KiB or more of new console output in one interval | `console` |

`vm_list` and `vm_info` show the last measurement as `load` (`cpu_percent`, `net_bytes_per_second`; null
before two samples, or where the VM's bridge port is not known). An idle Ubuntu guest measures about 0.2%
and under 100 B/s.

**Not use:** `vm_list` and the portal's list, and SSH that reaches the guest without the forwarded port
(its CPU and network still count). A test that only waits, with no open connection, no traffic and no CPU,
looks idle: give it `vm_extend`. A guest's own daily jobs can count and delay a shutdown.

**Running VM** (also with `keep`):
1. 1 hour idle: notice.
2. 2 hours idle, and at least 1 hour after the notice: shut down (powered off after 60s). The disk stays.

**Stopped VM** without `keep`:
1. 2 days idle: notice.
2. 3 days idle, and at least 1 day after the notice: deleted with disk and snapshots.

`vm_extend(vm, hours, reason)` postpones the shutdown until `hours` from now (at most `extend_max`); call it
again to renew. Other calls do not cancel it. It does not concern deletion: any call resets that clock.
`keep` prevents deletion only.

With `notify_dir`, each notice is a file `{"project", "subject", "body", "source"}`. Whatever delivers it
removes the file; **until then the next step waits**, and the grace time starts at delivery. A folder that
cannot be written blocks clean-up too. Without `notify_dir` notices only go to the server's log.

After a restart of the server a VM is not shut down before its load has been measured again. A VM from a
version without records starts with a fresh clock. The `prune` tool is separate: it deletes at once when
asked to.
