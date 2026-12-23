"""The MCP server: tool definitions and transports."""

from __future__ import annotations

import asyncio
import functools
import hmac
import logging
from contextlib import suppress

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .api import Dispatch, create_api, is_api_path
from .config import Config, parse_duration
from .errors import WorkbenchError
from .ops import Workbench

log = logging.getLogger("libvirt_workbench_mcp")


def instructions(config: Config) -> str:
    share = ", ".join(f"{root}/<project>/{config.share_subdir}" for root in config.share_roots)
    return (
        "Disposable KVM test VMs. vm_create needs 'project', your project's name. Images: "
        f"{', '.join(config.images)} (image_add downloads one once). Default {config.default_cpus} CPUs, "
        f"{config.default_memory} memory, {config.default_disk} disk; maximum {config.max_cpus} CPUs, "
        f"{config.max_memory}, {config.max_disk}. Pass your SSH public key in ssh_keys to log in yourself. "
        + (f"Files are exchanged through {share}. " if share else "")
        + (
            f"A running VM that is idle is shut down after {config.idle_stop_after} (keep=true too; "
            f"vm_extend postpones it); a stopped VM without keep=true is deleted after "
            f"{config.idle_delete_after} idle. The project lead is told first. "
            if config.idle_cleanup
            else ""
        )
        + "Delete VMs you no longer need."
    )


def create_server(config: Config, workbench: Workbench | None = None) -> MCPServer:
    wb = workbench or Workbench(config)
    server = MCPServer("libvirt-workbench-mcp", version=__version__, instructions=instructions(config))

    def tool(function):
        """Register a tool and report our own errors as tool errors."""

        @functools.wraps(function)
        async def wrapper(*args, **kwargs):
            try:
                return await function(*args, **kwargs)
            except (WorkbenchError, ValueError, TypeError, OSError) as exc:
                raise ToolError(str(exc)) from exc

        server.tool()(wrapper)
        return function

    @tool
    async def version() -> dict:
        """Version of this server and of libvirt."""
        return {"libvirt_workbench_mcp": __version__, **(await wb.version())}

    @tool
    async def image_list() -> list[dict]:
        """Base images that can be used, and whether they are downloaded."""
        return wb.images.list()

    @tool
    async def image_add(name: str, refresh: bool = False) -> dict:
        """Download a configured base image (checksum verified); refresh=true fetches the current one."""
        return await wb.add_image(name, refresh)

    @tool
    async def vm_create(
        project: str,
        name: str | None = None,
        image: str | None = None,
        cpus: int | None = None,
        memory: str | None = None,
        disk: str | None = None,
        user: str = "vm",
        ssh_keys: list[str] | None = None,
        root_login: bool = False,
        packages: list[str] | None = None,
        keep: bool = False,
        wait: bool = True,
        private_network: bool = False,
        extra_disk: str | None = None,
    ) -> dict:
        """Create and start a VM from a base image.

        ssh_keys: public keys allowed to log in as 'user' (sudo without password), and as root with
        root_login=true. packages are installed by cloud-init on first boot. wait=true returns when the VM
        is reachable and cloud-init has finished. keep=true protects it from deletion by clean-up.
        private_network=true adds a second interface, private0, on a network that only the VMs of this project
        created with it share: no route to the host, the LAN, the internet or other VMs. The result gives this
        VM's address there. It cannot be added to or removed from an existing VM.
        extra_disk (for example "4g") adds a second, blank and unformatted disk; in the guest it is
        /dev/disk/by-id/virtio-lwm-extra. It is part of snapshots, and vm_reset makes it blank again.
        The result says how to reach it over SSH.
        """
        return await wb.create(
            project,
            name=name,
            image=image,
            cpus=cpus,
            memory=memory,
            disk=disk,
            user=user,
            ssh_keys=ssh_keys,
            root_login=root_login,
            packages=packages,
            keep=keep,
            wait=wait,
            private_network=private_network,
            extra_disk=extra_disk,
        )

    @tool
    async def vm_list(project: str | None = None) -> list[dict]:
        """List VMs, optionally of one project."""
        return await wb.list_vms(project)

    @tool
    async def vm_info(vm: str) -> dict:
        """Details of a VM, including its snapshots and SSH host key."""
        return await wb.info(vm)

    @tool
    async def vm_start(vm: str, wait: bool = True) -> dict:
        """Start a stopped VM."""
        return await wb.start(vm, wait)

    @tool
    async def vm_stop(vm: str, timeout: int = 60, force: bool = False) -> dict:
        """Shut a VM down; powered off after 'timeout' seconds, or at once with force=true."""
        return await wb.stop(vm, timeout, force)

    @tool
    async def vm_reboot(vm: str, wait: bool = True) -> dict:
        """Reboot a running VM; wait=true returns when it is back."""
        return await wb.reboot(vm, wait)

    @tool
    async def vm_delete(vm: str) -> dict:
        """Delete a VM with its disk and snapshots."""
        return await wb.delete(vm)

    @tool
    async def vm_reset(vm: str, wait: bool = True) -> dict:
        """Back to a clean base image: the disk and ALL snapshots are discarded."""
        return await wb.reset(vm, wait)

    @tool
    async def vm_extend(vm: str, hours: float, reason: str) -> dict:
        """Postpone the idle shutdown of a VM until 'hours' (at most 24) from now; call again to renew."""
        return await wb.extend(vm, hours, reason)

    @tool
    async def vm_set_keep(vm: str, keep: bool) -> dict:
        """Protect a VM from deletion by clean-up, or stop protecting it. It does not prevent a shutdown."""
        return await wb.set_keep(vm, keep)

    @tool
    async def vm_console_log(vm: str, tail: int = 200) -> str:
        """Last lines of the serial console (boot messages)."""
        return await wb.console_log(vm, tail)

    @tool
    async def vm_snapshot_create(vm: str, snapshot: str) -> dict:
        """Snapshot a VM (disk, and memory if it is running)."""
        return await wb.snapshot_create(vm, snapshot)

    @tool
    async def vm_snapshot_revert(vm: str, snapshot: str) -> dict:
        """Return a VM to a snapshot."""
        return await wb.snapshot_revert(vm, snapshot)

    @tool
    async def vm_snapshot_delete(vm: str, snapshot: str) -> dict:
        """Delete a snapshot."""
        return await wb.snapshot_delete(vm, snapshot)

    @tool
    async def vm_exec(
        vm: str,
        command: list[str],
        stdin: str | None = None,
        env: dict[str, str] | None = None,
        workdir: str | None = None,
        root: bool = True,
        timeout: int = 600,
    ) -> dict:
        """Run a command in the VM (as root unless root=false); returns exit_code, stdout and stderr."""
        return await wb.exec(vm, command, stdin=stdin, env=env, workdir=workdir, root=root, timeout=timeout)

    @tool
    async def vm_copy_in(
        vm: str, target: str, source: str | None = None, content: str | None = None, mode: str = "0644"
    ) -> dict:
        """Write one file in the VM, from text ('content') or a file in the project's share folder."""
        return await wb.copy_in(vm, target, source, content, mode)

    @tool
    async def vm_copy_out(vm: str, source: str, target: str) -> dict:
        """Copy one file from the VM into the project's share folder."""
        return await wb.copy_out(vm, source, target)

    @tool
    async def prune(project: str | None = None, older_than: str = "0s", dry_run: bool = True) -> dict:
        """Delete VMs not marked keep. Only lists them unless dry_run=false. older_than: unused for at
        least this long, e.g. "12h", "7d"."""
        return await wb.prune(project, older_than, dry_run)

    return server


def security_settings(config: Config) -> TransportSecuritySettings:
    """Host header check against DNS rebinding: a web page must not be able to drive this server."""
    hosts = list(config.allowed_hosts)
    if not hosts:
        names = {"127.0.0.1", "localhost"}
        names.update(n for n in (config.publish_address, config.host) if n not in ("", "0.0.0.0", "::"))
        hosts = [f"{name}:{config.port}" for name in sorted(names)]
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=config.allowed_origins)


class BearerAuth:
    """Require a bearer token: one for /mcp, and for /api/v1 its own or else the same."""

    def __init__(self, app, token: str, api_token: str = ""):
        self.app, self.token, self.api_token = app, token, api_token or token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            api = is_api_path(scope["path"])
            token = self.api_token if api else self.token
            given = dict(scope["headers"]).get(b"authorization", b"")
            if token and not hmac.compare_digest(given, f"Bearer {token}".encode()):
                body = b'{"error": {"code": "unauthorized", "message": "bearer token required"}}'
                content_type = b"application/json" if api else b"text/plain"
                headers = [(b"www-authenticate", b"Bearer"), (b"content-type", content_type)]
                await send({"type": "http.response.start", "status": 401, "headers": headers})
                await send({"type": "http.response.body", "body": body if api else b"unauthorized"})
                return
        await self.app(scope, receive, send)


def http_app(config: Config, server: MCPServer, wb: Workbench):
    """The ASGI application of the HTTP transport."""
    security = security_settings(config)
    app = server.streamable_http_app(
        streamable_http_path=config.path, host=config.host, transport_security=security
    )
    if config.api_enabled:
        app = Dispatch(app, create_api(wb, security))
    api_token = config.api_token if config.api_enabled else ""
    if config.auth_token or api_token:
        app = BearerAuth(app, config.auth_token, api_token)
    return app


async def cleanup_loop(config: Config, wb: Workbench) -> None:
    while True:
        try:
            await wb.sweep()
        except Exception:  # keep the loop alive whatever libvirt answers
            log.exception("clean-up failed")
        await asyncio.sleep(parse_duration(config.idle_check_interval))


async def serve(config: Config) -> None:
    wb = Workbench(config)
    server = create_server(config, wb)
    if config.cleanup_max_age or config.cleanup_interval:
        log.warning("cleanup_max_age and cleanup_interval are no longer used; see idle_cleanup")
    try:
        await wb.restore_forwards()
    except WorkbenchError:
        log.exception("cannot restore SSH forwards")
    cleaner = asyncio.create_task(cleanup_loop(config, wb)) if config.idle_cleanup else None
    try:
        if config.transport == "stdio":
            await server.run_stdio_async()
        else:
            import uvicorn

            app = http_app(config, server, wb)
            await uvicorn.Server(uvicorn.Config(app, host=config.host, port=config.port)).serve()
    finally:
        if cleaner:
            cleaner.cancel()
            with suppress(asyncio.CancelledError):
                await cleaner
        await wb.forwarder.close_all()
