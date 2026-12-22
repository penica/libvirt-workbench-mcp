import asyncio
import os
import shlex

import pytest
from conftest import KEY

from libvirt_workbench_mcp.errors import CommandError, PolicyError
from libvirt_workbench_mcp.run import Result


def go(coroutine):
    return asyncio.run(coroutine)


def make(wb, name="t1", **kwargs):
    return go(wb.create("demo", name=name, **kwargs))


def test_create_and_delete(wb, host):
    info = make(wb, ssh_keys=[KEY], root_login=True)
    assert info["state"] == "running" and info["project"] == "demo"
    assert info["ssh"]["command"] == "ssh -p 22200 root@192.0.2.1"
    assert wb.forwarder.ports == {22200: "192.168.122.200"}
    second = make(wb, "t2")
    assert (second["address"], second["ssh"]["port"]) == ("192.168.122.201", 22201)
    assert [v["name"] for v in go(wb.list_vms("demo"))] == ["t1", "t2"]
    go(wb.delete("t1"))
    assert list(host.domains) == ["t2"] and not wb._folder("t1").exists()
    assert wb.forwarder.ports == {22201: "192.168.122.201"}


def test_taken_port_is_skipped(wb):
    wb.forwarder.taken.add(22200)
    assert make(wb)["ssh"]["port"] == 22201


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cpus": 99},
        {"memory": "64g"},
        {"disk": "1t"},
        {"image": "nope"},
        {"image": "ubuntu-24.04"},  # configured, not downloaded
        {"user": "root"},
        {"ssh_keys": ["not a key"]},
        {"ssh_keys": [KEY + "\nssh-rsa AAAA"]},
        {"root_login": True},
        {"packages": ["x; rm -rf /"]},
    ],
)
def test_create_refused(wb, host, kwargs):
    with pytest.raises(PolicyError):
        make(wb, **kwargs)
    assert not host.domains


@pytest.mark.parametrize("project", ["..", "a/b", "missing", ""])
def test_unknown_project(wb, project):
    with pytest.raises(PolicyError):
        go(wb.create(project))


def test_totals(wb, config):
    make(wb, "a", memory="4g")
    with pytest.raises(PolicyError, match="memory"):
        make(wb, "b", memory="4g")
    go(wb.stop("a"))
    make(wb, "b", memory="4g")
    with pytest.raises(PolicyError, match="memory"):
        go(wb.start("a"))
    config.max_total_disk = "40g"
    with pytest.raises(PolicyError, match="disks"):
        make(wb, "c", memory="1g")


def test_failed_define_leaves_nothing(wb, host, monkeypatch):
    def refuse(command, *args, original=host.virsh):
        if command == "define":
            raise CommandError("bad xml")
        return original(command, *args)

    monkeypatch.setattr(host, "virsh", refuse)
    with pytest.raises(CommandError):
        make(wb)
    assert not wb.forwarder.ports and not wb._folder("t1").exists()


def test_foreign_domain_is_left_alone(wb, host):
    host.domains["win11"] = {
        "xml": "<domain><name>win11</name></domain>",
        "state": "running",
        "snapshots": [],
    }
    assert go(wb.list_vms()) == []
    for action in (wb.delete, wb.stop, wb.reset, wb.info):
        with pytest.raises(PolicyError):
            go(action("win11"))
    with pytest.raises(PolicyError):
        make(wb, "win11")
    assert host.domains["win11"]["state"] == "running"


def test_snapshots_and_reset(wb, host, config):
    make(wb)
    go(wb.snapshot_create("t1", "clean"))
    go(wb.snapshot_revert("t1", "clean"))
    assert any(line.startswith("sudo -n date") for line in host.ssh)
    config.max_snapshots = 1
    with pytest.raises(PolicyError):
        go(wb.snapshot_create("t1", "more"))
    assert go(wb.reset("t1"))["snapshots"] == []
    assert host.domains["t1"]["state"] == "running"


def test_reboot_waits_for_new_boot(wb, host):
    make(wb)
    go(wb.reboot("t1"))
    assert host.boot == 1


def test_keep_and_prune(wb):
    make(wb, "a")
    make(wb, "b")
    go(wb.set_keep("a", True))
    assert go(wb.info("a"))["keep"]
    assert go(wb.prune())["removed"] == ["b"]
    assert len(go(wb.list_vms())) == 2  # dry run
    assert go(wb.prune(older_than="1d", dry_run=False))["removed"] == []
    go(wb.prune(dry_run=False))
    assert [v["name"] for v in go(wb.list_vms())] == ["a"]


def test_exec(wb, host):
    make(wb)
    host.ssh_result = Result(3, "out", "err")
    result = go(wb.exec("t1", ["echo", "a b;c"], env={"X": "1 2"}, workdir="/root"))
    assert result["exit_code"] == 3
    assert shlex.split(host.ssh[-1]) == [
        "sudo",
        "-n",
        "timeout",
        "-k",
        "5",
        "600",
        "env",
        "-C",
        "/root",
        "X=1 2",
        "echo",
        "a b;c",
    ]
    go(wb.stop("t1"))
    with pytest.raises(PolicyError):
        go(wb.exec("t1", ["true"]))


def test_copy_stays_in_the_share(wb, config, tmp_path):
    make(wb)
    share = tmp_path / "share" / "demo" / "vm-share"
    (share / "pkg.deb").write_bytes(b"deb")
    go(wb.copy_in("t1", "/tmp/pkg.deb", source=str(share / "pkg.deb")))
    go(wb.copy_out("t1", "/var/log/x", str(share / "x.log")))
    assert (share / "x.log").read_bytes() == b"from guest"
    os.symlink("/etc/hostname", share / "link")
    for path in ("/etc/hostname", str(share / "link"), str(share / ".." / "x")):
        with pytest.raises(PolicyError):
            go(wb.copy_in("t1", "/tmp/x", source=path))
    with pytest.raises(PolicyError):
        go(wb.copy_out("t1", "/etc/shadow", str(tmp_path / "out")))


def test_share_folder_may_not_be_a_symlink(wb, tmp_path):
    make(wb)
    share = tmp_path / "share" / "demo" / "vm-share"
    share.rmdir()
    os.symlink("/etc", share)
    with pytest.raises(PolicyError):
        go(wb.copy_in("t1", "/tmp/x", source=str(share / "hostname")))


def test_console_log(wb):
    make(wb)
    (wb._folder("t1") / "console.log").write_bytes(b"a\r\n\x1b[0;32mb\x1b[0m\r\r\n\x1b]3008;x\x1b\\c\r\n")
    assert go(wb.console_log("t1", 2)) == "b\nc"
