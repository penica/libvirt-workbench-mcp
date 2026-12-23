# Installation guide for coding agents

For an agent installing libvirt-workbench-mcp on a fresh Ubuntu host (26.04; 24.04 should work but is
untested). Run the steps in order. Every step can be run again. If a check does not give the expected output,
stop and tell the human.

## Rules
- **ASK HUMAN** marks a step you must not run until the human has seen the commands and said yes.
- Never choose `0.0.0.0`, another non-loopback address, or `publish_address` on your own.
- Do not create, print or store tokens or private keys yourself.
- Do not change existing libvirt domains, networks or firewall rules.

Commands run as your own login with `sudo`. Result: the server runs as the dedicated user `lwm`, listens on
`127.0.0.1:9310` and serves agents **on this host**.

## 1. Prerequisites (read only)
```sh
. /etc/os-release; echo "$ID $VERSION_ID"     # ubuntu 26.04
uname -m                                      # x86_64
test -e /dev/kvm && echo kvm                  # kvm   (if missing: virtualization is off; stop)
python3 -c 'import sys; print(sys.version_info >= (3, 11))'   # True
ss -ltn | grep -c ':9310 '                    # 0     (else pick another port)
ip -4 route | grep -c '192\.168\.150\.'       # 0     (else pick another subnet and use it below)
ip link show virbr-lwm 2>/dev/null | wc -l    # 0 on a first install
df -h /var/lib                                # 40 GB or more free is sensible
```

## 2. Packages and user — ASK HUMAN (sudo, installs packages, adds a user)
```sh
sudo apt-get update
sudo apt-get install -y qemu-system-x86 qemu-utils qemu-system-common libvirt-daemon-system \
  libvirt-clients dnsmasq-base openssh-client python3-venv nftables
id lwm 2>/dev/null || sudo useradd --system --create-home --home-dir /var/lib/lwm \
  --shell /usr/sbin/nologin -G kvm lwm
sudo loginctl enable-linger lwm
```
`lwm` must **not** be in group `libvirt`: that would give it control of every system VM.
```sh
id -nG lwm                                    # lwm kvm
sudo -u lwm env XDG_RUNTIME_DIR=/run/user/$(id -u lwm) virsh -c qemu:///session version   # prints versions
```

## 3. Guest network — ASK HUMAN (sudo, new network and NAT)
```sh
cat > /tmp/lwm-test.xml <<'XML'
<network>
  <name>lwm-test</name>
  <forward mode='nat'/>
  <bridge name='virbr-lwm' stp='on' delay='0'/>
  <ip address='192.168.150.1' netmask='255.255.255.0'>
    <dhcp><range start='192.168.150.100' end='192.168.150.199'/></dhcp>
  </ip>
</network>
XML
sudo virsh -c qemu:///system net-info lwm-test >/dev/null 2>&1 || sudo virsh -c qemu:///system net-define /tmp/lwm-test.xml
sudo virsh -c qemu:///system net-autostart lwm-test
sudo virsh -c qemu:///system net-list --name | grep -qx lwm-test || sudo virsh -c qemu:///system net-start lwm-test
ip -4 -br addr show virbr-lwm                 # ... 192.168.150.1/24
```

## 4. Firewall — ASK HUMAN (sudo, firewall)
Without this, test VMs reach the LAN and every service on this host. The rules touch only `virbr-lwm`.
Other firewalls on the host (ufw, Docker) can still block guest traffic; report that rather than changing them.
```sh
sudo tee /etc/lwm-guard.nft >/dev/null <<'NFT'
table inet lwm_guard
delete table inet lwm_guard
table inet lwm_guard {
  set private4 {
    type ipv4_addr; flags interval
    elements = { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10, 127.0.0.0/8 }
  }
  chain input {
    type filter hook input priority 0; policy accept;
    iifname "virbr-lwm" ct state established,related accept
    iifname "virbr-lwm" udp dport { 53, 67 } accept
    iifname "virbr-lwm" tcp dport 53 accept
    iifname "virbr-lwm" drop
  }
  chain forward {
    type filter hook forward priority 0; policy accept;
    iifname "virbr-lwm" ct state established,related accept
    iifname "virbr-lwm" oifname "virbr-lwm" drop
    iifname "virbr-lwm" ip daddr @private4 drop
  }
}
# VM to VM is switched by the bridge and never reaches the inet hooks above (br_netfilter is not loaded)
table bridge lwm_guard
delete table bridge lwm_guard
table bridge lwm_guard {
  chain forward {
    type filter hook forward priority 0; policy accept;
    meta ibrname "virbr-lwm" drop
  }
}
NFT
sudo tee /etc/systemd/system/lwm-guard.service >/dev/null <<'UNIT'
[Unit]
Description=Firewall for libvirt-workbench-mcp test VMs
Before=libvirtd.service

[Service]
Type=oneshot
ExecStart=/usr/sbin/nft -f /etc/lwm-guard.nft
ExecStop=/usr/sbin/nft delete table inet lwm_guard
ExecStop=-/usr/sbin/nft delete table bridge lwm_guard
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
UNIT
sudo nft -c -f /etc/lwm-guard.nft             # no output
sudo systemctl daemon-reload && sudo systemctl enable lwm-guard && sudo systemctl restart lwm-guard
sudo nft list table inet lwm_guard | grep -c virbr-lwm     # 7 or more
sudo nft list table bridge lwm_guard | grep -c virbr-lwm   # 1: VMs cannot reach each other
```

## 5. Bridge access — ASK HUMAN (sudo, setuid program)
The user's VMs attach to the bridge through `qemu-bridge-helper`, which must be setuid root. Tell the human:
every local user can then attach to the bridges listed in `/etc/qemu/bridge.conf`.
```sh
sudo mkdir -p /etc/qemu
sudo grep -qx 'allow virbr-lwm' /etc/qemu/bridge.conf 2>/dev/null || echo 'allow virbr-lwm' | sudo tee -a /etc/qemu/bridge.conf
dpkg-statoverride --list /usr/lib/qemu/qemu-bridge-helper || \
  sudo dpkg-statoverride --update --add root root 4755 /usr/lib/qemu/qemu-bridge-helper
stat -c %a /usr/lib/qemu/qemu-bridge-helper   # 4755
```

## 6. Install the server — ASK HUMAN (sudo)
Get the wheel: download `libvirt_workbench_mcp-<version>-py3-none-any.whl` of the latest release from
<https://github.com/penica/libvirt-workbench-mcp/releases>. If there is no release yet, build it from a
checkout with `uv build --wheel` (or ask the human for the file). Put it in `/tmp`.
```sh
sudo -u lwm python3 -m venv /var/lib/lwm/venv
sudo -u lwm /var/lib/lwm/venv/bin/pip install --upgrade /tmp/libvirt_workbench_mcp-*.whl   # one wheel only
sudo -u lwm /var/lib/lwm/venv/bin/libvirt-workbench-mcp --version                          # the version
```

## 7. Configuration (safe example) — ASK HUMAN (sudo)
Loopback only. No SSH forwarding: agents on this host reach the guests at their own addresses.
```sh
sudo -u lwm mkdir -p /var/lib/lwm/.config/systemd/user
sudo -u lwm tee /var/lib/lwm/.config/libvirt-workbench-mcp.toml >/dev/null <<'TOML'
transport = "http"
host = "127.0.0.1"
port = 9310
uri = "qemu:///session"
bridge = "virbr-lwm"
subnet = "192.168.150.0/24"
address_start = 10          # keep outside the DHCP range (.100-.199)
address_end = 99
max_total_disk = "40g"      # fit this to the free space
max_total_memory = "8g"     # fit this to the host
idle_cleanup = true         # idle: shut down after 2h, delete after 3 days; keep=true prevents deletion
TOML
```
All keys: [CONFIGURATION.md](CONFIGURATION.md). Keep an existing file unless the human wants it replaced.

**No authentication:** every local user and process can create VMs and run commands in them. If that is not
acceptable, ASK HUMAN to set `auth_token` themselves.

## 8. Service — ASK HUMAN (sudo, opens a port on loopback)
```sh
sudo -u lwm tee /var/lib/lwm/.config/systemd/user/libvirt-workbench-mcp.service >/dev/null <<'UNIT'
[Unit]
Description=libvirt-workbench-mcp

[Service]
ExecStart=%h/venv/bin/libvirt-workbench-mcp --config %h/.config/libvirt-workbench-mcp.toml
Restart=on-failure
# The libvirt daemon and the VMs must survive a restart of the server.
KillMode=process

[Install]
WantedBy=default.target
UNIT
run="sudo -u lwm env XDG_RUNTIME_DIR=/run/user/$(id -u lwm)"
$run systemctl --user daemon-reload
$run systemctl --user enable --now libvirt-workbench-mcp
$run systemctl --user restart libvirt-workbench-mcp
$run systemctl --user is-active libvirt-workbench-mcp     # active
ss -ltn | grep ':9310 '                                   # 127.0.0.1:9310 only
```

## 9. Verify
```sh
sudo -u lwm /var/lib/lwm/venv/bin/python - <<'PY'
import asyncio
from mcp import Client

async def main():
    async with Client("http://127.0.0.1:9310/mcp") as client:
        print((await client.call_tool("version", {})).content[0].text)

asyncio.run(main())
PY
```
Expected: JSON with `libvirt_workbench_mcp`, `libvirt` and `"uri": "qemu:///session"`. (With `auth_token` set
this check is refused; verify from a client instead.) Errors:
`sudo journalctl _SYSTEMD_USER_UNIT=libvirt-workbench-mcp.service -n 30`.

## 10. Register in your client
Use one of the examples under [Connect a client](../README.md#connect-a-client) with
`http://127.0.0.1:9310/mcp`. Then, through the client: `version`, `image_add` (`ubuntu-26.04`, a download of
about 1 GB), `vm_create` with `project` set, `vm_exec` with `["apt-get", "update"]` (proves network and DNS),
and `vm_delete`.

## Private networks between VMs — ASK HUMAN (sudo, bridges, firewall)
Only on request: `vm_create private_network=true` then joins VMs of one project on a bridge of their own.
Needs step 5. From a checkout of the project, on the host:
```sh
deploy/private-networks/install.sh 4          # 4 lines "virbr-lwpN ready"; safe to run again
sudo nft list table bridge lwm_private | grep -c virbr-lwp   # 2
sudo nft list table inet lwm_private | grep -c virbr-lwp     # 11
```
Add `private_bridges = ["virbr-lwp0", "virbr-lwp1", "virbr-lwp2", "virbr-lwp3"]` to the configuration (step 7)
and restart the server (step 8). Details: [CONFIGURATION.md](CONFIGURATION.md#private-networks).

## Access from other machines — ASK HUMAN
Only on request. It needs `host` set to one private address (not `0.0.0.0`), a firewall that limits port 9310,
and for SSH to guests `publish_address` (ports 22200-22299). Anyone who reaches these ports without
`auth_token` has full control; the token and the SSH ports are not encrypted or protected by the server.

## Uninstall and rollback — ASK HUMAN
Undo only what this guide created. Deleting VMs and the user destroys their disks.
```sh
run="sudo -u lwm env XDG_RUNTIME_DIR=/run/user/$(id -u lwm)"
$run virsh -c qemu:///session list --all        # delete each with vm_delete first
$run systemctl --user disable --now libvirt-workbench-mcp
sudo loginctl disable-linger lwm && sudo loginctl terminate-user lwm
sudo userdel --remove lwm
sudo dpkg-statoverride --remove /usr/lib/qemu/qemu-bridge-helper && sudo chmod 0755 /usr/lib/qemu/qemu-bridge-helper
sudo sed -i '/^allow virbr-lwm$/d' /etc/qemu/bridge.conf
sudo virsh -c qemu:///system net-destroy lwm-test; sudo virsh -c qemu:///system net-undefine lwm-test
sudo systemctl disable --now lwm-guard
sudo rm /etc/systemd/system/lwm-guard.service /etc/lwm-guard.nft && sudo systemctl daemon-reload
```
Keep the helper's mode and override if they existed before step 5. Packages stay unless the human wants them
removed. Remove the entry from the client's configuration.
