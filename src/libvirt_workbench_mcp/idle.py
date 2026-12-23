"""Idle clean-up: what was last used, notices, and the state kept for each VM.

A VM's record is <its folder>/activity.json. Notices are JSON files in notify_dir; whatever delivers them
removes the file, and until then the next step (stop, delete) waits.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import secrets
from pathlib import Path

from .config import Config, parse_duration

log = logging.getLogger("libvirt_workbench_mcp")


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0)


def age(stamp: str) -> float:
    return (now() - datetime.datetime.fromisoformat(stamp)).total_seconds()


def later(stamp: str, seconds: float) -> str:
    return (datetime.datetime.fromisoformat(stamp) + datetime.timedelta(seconds=seconds)).isoformat()


class Records:
    def __init__(self, config: Config):
        self.config = config

    def _path(self, name: str) -> Path:
        return Path(self.config.storage_dir) / "vms" / name / "activity.json"

    def load(self, name: str) -> dict:
        """The record; empty if there is none (a VM from an older version) or it is unreadable."""
        try:
            return json.loads(self._path(name).read_text())
        except (OSError, ValueError):
            return {}

    def save(self, name: str, record: dict) -> None:
        path = self._path(name)
        if path.parent.is_dir():
            partial = path.with_suffix(".part")
            partial.write_text(json.dumps(record))
            os.replace(partial, path)

    def touch(self, name: str, action: str) -> None:
        """The VM was used: the clock starts again and pending steps are cancelled."""
        record = self.load(name)
        self.withdraw(record)
        kept = {key: record[key] for key in ("reminded", "extended_until", "extend_reason") if key in record}
        self.save(name, {**kept, "last_activity": now().isoformat(), "last_action": action})

    # --- notices ---

    def notify(self, project: str, subject: str, body: str) -> str:
        """Write a notice; returns its file name ("" without notify_dir). Raises OSError."""
        log.info("notice for %s: %s", project, subject)
        if not self.config.notify_dir:
            return ""
        folder = Path(self.config.notify_dir)
        name = f"{now():%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}.json"
        partial = folder / f".{name}"
        notice = {"project": project, "subject": subject, "body": body, "source": "libvirt-workbench-mcp"}
        partial.write_text(json.dumps(notice))
        partial.chmod(0o640)
        os.replace(partial, folder / name)
        return name

    def waiting(self, record: dict) -> bool:
        """Whether the record's last notice has not been picked up yet."""
        name = record.get("pending")
        return bool(name) and (Path(self.config.notify_dir) / name).exists()

    def withdraw(self, record: dict) -> None:
        if record.get("pending") and self.config.notify_dir:
            (Path(self.config.notify_dir) / record["pending"]).unlink(missing_ok=True)

    def status(self, record: dict, *, running: bool, keep: bool) -> dict:
        """What vm_list and vm_info show: last use, extension and the earliest times of the next step."""
        config = self.config
        last = record.get("last_activity")
        extended = record.get("extended_until")
        if extended and age(extended) >= 0:
            extended = None
        stop_at = delete_at = None
        if config.idle_cleanup and last:
            if running:
                notify, stop = map(parse_duration, (config.idle_notify_after, config.idle_stop_after))
                noticed = record.get("stop_noticed")
                stop_at = later(noticed, stop - notify) if noticed else later(last, stop)
                if extended:
                    stop_at = max(stop_at, extended, key=datetime.datetime.fromisoformat)
            elif not keep:
                notify, delete = map(
                    parse_duration, (config.idle_delete_notify_after, config.idle_delete_after)
                )
                noticed = record.get("delete_noticed")
                delete_at = later(noticed, delete - notify) if noticed else later(last, delete)
        return {
            "last_activity": last,
            "last_action": record.get("last_action"),
            "idle_seconds": int(age(last)) if last else None,
            "extended_until": extended,
            "extend_reason": record.get("extend_reason") if extended else None,
            "stop_at": stop_at,
            "delete_at": delete_at,
        }
