# Changelog

## Unreleased
- **Security (documentation):** the installation guide's firewall did not block traffic between two test VMs.
  If you installed from it, repeat step 4: it adds a `bridge` family table.

## 0.2.1 (2026-12-22)
- Documentation: installation guide for coding agents, security warning, client examples.

## 0.2.0 (2026-12-22)
- Portal API under `/api/v1` (off by default).
- Waiting for a guest no longer blocks other calls for that VM.

## 0.1.0 (2026-12-22)
- First version: VM lifecycle, cloud-init, snapshots and reset, commands and file copy in the guest,
  SSH forwarding, verified base image download, limits and clean-up; stdio and Streamable HTTP.
