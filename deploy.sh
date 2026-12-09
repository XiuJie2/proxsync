#!/usr/bin/env bash
# Update this plugin on a NetBox server: pull, install, migrate, restart.
# Stops at the first failing step so NetBox is never restarted on half-deployed code.
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NETBOX_DIR="${NETBOX_DIR:-/opt/netbox}"
PYTHON="$NETBOX_DIR/venv/bin/python"

echo "==> Pull $PLUGIN_DIR"
git -C "$PLUGIN_DIR" pull --ff-only

echo "==> Install into $NETBOX_DIR/venv"
"$PYTHON" -m pip install -q --no-deps -e "$PLUGIN_DIR"
installed="$(cd "$NETBOX_DIR/netbox" && "$PYTHON" -c 'import os, pve_sync_plugin; print(os.path.dirname(pve_sync_plugin.__file__))')"
if [ "$installed" != "$PLUGIN_DIR/pve_sync_plugin" ]; then
    echo "!! NetBox loads pve_sync_plugin from $installed, not $PLUGIN_DIR" >&2
    exit 1
fi

cd "$NETBOX_DIR/netbox"
echo "==> Migrate"
"$PYTHON" manage.py migrate pve_sync_plugin
echo "==> Collect static files"
"$PYTHON" manage.py collectstatic --no-input >/dev/null

echo "==> Restart NetBox"
sudo systemctl restart netbox netbox-rq
systemctl --no-pager --lines=0 status netbox netbox-rq
