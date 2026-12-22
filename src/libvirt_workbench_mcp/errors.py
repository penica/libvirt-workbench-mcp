"""Errors that are reported to the MCP client."""


class WorkbenchError(Exception):
    """Base error."""


class PolicyError(WorkbenchError):
    """The request is not allowed by the configured policy."""


class CommandError(WorkbenchError):
    """virsh, qemu-img or ssh failed."""


class ConflictError(PolicyError):
    """The VM is in the wrong state for this, or the name is taken."""


class NotFoundError(CommandError):
    """No such VM or snapshot."""
