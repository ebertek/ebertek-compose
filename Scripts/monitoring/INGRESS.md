# External ingress monitoring

The aggregate check on hc validates Home Assistant's public frontend and
Keycloak's OIDC issuer. The edge check validates Cloudflare's `/cdn-cgi/trace`
response without reaching the origin. Both use HTTPS certificate validation
and independent Healthchecks heartbeats. GitHub Actions remains independent
and sends no local heartbeat.

Each endpoint has two attempts (20 and 18 seconds, with a two-second delay),
an eight-second connection timeout, and no internal curl retries. The existing
90-second systemd timeout bounds the aggregate service. Valid slow responses
still count as available. Journal JSON records endpoint, attempt, result,
recovery, remote IP and address family, CF-RAY and cumulative curl timings. Three seconds is slow
and ten seconds is very slow; these fields are diagnostic, not separate alerts.

## Rollout on hc

After source merge and merged-repository sync, import the changed Komodo
resources and run the existing Pull ygg-compose action. It atomically
synchronizes the installed probe and logs its SHA-256 without restarting the
ingress service or editing the merged checkout.

Initial manual rollout on hc as root:

```bash
bash /root/ygg-compose/Scripts/monitoring/sync-ingress-probe.sh
/usr/local/libexec/ygg-ingress-probe --probe-only
systemctl start ygg-ingress-probe.service
journalctl -u ygg-ingress-probe.service -n 25 --no-pager
```

Create a separate Healthchecks check named External Monitoring Connectivity
with a five-minute period and grace allowing probe duration and timer jitter.
Three minutes of grace tolerates normal slow runs; seven minutes is a starting
point if one missed interval should be tolerated. Configure notification routing
separately from public ingress.
Provision its distinct local ping URL in `/etc/ygg-monitoring/edge-heartbeat-url`
(root:root, mode 0600, same format as the existing ingress credential). Do not
put that URL in Git or logs.

Explicitly enable the new timer after the credential exists:

```bash
/usr/local/libexec/ygg-ingress-probe --edge-only
bash /root/ygg-compose/Scripts/monitoring/sync-ingress-probe.sh --enable-edge
systemctl start ygg-edge-probe.service
journalctl -u ygg-edge-probe.service -n 25 --no-pager
systemctl list-timers --all --no-pager 'ygg-*-probe.timer'
```

A failed aggregate check is not suppressed by an edge failure. When both fail,
investigate the monitoring path and compare the GitHub-hosted result before
attributing the incident to Ygg. An edge success does not prove that the tunnel
or origin is reachable. These observations are not simultaneous and do not
definitively localize a fault.

To roll back, disable the new timer, revert source changes, sync the merged
checkout, and atomically reinstall the previous **frontend** probe revision.
Do not restore the unauthenticated Home Assistant API probe. The ingress
credential and existing timer remain unchanged.
