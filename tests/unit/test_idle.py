import asyncio
import datetime
import json

import pytest

from libvirt_workbench_mcp import idle
from libvirt_workbench_mcp.config import Config
from libvirt_workbench_mcp.errors import PolicyError

go = asyncio.run


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when a test says so."""

    class Clock:
        time = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

        def days(self, number):
            self.time += datetime.timedelta(days=number)

    clock = Clock()
    monkeypatch.setattr(idle, "now", lambda: clock.time)
    return clock


@pytest.fixture
def spool(config, tmp_path):
    folder = tmp_path / "spool"
    folder.mkdir()
    config.notify_dir = str(folder)
    config.idle_cleanup = True
    return folder


def deliver(spool):
    """What the delivery script does: take the notices away."""
    notices = []
    for path in sorted(spool.glob("*.json")):
        notices.append(json.loads(path.read_text()))
        path.unlink()
    return notices


def vm(wb, **kwargs):
    return go(wb.create("demo", name="a", **kwargs))


def sweep(wb):
    go(wb.sweep())


def state(host):
    return host.domains["a"]["state"] if "a" in host.domains else None


HOUR = 1 / 24


def measured(wb, host):
    """A VM with its first load sample taken."""
    vm(wb)
    sweep(wb)


def pass_hours(wb, clock, spool, hours):
    """Time passes; sweep, and deliver what was written and let the server see that."""
    clock.days(hours * HOUR)
    sweep(wb)
    notices = deliver(spool)
    sweep(wb)
    return notices


def test_running_notice_and_stop(wb, host, clock, spool):
    measured(wb, host)
    assert pass_hours(wb, clock, spool, 0.9) == []
    [notice] = pass_hours(wb, clock, spool, 0.2)
    assert notice["project"] == "demo" and "SHUT DOWN" in notice["body"] and "vm_extend" in notice["body"]
    pass_hours(wb, clock, spool, 0.9)
    assert state(host) == "running"
    pass_hours(wb, clock, spool, 0.2)
    assert state(host) == "shut off"


def test_stopped_notice_and_delete(wb, host, clock, spool):
    measured(wb, host)
    pass_hours(wb, clock, spool, 1.1)
    pass_hours(wb, clock, spool, 1.1)
    assert pass_hours(wb, clock, spool, 40) == []  # not two days since the last use yet
    [notice] = pass_hours(wb, clock, spool, 7)
    assert "DELETED" in notice["body"] and "keep=true" in notice["body"]
    pass_hours(wb, clock, spool, 23)
    assert state(host) == "shut off"
    pass_hours(wb, clock, spool, 2)
    assert state(host) is None


def test_keep_is_stopped_but_never_deleted(wb, host, clock, spool):
    vm(wb, keep=True)
    sweep(wb)
    pass_hours(wb, clock, spool, 1.1)
    pass_hours(wb, clock, spool, 1.1)
    assert state(host) == "shut off"
    assert go(wb.list_vms())[0]["delete_at"] is None
    for _ in range(3):
        for notice in pass_hours(wb, clock, spool, 24 * 31):
            assert "kept" in notice["subject"]
    assert state(host) == "shut off"


def test_nothing_happens_until_the_notice_is_delivered(wb, host, clock, spool):
    measured(wb, host)
    clock.days(2 * HOUR)
    sweep(wb)
    clock.days(100)
    sweep(wb)
    assert state(host) == "running" and len(list(spool.iterdir())) == 1
    deliver(spool)
    sweep(wb)
    assert state(host) == "running"  # the grace period starts at delivery


def test_unwritable_spool_blocks(wb, host, clock, spool, config):
    measured(wb, host)
    config.notify_dir = str(spool / "missing")
    clock.days(20)
    sweep(wb)
    sweep(wb)
    assert state(host) == "running"
    assert wb.records.load("a").get("stop_noticed") is None


def test_not_stopped_before_the_load_was_measured(wb, host, clock, spool):
    measured(wb, host)
    pass_hours(wb, clock, spool, 1.1)
    wb._samples.clear()  # as after a restart of the server
    clock.days(5 * HOUR)
    sweep(wb)
    assert state(host) == "running"
    sweep(wb)
    assert state(host) == "shut off"


def test_use_resets_the_clock_and_cancels(wb, host, clock, spool):
    measured(wb, host)
    clock.days(1.5 * HOUR)
    sweep(wb)
    assert list(spool.iterdir())
    info = go(wb.info("a"))
    assert list(spool.iterdir()) == []  # the undelivered notice is withdrawn
    assert info["last_action"] == "vm_info" and info["idle_seconds"] == 0
    assert info["stop_at"] == (clock.time + datetime.timedelta(hours=2)).isoformat()


@pytest.mark.parametrize(
    ("action", "call"),
    [
        ("vm_exec", lambda wb: wb.exec("a", ["true"])),
        ("vm_console_log", lambda wb: wb.console_log("a")),
        ("vm_snapshot_create", lambda wb: wb.snapshot_create("a", "s")),
        ("vm_stop", lambda wb: wb.stop("a")),
        ("vm_set_keep", lambda wb: wb.set_keep("a", False)),
    ],
)
def test_calls_count(wb, clock, spool, action, call):
    vm(wb)
    clock.days(3)
    go(call(wb))
    record = wb.records.load("a")
    assert (record["last_activity"], record["last_action"]) == (clock.time.isoformat(), action)


def test_a_call_on_an_unknown_vm_records_nothing(wb, clock, spool):
    with pytest.raises(Exception, match="invalid VM name"):
        go(wb.exec("../a", ["true"]))


def test_listing_does_not_count(wb, clock, spool):
    vm(wb)
    created = clock.time.isoformat()
    clock.days(3)
    go(wb.list_vms())
    go(wb.overview())
    assert wb.records.load("a")["last_activity"] == created


def test_a_running_command_counts(wb, host, clock, spool, monkeypatch):
    measured(wb, host)
    pass_hours(wb, clock, spool, 1.1)
    ssh = wb._ssh

    async def long_command(*args, **kwargs):
        clock.days(5 * HOUR)  # quiet for hours: no CPU, no network
        await wb.sweep()
        assert state(host) == "running" and wb.records.load("a")["last_action"] == "exec"
        return await ssh(*args, **kwargs)

    monkeypatch.setattr(wb, "_ssh", long_command)
    go(wb.exec("a", ["sleep", "18000"]))
    sweep(wb)
    assert state(host) == "running" and deliver(spool) == []


def test_ssh_counts(wb, host, clock, spool):
    measured(wb, host)
    wb.forwarder.connected.add(22200)
    clock.days(30)
    sweep(wb)
    assert wb.records.load("a")["last_action"] == "ssh" and not list(spool.iterdir())


@pytest.mark.parametrize(
    ("what", "amount"),
    [("cpu", 9 * 10**9), ("net", 1_000_000), ("console", 2000)],  # 3% of a CPU, 3 kB/s, 2 kB
)
def test_load_counts(wb, host, clock, spool, monkeypatch, what, amount):
    seconds = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: seconds[0])
    measured(wb, host)
    clock.days(HOUR)
    seconds[0] += 300
    if what == "console":
        (wb._folder("a") / "console.log").write_text("x" * amount)
    else:
        if what == "cpu":
            host.cpu_ns += amount
        else:
            host.set_net(amount)
    sweep(wb)
    record = wb.records.load("a")
    assert (record["last_activity"], record["last_action"]) == (clock.time.isoformat(), what)


def test_an_idle_guest_does_not_count(wb, host, clock, spool, monkeypatch):
    seconds = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: seconds[0])
    measured(wb, host)
    created = clock.time.isoformat()
    for _ in range(5):
        seconds[0] += 300
        host.cpu_ns += 3 * 10**9  # 1%
        host.overhead_ns += 12 * 10**9  # what QEMU itself uses does not count
        host.set_net(host.net_bytes + 100_000)  # 333 bytes/s
        clock.days(0.01 * HOUR)
        sweep(wb)
    assert wb.records.load("a")["last_activity"] == created


def test_load_is_shown(wb, host, clock, spool, monkeypatch):
    seconds = [0.0]
    monkeypatch.setattr("time.monotonic", lambda: seconds[0])
    measured(wb, host)
    assert go(wb.list_vms())[0]["load"] is None
    seconds[0] += 100
    host.cpu_ns += 10**9
    host.set_net(5000)
    sweep(wb)
    assert go(wb.list_vms())[0]["load"] == {"cpu_percent": 1.0, "net_bytes_per_second": 50}


def test_unknown_bridge_port_is_no_traffic(wb, host, clock, spool, monkeypatch):
    monkeypatch.setattr(host, "macs", lambda: [])
    measured(wb, host)
    sweep(wb)
    assert go(wb.list_vms())[0]["load"]["net_bytes_per_second"] is None


def test_extend_postpones_the_stop(wb, host, clock, spool):
    measured(wb, host)
    go(wb.extend("a", 10, "long test"))
    info = go(wb.list_vms())[0]
    assert info["extend_reason"] == "long test" and info["stop_at"] == info["extended_until"]
    assert pass_hours(wb, clock, spool, 9) == [] and state(host) == "running"
    go(wb.info("a"))  # another call keeps the extension
    assert wb.records.load("a")["extend_reason"] == "long test"
    [notice] = pass_hours(wb, clock, spool, 2)
    assert "SHUT DOWN" in notice["body"]
    pass_hours(wb, clock, spool, 1.1)
    assert state(host) == "shut off"


@pytest.mark.parametrize(("hours", "reason"), [(0, "x"), (25, "x"), (float("nan"), "x"), (1, "  ")])
def test_extend_refused(wb, clock, spool, hours, reason):
    vm(wb)
    with pytest.raises(PolicyError):
        go(wb.extend("a", hours, reason))


def test_vm_from_an_older_version_starts_fresh(wb, host, clock, spool):
    vm(wb)
    (wb._folder("a") / "activity.json").unlink()
    clock.days(100)
    sweep(wb)
    assert deliver(spool) == [] and wb.records.load("a")["last_activity"] == clock.time.isoformat()


def test_started_by_other_means_is_not_deleted(wb, host, clock, spool):
    measured(wb, host)
    pass_hours(wb, clock, spool, 1.1)
    pass_hours(wb, clock, spool, 1.1)
    pass_hours(wb, clock, spool, 47)
    host.domains["a"]["state"] = "running"
    clock.days(30)
    sweep(wb)  # takes the first load sample
    sweep(wb)
    assert state(host) == "running" and "delete_noticed" not in wb.records.load("a")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"idle_stop_after": "30m"},
        {"idle_delete_after": "1d"},
        {"idle_busy_samples": 0},
        {"notify_dir": "spool"},
    ],
)
def test_config_refused(kwargs):
    with pytest.raises(ValueError):
        Config(**kwargs)
