# Changelog

## 0.6.0 (2026-12-23)
- `vm_create extra_disk="4g"`: a blank second disk at `/dev/disk/by-id/virtio-lwm-extra`; included in
  snapshots, blank again after `vm_reset`. New key `max_extra_disk` (`20g`).

## 0.5.0 (2026-12-23)
- **Security (documentation):** the installation guide's firewall did not block traffic between two test VMs.
  If you installed from it, repeat step 4: it adds a `bridge` family table.
- `vm_create private_network=true`: an isolated network between the VMs of one project (interface `private0`).
  Needs bridges made once with `deploy/private-networks/install.sh`; new keys `private_bridges` (empty: off) and
  `private_subnet`. `vm_info` and `vm_list` show `private_network`; its traffic counts as use.

## 0.4.1 (2026-12-22)
- Fix: an idle VM counted as busy and was never shut down. CPU use is now what the virtual CPUs ran (not the
  whole QEMU process); the threshold `idle_cpu_percent` is 2. Network use is read from the VM's bridge port,
  found by MAC address (needs `bridge` from iproute2), because libvirt's figures can be another interface's.
- `vm_list` and `vm_info` show the measured `load`.

## 0.4.0 (2026-12-22)
- A running VM that is idle is announced after 1h and shut down after 2h, also with `keep`; a stopped VM
  without `keep` is announced after 2 days and deleted after 3. New keys `idle_delete_notify_after` and
  `extend_max`.
- `vm_extend` (and `POST /api/v1/vms/{id}/extend`, `.../keep`) postpones the shutdown, with a reason.
- Each VM records its last use (`last_activity`, `last_action`); lists show it with `idle_seconds`,
  `extended_until`, `stop_at` and `delete_at` (these replace 0.3.0's `cleanup`). Actions are logged.
- A running command, an SSH connection and console output count as use.

## 0.3.0 (2026-12-22)
- Idle clean-up (`idle_cleanup`, off by default): notice, then stop, then delete, counted from the last use.
  `keep` VMs are only reminded about. Notices can be written to a folder (`notify_dir`) for delivery.
- `vm_info`, `vm_list` and the portal list show `last_activity` and `cleanup`.
- `prune older_than` now means unused for that long, not created that long ago.
- **Breaking:** `cleanup_max_age` and `cleanup_interval` do nothing any more (a warning is logged).
- **Breaking:** the default network is now `virbr-lwm`, `192.168.150.0/24`, addresses `.10`-`.99`; the old
  default collided with the DHCP range of libvirt's `default` network. Set `bridge` and `subnet` to keep it.

## 0.2.1 (2026-12-22)
- Documentation: installation guide for coding agents, security warning, client examples.

## 0.2.0 (2026-12-22)
- Portal API under `/api/v1` (off by default).
- Waiting for a guest no longer blocks other calls for that VM.

## 0.1.0 (2026-12-22)
- First version: VM lifecycle, cloud-init, snapshots and reset, commands and file copy in the guest,
  SSH forwarding, verified base image download, limits and clean-up; stdio and Streamable HTTP.
