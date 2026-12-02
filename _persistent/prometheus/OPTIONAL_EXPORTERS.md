# Authenticated monitoring rollout

Use the existing Alloy and Prometheus containers. No second Alloy process,
additional Compose project, public route or new macvlan address is needed.
Exportarr runs in ygg-arr and the MQTT exporter in ygg-hass. Their opt-in
profiles are disabled until local credentials have been provisioned.
Metrics listeners bind to the existing host-side macvlan shim
(10.4.21.1), not all interfaces. They are not authenticated; restrict
LAN access if necessary. Prometheus already uses that shim for Yggflare.

After merging, apply the Komodo Resource Sync and redeploy ygg-mon once.
The default deployment has no new scrape targets until they are enabled.
For manual Alloy validation after this deployment, use
`docker exec alloy alloy validate /run/alloy-config`.
The existing Alloy entrypoint links the main configuration and, when
provisioned, the database exporter configuration from its existing
read-only rootfs mount. Prometheus has a separate read-only optional
scrape directory, not a nested mount under its existing configuration.

Run commands from `/home/docker/ygg-compose` on Pleiades. All credentials
and generated configuration stay outside Git under
`/volume2/docker/monitoring-extra`. Do not paste credentials, pending DSNs
or provisioning logs into chat or GitHub.

## Databases

```sh
cd /home/docker/ygg-compose
sudo bash Scripts/monitoring/ygg-exporters.sh prepare database
sudo bash Scripts/monitoring/ygg-exporters.sh deploy database
```

Preparation creates unique dedicated ygg_monitor logins with pg_monitor
in pg-arr, pg-atuin, pg-immich and pg-keycloak and clusterMonitor in MongoDB.
Existing accounts are never reset. The script stops if creation fails.
The deploy command validates the combined Alloy configuration before
restarting only Alloy to activate the database exporters. Database
containers are not restarted. Verify four pg_up and one mongodb_up series
equal to 1. Local credentials use the backend's existing TLS policy;
PostgreSQL prefers TLS.

## ARR

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare arr
```

The script reads existing local API keys or prompts without echo.
In Komodo, enable the ygg-arr profile by setting its environment to
`COMPOSE_PROFILES = nfs,monitoring-arr`. Persist this setting in the
private resource override if Resource Sync would otherwise revert it.
Deploy ygg-arr through Komodo; the exporter services are part of that stack.
Then run:

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh deploy arr
```

The five Exportarr containers use individual Compose secret files and
bind to 10.4.21.1 ports 19707–19711. Verify actual API metrics in addition
to up. The existing semantic rules cover Lidarr, Prowlarr, Radarr and
Sonarr; Bazarr uses different metrics. No application API settings are
changed. API keys can have write privileges; keep them protected.

## Mosquitto

Create a dedicated account allowed only to subscribe/read `$SYS/#`.
The broker's local authentication and ACL configuration must be reviewed
before creating this account; do not broaden existing ACLs or enable
anonymous access. Use the existing TLS policy.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare mqtt
```

The script prompts for the monitoring login and password and prints
the image digest to use. Set the ygg-hass Komodo environment to
`COMPOSE_PROFILES = nfs,monitoring-mqtt` and the printed
MOSQUITTO_EXPORTER_IMAGE digest. Persist those settings in the private
resource override if necessary. Deploy ygg-hass, then:

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh deploy mqtt
```

The exporter listens on 10.4.21.1:19234. Its credential environment
variables are visible to Docker administrators. Verify up and advancing
broker_uptime.

## Kuma

Create a dedicated Prometheus API key in Kuma settings. Adding the first
key disables legacy username/password metrics authentication; verify
existing integrations before doing so.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare kuma
sudo bash Scripts/monitoring/ygg-exporters.sh deploy kuma
```

Verify up and monitor_status for job kuma.

## Healthchecks

Create a read-only project API key under Project Settings and note the
project UUID. The HTTPS metrics endpoint must be reachable from Prometheus;
if Cloudflare Access protects it, configure authorized service access
rather than disabling Access or TLS verification.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare healthchecks
sudo bash Scripts/monitoring/ygg-exporters.sh deploy healthchecks
```

The script prompts locally for hostname, UUID and API key. Verify up and
hc_check_up for job healthchecks. The independent heartbeat is unchanged.

## Rollout and verification

Activation is additive and stored in a local manifest. The script
validates Prometheus before reloading it; if validation fails, it
restores the previous optional scrape files. The existing Alloy node
exporter reads a non-secret expected-target marker from the host, allowing
the central alert rules to distinguish total optional telemetry loss from
a partially missing job. No optional targets are expected before activation.

```sh
docker exec prometheus promtool query instant http://localhost:9090 'count by (job) (up)'
docker exec prometheus promtool query instant http://localhost:9090 'up == 0'
docker exec prometheus promtool query instant http://localhost:9090 'pg_up or mongodb_up'
docker exec prometheus promtool query instant http://localhost:9090 'ygg_optional_expected_targets'
docker exec prometheus promtool query instant http://localhost:9090 'node_textfile_scrape_error{namespace="pleiades"}'
```

Expect 13 new targets when all groups are enabled, in addition to the 67
baseline targets. Verify backend metrics as well as successful scrapes.
The script does not automatically alter Komodo settings, create broker
users or modify Cloudflare Access. No live deployment was performed.

To disable optional monitoring, first disable the respective profiles in
Komodo and explicitly stop/remove only the exporter containers. Remove
the corresponding generated scrape files and expected-target marker on
the host, validate Prometheus and reload it. To disable the database
exporters, remove the host-local database.alloy configuration and restart
Alloy. Keep credential files and database roles intact unless deliberately
revoking them. Do not edit the merged checkout or delete application data.
