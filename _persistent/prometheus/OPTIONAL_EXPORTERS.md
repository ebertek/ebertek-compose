# Authenticated monitoring rollout

The existing ygg-mon deployment is independent of this opt-in project.
The extra collector uses Alloy's embedded PostgreSQL and MongoDB exporters
and remote-writes to the existing Prometheus. Exportarr and the MQTT
exporter listen only on host loopback. Pleiades already has a macvlan host
interface for access to the application LAN. The extra collector has no
Docker socket or host rootfs mount. It consumes one additional container
but isolates optional credentials and changes from the working Alloy graph.

After merging, apply the Komodo resource sync and deploy ygg-mon once to
load the independent expected-target alerting and textfile configuration.
No new bind mounts are needed in the primary monitoring stack.
Run the commands below from the synced ygg-compose checkout on Pleiades.
The script stores all credentials and runtime configuration under
`/volume2/docker/monitoring-extra`, outside Git. It does not print passwords
or keys. Never paste the credential files, pending DSNs or provisioning logs
into chat or GitHub. Do not copy the existing application's admin login
into a monitoring exporter.

## Database exporters

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare database
sudo bash Scripts/monitoring/ygg-exporters.sh deploy database
```

Preparation connects to the existing four PostgreSQL containers using
their local administrator credentials, creates a unique password for
each dedicated `ygg_monitor` login, and grants only `pg_monitor`.
It also creates a MongoDB admin-database user with `clusterMonitor`.
Existing users are not overwritten or reset. Each database connection
uses the existing network and TLS policy; PostgreSQL prefers TLS.
The database exporter reads the local DSN, not the administrator password.
If a role already exists or authentication fails, the script stops.
Inspect the protected log and pending DSN locally before retrying.

Verify five backend series, each equal to 1:

```promql
pg_up{job="integrations/postgres"}
mongodb_up{job="integrations/mongodb"}
```

The embedded exporters are configured in [database.alloy](optional/database.alloy).
Additional metrics and alert thresholds should be based on the actual
live schema and database sizes.

## ARR exporters

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare arr
sudo bash Scripts/monitoring/ygg-exporters.sh deploy arr
```

Preparation reads the API keys from the existing local configuration files,
or prompts without echo when a key is not found. The five non-root Exportarr
containers read their own individually mounted files. Keys can have write
privileges, so keep them protected. The exporters use their application's
API for metrics, do not enable expensive additional collectors, and bind
only to host loopback ports 19707–19711. No LAN addresses are assigned.
The script does not change application settings or restart the applications.

Verify `up{job="exportarr"}` and the emitted application metrics.
The existing rules cover API unavailability and reported error-level health
issues for Lidarr, Prowlarr, Radarr and Sonarr. Bazarr has a different
metric schema. Inspect that schema before adding further functional alerts.

## Mosquitto

Create a dedicated account with subscribe and receive permission for
`$SYS/#` only. Do not enable anonymous authentication, broaden the existing
ACLs, or reuse the Home Assistant account. The broker configuration is
host-local, so the script does not automatically alter its authentication
or restart Mosquitto. If the broker requires TLS, adapt the exporter
endpoint and certificate configuration before activation.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare mqtt
sudo bash Scripts/monitoring/ygg-exporters.sh deploy mqtt
```

Preparation asks for the monitoring login and password locally, then
resolves the maintained exporter's image tag to a digest. The exporter
accepts credentials as environment variables, which Docker administrators
can inspect. It binds only to 127.0.0.1:19234 and reads broker statistics;
no topic-level collection is enabled.

Verify `up{job="mosquitto"}` and `broker_uptime{job="mosquitto"}`.
The existing stale-telemetry rule also checks whether uptime advances.
See the [exporter documentation](https://github.com/rommelandrea/mosquitto-exporter).

## Uptime Kuma

In Kuma settings, generate a dedicated Prometheus API key. Adding the first
key disables legacy username/password metrics authentication; verify that
there are no existing legacy scrapers first.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare kuma
sudo bash Scripts/monitoring/ygg-exporters.sh deploy kuma
```

Verify `up{job="kuma"}` and `monitor_status{job="kuma"}`. The existing
monitor-down alert ignores pending and maintenance states.

## Healthchecks

In the project's settings, create a read-only API key and note the project
UUID. The host must provide HTTPS access to the bearer-authenticated
`/projects/UUID/metrics/` endpoint. If Cloudflare Access protects that
endpoint, configure authorized service access separately; do not disable
Access or TLS validation. The independent heartbeat remains unchanged.

```sh
sudo bash Scripts/monitoring/ygg-exporters.sh prepare healthchecks
sudo bash Scripts/monitoring/ygg-exporters.sh deploy healthchecks
```

The script prompts for the hostname, project UUID and key. Verify
`up{job="healthchecks"}` and `hc_check_up{job="healthchecks"}`.
See [Healthchecks Prometheus documentation](https://healthchecks.io/docs/configuring_prometheus/).

## Deployment behavior and rollback

Activation is additive: previously enabled groups are kept in a local
manifest, so subsequent deployments do not remove their scrape jobs.
The collector configuration is validated before it is copied to the
persistent directory. The optional project is managed separately from
Komodo's standard stack deployment; rerun the deploy command after template
updates. It is not started by standard ygg-mon deployment. Existing
containers and the 67 baseline targets are not recreated by the script.

To stop all optional monitoring without changing the existing monitoring
stack or deleting database users and credentials:

```sh
sudo docker compose --env-file /volume2/docker/monitoring-extra/compose.env \
  -f _persistent/prometheus/optional/compose.exporters.yaml \
  --profile arr --profile mqtt down
sudo rm -f /volume2/docker/ygg-optional-monitoring.prom
```

Rerunning a deploy command restores the previously enabled groups.
To rotate credentials, coordinate the backend credential update and the
local files explicitly. Do not delete the DSNs and rerun provisioning
against a live role.

## Final checks

```sh
docker exec prometheus promtool query instant http://localhost:9090 'count by (job) (up)'
docker exec prometheus promtool query instant http://localhost:9090 'up == 0'
docker exec prometheus promtool query instant http://localhost:9090 'pg_up or mongodb_up'
docker logs --since 5m alloy-extra
```

Expect 13 new targets when all groups are enabled, in addition to the 67
baseline targets. Existing semantic alerts and generic scrape-down alerts
cover received optional telemetry. The script publishes non-secret expected
target counts at `/volume2/docker/ygg-optional-monitoring.prom`. Primary
Alloy collects these through its existing node exporter. This enables
one pipeline-wide alert for complete optional telemetry loss and separate
per-job alerts for missing targets, independently of the extra collector.
No optional targets are expected before activation. Verify the marker metric
and `node_textfile_scrape_error` as well. Do not assume a successful scrape proves backend access: verify
the actual application and database metrics. No credentials were
provisioned or deployment exercised by this repository change.
