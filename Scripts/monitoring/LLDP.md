# Pleiades LLDP collection

Yggflare uses the host daemon's control socket. The package startup options
stay in effect when the daemon switches to receive-only mode. Sharing the
socket directory keeps the current socket visible after the daemon restarts.

Stage the reviewed drop-in as
`/etc/systemd/system/lldpd.service.d/10-yggflare-receive-only.conf` during an
approved maintenance window. Compare the package unit's `ExecStart` and
local options with the drop-in first. The drop-in targets the Debian/Ubuntu
package and appends the receive-only option and the socket path.

1. Reload systemd and restart `lldpd` after approval.
2. Run `lldpcli -u /run/lldpd/lldpd.socket show configuration`. Confirm
   receive-only mode and the expected socket owner and group.
3. Deploy the reviewed Yggflare Compose service after the host socket passes.
   Run the same `lldpcli` command inside Yggflare, then check saved LLDP evidence
   after the next completed inventory job.

The old file bind can lose access to the socket in the interval between the
daemon restart and the container recreation. Schedule those steps together.
To recover, remove only this drop-in, reload systemd, restart the package
daemon and restore the previous Compose socket binding. Recreate Yggflare
after the restored host socket is available and repeat the observation checks.

Preserve unrelated daemon settings and existing socket access permissions.
