#!/bin/sh
# Installs opensonar without the graphical interface (Raspberry Pi and other small Linux computers):
# a Python environment in /opt/opensonar with the core and the service, and the systemd units
# opensonar-server and opensonar-record (both off). Run from the repository: sudo sh packaging/install-embedded.sh
set -e
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
PKG="$REPO/packaging"
python3 -m venv /opt/opensonar
/opt/opensonar/bin/pip install --upgrade pip
/opt/opensonar/bin/pip install "$REPO[server]"
ln -sf /opt/opensonar/bin/opensonar /usr/local/bin/opensonar
for unit in opensonar-server opensonar-record; do
    cp "$PKG/$unit.service" /etc/systemd/system/
    [ -e "/etc/default/$unit" ] || cp "$PKG/$unit.default" "/etc/default/$unit"
done
systemctl daemon-reload || true
echo "installed: $(/opt/opensonar/bin/opensonar --help | head -1)"
echo "record from boot: edit /etc/default/opensonar-record, then sudo systemctl enable --now opensonar-record"
