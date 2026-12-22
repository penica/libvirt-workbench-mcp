"""Base images: downloaded only from configured sources and checked against their SHA256SUMS."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path

import httpx

from .errors import CommandError, PolicyError, WorkbenchError
from .run import check


class Images:
    def __init__(self, config, client: httpx.AsyncClient | None = None):
        self.config = config
        self.folder = Path(config.storage_dir) / "base"
        self._client = client

    def path(self, name: str) -> Path:
        if name not in self.config.images:
            raise PolicyError(f"unknown image {name!r}; configured: {', '.join(self.config.images)}")
        return self.folder / f"{name}.qcow2"

    def list(self) -> list[dict]:
        result = []
        for name, url in self.config.images.items():
            path = self.folder / f"{name}.qcow2"
            present = path.is_file()
            result.append(
                {"name": name, "url": url, "present": present, "bytes": path.stat().st_size if present else 0}
            )
        return result

    def total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.folder.glob("*") if p.is_file())

    async def add(self, name: str, refresh: bool = False, unused=contextlib.nullcontext) -> dict:
        """'unused' guards the replacement of an image that VMs may be built on."""
        path = self.path(name)
        if path.is_file() and not refresh:
            return {"name": name, "present": True, "downloaded": False}
        url = self.config.images[name]
        base, _, filename = url.rpartition("/")
        self.folder.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        client = self._client or httpx.AsyncClient(follow_redirects=True, timeout=60)
        try:
            sums = await client.get(f"{base}/SHA256SUMS")
            sums.raise_for_status()
            expected = next(
                (
                    line.split()[0]
                    for line in sums.text.splitlines()
                    if line.split()[1:] and line.split()[1].lstrip("*") == filename
                ),
                None,
            )
            if not expected:
                raise WorkbenchError(f"{filename} is not listed in {base}/SHA256SUMS")
            digest = hashlib.sha256()
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                with open(partial, "wb") as target:
                    async for chunk in response.aiter_bytes(1024 * 1024):
                        digest.update(chunk)
                        target.write(chunk)
            if digest.hexdigest() != expected:
                raise WorkbenchError(f"checksum of {filename} does not match SHA256SUMS")
            info = json.loads(await check(["qemu-img", "info", "--output=json", str(partial)]))
            if info.get("format") != "qcow2" or info.get("backing-filename"):
                raise CommandError("the image must be qcow2 without a backing file")
            if path.is_file():
                async with unused():
                    os.replace(partial, path)
            else:
                os.replace(partial, path)
        except httpx.HTTPError as exc:
            raise WorkbenchError(f"download failed: {exc}") from exc
        finally:
            partial.unlink(missing_ok=True)
            if not self._client:
                await client.aclose()
        return {"name": name, "present": True, "downloaded": True, "bytes": path.stat().st_size}
