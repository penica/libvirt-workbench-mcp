"""The portal interface: a small JSON API under /api/v1 next to the MCP endpoint.

Same operations and policy as the MCP tools, but no call waits for a guest to boot. The shape is shared with
podman-workbench-mcp. See docs/PORTAL-INTERFACE.md.
"""

from __future__ import annotations

import json
import logging

from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .errors import CommandError, ConflictError, NotFoundError, PolicyError, WorkbenchError
from .ops import Workbench

log = logging.getLogger(__name__)
PREFIX = "/api/v1"
MAX_BODY = 4 * 1024


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _number(request: Request, name: str, default: int, low: int, high: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ValueError(f"{name} must be a number from {low} to {high}")
    return int(raw)


def _flag(request: Request, name: str) -> bool:
    raw = request.query_params.get(name, "false")
    if raw not in ("true", "false"):
        raise ValueError(f"{name} must be true or false")
    return raw == "true"


async def _body(request: Request, **types) -> list:
    """The JSON body with exactly these fields. The content type keeps other web pages from sending it."""
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise ValueError("the content type must be application/json")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            raise ValueError("request body is too large")
    body = json.loads(raw)
    # type(), not isinstance: true is not a number
    if (
        not isinstance(body, dict)
        or set(body) != set(types)
        or any(type(body[key]) not in kinds for key, kinds in types.items())
    ):
        fields = ", ".join(types)
        raise ValueError(f"the body must be a JSON object with: {fields}")
    return [body[key] for key in types]


def create_api(wb: Workbench, security: TransportSecuritySettings) -> Starlette:
    guard = TransportSecurityMiddleware(security)

    def route(path: str, method: str, handler) -> Route:
        async def endpoint(request: Request):
            # Host and Origin checks, as for /mcp (not its content type rule: most calls have no body).
            if refused := await guard.validate_request(request, is_post=False):
                return error(refused.status_code, "forbidden", bytes(refused.body).decode())
            try:
                return JSONResponse(await handler(request))
            except ConflictError as exc:
                return error(409, "conflict", str(exc))
            except PolicyError as exc:
                return error(403, "not_allowed", str(exc))
            except NotFoundError as exc:
                return error(404, "not_found", str(exc))
            except CommandError as exc:
                return error(502, "libvirt_error", str(exc))
            except ValueError as exc:
                return error(400, "bad_request", str(exc))
            except (WorkbenchError, OSError) as exc:
                return error(500, "internal", str(exc))
            except Exception:
                log.exception("portal API request failed")
                return error(500, "internal", "unexpected error, see the server log")

        return Route(PREFIX + path, endpoint, methods=[method])

    async def info(request):
        return {
            "name": "libvirt-workbench-mcp",
            "version": __version__,
            "libvirt_version": (await wb.version())["libvirt"],
        }

    async def vms(request):
        return {"vms": await wb.overview(request.query_params.get("project"))}

    async def console(request):
        tail = _number(request, "tail", 200, 1, 10000)
        return {"logs": await wb.console_log(request.path_params["ident"], tail)}

    async def answer(ident):
        return {"id": ident, "state": await wb.state(ident)}

    async def start(request):
        ident = request.path_params["ident"]
        await wb.start(ident, wait=False)
        return await answer(ident)

    async def stop(request):
        ident = request.path_params["ident"]
        await wb.stop(ident, _number(request, "timeout", 10, 0, 45), _flag(request, "force"))
        return await answer(ident)

    async def reboot(request):
        ident = request.path_params["ident"]
        await wb.reboot(ident, wait=False)
        return await answer(ident)

    async def reset(request):
        ident = request.path_params["ident"]
        await wb.reset(ident, wait=False)
        return await answer(ident)

    async def snapshot(request):
        name = (await _body(request, name=(str,)))[0]
        ident = request.path_params["ident"]
        await wb.snapshot_create(ident, name)
        return {"id": ident, "snapshot": name}

    async def revert(request):
        name = (await _body(request, name=(str,)))[0]
        ident = request.path_params["ident"]
        await wb.snapshot_revert(ident, name)
        return await answer(ident)

    async def extend(request):
        hours, reason = await _body(request, hours=(int, float), reason=(str,))
        ident = request.path_params["ident"]
        result = await wb.extend(ident, hours, reason)
        return {"id": ident, "extended_until": result["extended_until"]}

    async def keep(request):
        value = (await _body(request, keep=(bool,)))[0]
        ident = request.path_params["ident"]
        await wb.set_keep(ident, value)
        return {"id": ident, "keep": value}

    async def remove(request):
        ident = request.path_params["ident"]
        await wb.remove(ident, _flag(request, "force"))
        return {"removed": ident}

    async def http_error(request, exc: HTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "bad_request")
        return error(exc.status_code, code, exc.detail)

    actions = {
        "start": start,
        "stop": stop,
        "reboot": reboot,
        "reset": reset,
        "snapshot": snapshot,
        "revert": revert,
        "extend": extend,
        "keep": keep,
    }
    routes = [
        route("/info", "GET", info),
        route("/vms", "GET", vms),
        route("/vms/{ident}/console", "GET", console),
        *(route(f"/vms/{{ident}}/{name}", "POST", handler) for name, handler in actions.items()),
        route("/vms/{ident}", "DELETE", remove),
    ]
    return Starlette(routes=routes, exception_handlers={HTTPException: http_error})


def is_api_path(path: str) -> bool:
    return path == PREFIX or path.startswith(PREFIX + "/")


class Dispatch:
    """Requests under /api/v1 go to the portal API, everything else (and lifespan) to the MCP app."""

    def __init__(self, mcp_app, api_app):
        self.mcp_app, self.api_app = mcp_app, api_app

    async def __call__(self, scope, receive, send):
        api = scope["type"] == "http" and is_api_path(scope["path"])
        await (self.api_app if api else self.mcp_app)(scope, receive, send)
