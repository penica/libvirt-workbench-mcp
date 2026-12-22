"""Running host commands (virsh, qemu-img, ssh), with bounded output."""

from __future__ import annotations

import asyncio
import dataclasses
from contextlib import suppress

from .errors import CommandError


@dataclasses.dataclass
class Result:
    code: int
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False


async def _tail(stream, limit: int) -> tuple[bytes, bool]:
    data, cut = bytearray(), False
    while chunk := await stream.read(65536):
        data += chunk
        if len(data) > limit:
            del data[:-limit]
            cut = True
    return bytes(data), cut


async def run(
    argv: list[str],
    *,
    stdin: bytes | None = None,
    stdin_file=None,
    stdout_file=None,
    timeout: float = 60,
    limit: int = 4 * 1024**2,
) -> Result:
    """Run argv; keeps the last 'limit' bytes of each stream. A non-zero exit is not an error here."""
    source = stdin_file or (asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdin=source, stdout=stdout_file or asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        raise CommandError(f"command not found: {argv[0]}") from exc

    async def feed():
        if stdin is None:
            return
        with suppress(BrokenPipeError, ConnectionResetError):
            process.stdin.write(stdin)
            await process.stdin.drain()
        process.stdin.close()

    async def out():
        return (b"", False) if stdout_file else await _tail(process.stdout, limit)

    try:
        async with asyncio.timeout(timeout):
            _, (stdout, cut_out), (stderr, cut_err) = await asyncio.gather(
                feed(), out(), _tail(process.stderr, limit)
            )
            await process.wait()
    except TimeoutError as exc:
        raise CommandError(f"{argv[0]} timed out after {timeout:.0f} s") from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return Result(
        process.returncode,
        stdout.decode(errors="replace"),
        stderr.decode(errors="replace"),
        cut_out or cut_err,
    )


async def check(argv: list[str], **kwargs) -> str:
    """Run argv and return stdout; a non-zero exit is an error."""
    result = await run(argv, **kwargs)
    if result.code:
        raise CommandError((result.stderr or result.stdout).strip() or f"{argv[0]} exited {result.code}")
    return result.stdout
