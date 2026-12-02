#!/bin/sh
set -eu

# Compose mounts the source and host rootfs read-only. Link the optional
# database configuration only when provisioned, without altering either mount.
mkdir -p /run/alloy-config
ln -sf /etc/alloy/config.alloy /run/alloy-config/config.alloy
rm -f /run/alloy-config/database.alloy
if [ -f /rootfs/volume2/docker/monitoring-extra/database.alloy ]; then
	ln -s /rootfs/volume2/docker/monitoring-extra/database.alloy /run/alloy-config/database.alloy
fi
exec /bin/alloy "$@"
