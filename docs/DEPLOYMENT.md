# Deployment notes

Run the server as a dedicated unprivileged user on the libvirt host, using `qemu:///session`, so that it cannot
touch system VMs. The step-by-step commands (user, guest network, firewall, bridge access, service) are in the
[installation guide](INSTALL-FOR-AI.md); they work for humans too.

- Keep `KillMode=process` in the service unit, or restarting the server can end the running VMs.
- VMs are not started again after a host reboot; `vm_start` starts them.
- **Without `auth_token`, anyone who reaches the port can create VMs and run commands in them.**

## Agents on another machine
Set `host` to one private address, for example `192.0.2.10`, and `publish_address` to the same address so that
SSH to the guests is forwarded. Limit both ports with a firewall. Clients use `http://192.0.2.10:9310/mcp`.
The `Host` header must name `localhost`, `host` or `publish_address`, or be listed in `allowed_hosts`.

## Check
Call `version`. The live test creates a VM, exercises it and deletes it:
```sh
LWM_TEST_URL=http://192.0.2.10:9310/mcp LWM_TEST_BLOCKED="<bridge-address>:9310 <lan-host>:22" \
  uv run pytest tests/integration -v
```
