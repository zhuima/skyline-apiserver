#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
umask 077
test "$(id -u)" -eq 0
test -x /opt/stack/bifrost/bin/python
test -s /root/.config/openstack/clouds.yaml
/opt/stack/bifrost/bin/python -B -m unittest -q test_redfish_sync
install -d -o root -g root -m 0700 /etc/ironic-redfish-sync /etc/ironic-redfish-sync/credentials
install -o root -g root -m 0700 redfish_sync.py /usr/local/sbin/ironic-redfish-sync
install -o root -g root -m 0644 ironic-redfish-sync.service ironic-redfish-sync.path /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/ironic-redfish-sync.{service,path}
systemctl daemon-reload
systemctl enable --now ironic-redfish-sync.path
systemctl is-active ironic-redfish-sync.path
