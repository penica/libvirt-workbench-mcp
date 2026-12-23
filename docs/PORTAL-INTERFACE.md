# Portal interface

A small JSON HTTP API under `/api/v1`, on the same port as `/mcp` (default 9310). The shape is shared
with podman-workbench-mcp. Off by default (`api_enabled = true`), HTTP transport only. Same code and policy as
the MCP tools. Errors: HTTP status and `{"error": {"code": "...", "message": "..."}}`; codes `bad_request`
(400), `unauthorized` (401), `not_allowed` (403), `forbidden` (Host or Origin), `not_found` (404),
`method_not_allowed` (405), `conflict` (409), `internal` (500), `libvirt_error` (502).

## Read
- `GET /api/v1/info`: `name`, `version`, `libvirt_version`.
- `GET /api/v1/vms[?project=<p>]`: `{"vms": [...]}`. Each entry: `id` (the name), `name`, `project`, `image`,
  `state` (`running`, `stopped`, `paused`, `stopping`, or libvirt's word), `exit_code` and `started` (always
  null), `created` (RFC 3339), `ports` (the forwarded SSH port: `host_ip`, `host_port`, `container_port` 22,
  `protocol`), `last_activity` (RFC 3339), `last_action`, `idle_seconds`, `extended_until`,
  `extend_reason`, `load` (`cpu_percent`, `net_bytes_per_second`, or null), `stop_at`, `delete_at` (earliest times; null where nothing is due), `gpu` (false), `disk_bytes` (space the disks take, snapshots included), `keep`, `cpus`,
  `memory_bytes`, `address`, `snapshots` (names).
- `GET /api/v1/vms/{id}/console?tail=200`: `{"logs": "..."}`.

## Control
- `POST /api/v1/vms/{id}/extend` with `{"hours": 4, "reason": "..."}`: postpone the idle shutdown;
  answers `{"id", "extended_until"}`.
- `POST /api/v1/vms/{id}/keep` with `{"keep": true}`: protect from deletion; answers `{"id", "keep"}`.
- `POST /api/v1/vms/{id}/start`, `.../reboot`, `.../reset`: return at once, without waiting for the guest.
  `reset` discards the disk and all snapshots.
- `POST /api/v1/vms/{id}/stop?timeout=10&force=false`: powered off after `timeout` seconds (at most 45).
- `POST /api/v1/vms/{id}/snapshot` and `.../revert`, body `{"name": "..."}` as `application/json`. Names:
  lower case letters, digits and hyphens. A snapshot of a running VM can take a while.
- `DELETE /api/v1/vms/{id}?force=false`: 409 unless the VM is stopped or `force=true`.

Actions answer `{"id", "state"}`, snapshot `{"id", "snapshot"}`, delete `{"removed": id}`. There is no
clean-up call. Confirmation is the caller's job.

## Security
Optional bearer token `api_token` (without it `auth_token` applies). Without a token, anything that reaches the
port can control the VMs, as through `/mcp`. The Host header check applies; no CORS.

Domains the server did not create are listed with `project` null, name and state only, and are read-only.
