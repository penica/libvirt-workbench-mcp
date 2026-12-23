"""TCP forwarding from the publish address to a guest's SSH port."""

from __future__ import annotations

import asyncio
from contextlib import suppress


async def _pipe(reader, writer) -> None:
    with suppress(ConnectionError, OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    writer.close()


class Forwarder:
    def __init__(self, address: str):
        self.address = address
        self._servers: dict[int, asyncio.Server] = {}
        self._writers: dict[int, set] = {}
        self._seen: set[int] = set()  # ports connected to since used() was last asked

    def used(self, port: int) -> bool:
        """Whether a connection is open, or was since the last call."""
        seen = port in self._seen or bool(self._writers.get(port))
        self._seen.discard(port)
        return seen

    async def open(self, port: int, host: str, target_port: int = 22) -> None:
        """Listen on port; raises OSError if it is taken."""
        if port in self._servers:
            return
        writers = self._writers.setdefault(port, set())

        async def connect(reader, writer):
            try:
                async with asyncio.timeout(10):
                    remote_reader, remote_writer = await asyncio.open_connection(host, target_port)
            except (OSError, TimeoutError):
                writer.close()
                return
            self._seen.add(port)
            writers.update((writer, remote_writer))
            try:
                await asyncio.gather(_pipe(reader, remote_writer), _pipe(remote_reader, writer))
            finally:
                writers.difference_update((writer, remote_writer))

        self._servers[port] = await asyncio.start_server(connect, self.address, port)

    async def close(self, port: int) -> None:
        if server := self._servers.pop(port, None):
            server.close()
            for writer in list(self._writers.pop(port, ())):
                writer.close()
            await server.wait_closed()

    async def close_all(self) -> None:
        for port in list(self._servers):
            await self.close(port)
