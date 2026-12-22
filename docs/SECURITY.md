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

## Limits
- **Projects are not isolated from each other.** A caller names its project; there are no identities.
- **Network isolation is the host's job** (see [DEPLOYMENT.md](DEPLOYMENT.md)); the server sets no
  firewall rules. Forwarded SSH ports are reachable by anyone who reaches `publish_address`.
- **VMs on one bridge reach each other** unless the host drops it in the nftables `bridge` family; a rule in
  the `inet` forward hook does not see that traffic. The [installation guide](INSTALL-FOR-AI.md) has both.
- With `qemu:///session`, QEMU processes get no per-VM AppArmor profile.
- The disk limit counts provisioned sizes; it is checked before creating VMs and snapshots, not while a
  snapshotted disk keeps growing.
- Something that can write the share folder could swap a checked path for a symlink during a copy.
- A running snapshot keeps the guest's memory, including any secrets in it, on the host's disk.
- Clean-up goes by creation time, not last use.
