#!/usr/bin/env bash
# Update this plugin on a NetBox server: pull, install, migrate, restart.
# Stops at the first failing step so NetBox is never restarted on half-deployed code.
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PLUGIN_MODULE="pve_sync_plugin"
NETBOX_DIR="${NETBOX_DIR:-/opt/netbox}"
NETBOX_USER="${NETBOX_USER:-netbox}"   # the user the netbox services run as
PYTHON="$NETBOX_DIR/venv/bin/python"

echo "==> Pull $PLUGIN_DIR"
git -C "$PLUGIN_DIR" pull --ff-only

echo "==> Install into $NETBOX_DIR/venv"
"$PYTHON" -m pip install -q --no-deps -e "$PLUGIN_DIR"

cd "$NETBOX_DIR/netbox"
# Import as the service user: root can read anything (e.g. /root), the
# netbox user may not, and then NetBox would crash only after the restart.
installed="$(sudo -u "$NETBOX_USER" "$PYTHON" -c "import os, $PLUGIN_MODULE; print(os.path.realpath(os.path.dirname($PLUGIN_MODULE.__file__)))")" || {
    echo "!! User $NETBOX_USER cannot import $PLUGIN_MODULE: is $PLUGIN_DIR readable by $NETBOX_USER?" >&2
    exit 1
}
if [ "$installed" != "$PLUGIN_DIR/$PLUGIN_MODULE" ]; then
    echo "!! NetBox loads $PLUGIN_MODULE from $installed, not $PLUGIN_DIR" >&2
    exit 1
fi

echo "==> Migrate"
"$PYTHON" manage.py migrate "$PLUGIN_MODULE"
echo "==> Collect static files"
"$PYTHON" manage.py collectstatic --no-input >/dev/null

# Loads every configured plugin as the service user, so a broken install of
# any plugin (not just this one) stops the deploy before NetBox goes down.
echo "==> Check NetBox as $NETBOX_USER"
sudo -u "$NETBOX_USER" "$PYTHON" manage.py check

echo "==> Restart NetBox"
sudo systemctl restart netbox netbox-rq
systemctl --no-pager --lines=0 status netbox netbox-rq
