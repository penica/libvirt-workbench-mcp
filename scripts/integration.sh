#!/bin/sh
# Run the server from this checkout on a libvirt host, as the deployment user, and the live test from here.
# The host needs the same Python version as this machine and must see this folder under the same path.
# LWM_CONFIG is the server's configuration file on the host. Set LWM_* variables below to run it next to a deployed instance.
set -eu
host=${LWM_SSH_HOST:?set LWM_SSH_HOST}
user=${LWM_SSH_USER:?set LWM_SSH_USER, the deployment user}
url=${LWM_TEST_URL:?set LWM_TEST_URL, how this machine reaches the server}
config=${LWM_CONFIG:?set LWM_CONFIG, the configuration file as the host sees it}
repo=$(cd "$(dirname "$0")/.." && pwd)
deps=$(mktemp -d)
dir=/tmp/lwm-integration-$$
as="sudo -n -u $user env HOME=\$(getent passwd $user | cut -d: -f6) XDG_RUNTIME_DIR=/run/user/\$(id -u $user)"

cleanup() {
    ssh "$host" "$as sh -c 'kill \$(cat $dir/pid); cat $dir/server.log; rm -rf $dir'" >"$deps.log" 2>&1 || true
    echo "server log: $deps.log"
    rm -rf "$deps"
}

uv pip install -q --target "$deps" 'mcp>=2,<3' httpx pycdlib
tar -czf - -C "$deps" . | ssh "$host" "$as sh -c 'mkdir -m 700 $dir && tar -xzf - -C $dir'"
trap cleanup EXIT
ssh "$host" "$as sh -c 'cd $dir && PYTHONPATH=$dir:$repo/src PYTHONDONTWRITEBYTECODE=1 \
    nohup env ${LWM_SERVER_ENV:-} python3 -m libvirt_workbench_mcp --config $config >server.log 2>&1 & echo \$! >$dir/pid'"
sleep 5
cd "$repo" && LWM_TEST_URL="$url" uv run pytest tests/integration -v -p no:cacheprovider
