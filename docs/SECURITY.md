# Security model and limits

The policy keeps cooperating agents inside their limits. The boundary against a hostile guest or user is
the unprivileged account the server runs as, and the host firewall.

## Enforced
- Only domains with the server's metadata are listed or changed.
- Base images only from configured URLs, checked against `SHA256SUMS`; no backing file allowed.
- Limits for CPU, memory, disk, number of VMs and snapshots.
- File copies only inside `<share root>/<project>/vm-share`; symlinks that lead outside are refused.
- SSH to guests with a key of the server and a host key it generated (checked strictly).
- HTTP: `Host` and `Origin` checks; optional bearer token.
- A private network is a bridge with no address and no uplink, and the firewall keeps the host off it, so it
  leads nowhere. The server chooses the bridge from the VM's project; nothing a guest does moves it to another.

## Limits
- **Projects are not isolated from each other.** A caller names its project; there are no identities.
- **Network isolation is the host's job** (see [DEPLOYMENT.md](DEPLOYMENT.md)); the server sets no
  firewall rules. Forwarded SSH ports are reachable by anyone who reaches `publish_address`.
- A private network is not protected against the host: `qemu-bridge-helper` lets every local user attach to
  the bridges in `/etc/qemu/bridge.conf`, the private ones included, and root can read their traffic. Members
  of one network are not protected from each other (a root guest can spoof addresses or listen). A caller that
  names another project joins that project's network.
- **VMs on the main bridge reach each other** unless the host drops it in the nftables `bridge` family; a rule
  in the `inet` forward hook does not see that traffic. The [installation guide](INSTALL-FOR-AI.md) has both.
- With `qemu:///session`, QEMU processes get no per-VM AppArmor profile.
- The disk limit counts provisioned sizes; it is checked before creating VMs and snapshots, not while a
  snapshotted disk keeps growing.
- Something that can write the share folder could swap a checked path for a symlink during a copy.
- A running snapshot keeps the guest's memory, including any secrets in it, on the host's disk.
- Idle clean-up judges use by calls, forwarded SSH, and CPU and network load; a VM that only waits (a
  server nobody talks to) counts as idle and is shut down. Use `vm_extend` for that.
- Whoever can write `notify_dir` can have messages delivered to project leads: give only services access.
