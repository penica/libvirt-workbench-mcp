#!/bin/sh
# Bridges for private networks between the VMs of one project: install.sh [COUNT]  (1-9, default 4)
# Run on the libvirt host as a user with sudo. Safe to run again; a larger COUNT adds bridges.
# Why this needs root: the server runs unprivileged and can neither create a bridge nor set firewall rules.
# It installs the guard (lwm-private-guard.nft and .service beside this script) and then, for each bridge
# virbr-lwpN: a libvirt system network without address, forwarding or DHCP, and a line in
# /etc/qemu/bridge.conf so that session VMs may attach. Other rules, bridges and networks are not touched.
# qemu-bridge-helper must already be set up (docs/INSTALL-FOR-AI.md, "Bridge access").
set -eu
count=${1:-4}
case $count in [1-9]) ;; *) echo "COUNT must be 1-9" >&2; exit 2 ;; esac
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# The firewall first, so that no bridge exists without it
sudo nft -c -f "$here/lwm-private-guard.nft"
sudo install -m 644 "$here/lwm-private-guard.nft" /etc/lwm-private-guard.nft
sudo install -m 644 "$here/lwm-private-guard.service" /etc/systemd/system/lwm-private-guard.service
sudo systemctl daemon-reload
sudo systemctl enable --quiet lwm-private-guard
sudo systemctl restart lwm-private-guard

virsh_sys() { sudo virsh -c qemu:///system "$@"; }
sudo mkdir -p /etc/qemu
n=0
while [ "$n" -lt "$count" ]; do
    bridge=virbr-lwp$n
    network=lwm-private-$n
    printf "<network><name>%s</name><bridge name='%s' stp='on' delay='0'/></network>\n" "$network" "$bridge" >"$tmp/net.xml"
    virsh_sys net-info "$network" >/dev/null 2>&1 || virsh_sys net-define "$tmp/net.xml" >/dev/null
    virsh_sys net-autostart "$network" >/dev/null
    virsh_sys net-list --name | grep -qx "$network" || virsh_sys net-start "$network" >/dev/null
    sudo grep -qx "allow $bridge" /etc/qemu/bridge.conf 2>/dev/null ||
        echo "allow $bridge" | sudo tee -a /etc/qemu/bridge.conf >/dev/null
    echo "$bridge ready"
    n=$((n + 1))
done
