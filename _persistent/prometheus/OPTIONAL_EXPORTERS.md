# Optional authenticated exporters

These are deliberately opt-in. Do not copy application administrator
credentials into monitoring, add public routes, or commit live secrets.
The default Compose deployment is unchanged by these templates.

## PostgreSQL and MongoDB with Alloy

Use the built-in Alloy exporters; no additional containers are required.
Create a dedicated login in each of pg-arr, pg-atuin, pg-immich and
pg-keycloak, using an interactive administrative psql session:

```sql
CREATE ROLE ygg_monitor LOGIN;
GRANT pg_monitor TO ygg_monitor;
```

Set its unique password interactively with psql's `\password ygg_monitor`.
Grant CONNECT to the monitored database only if its normal ACL requires
it. Verify each connection using that role. Do not grant superuser.

In MongoDB's admin database, create a unique monitoring login through
an authenticated mongosh session:

```javascript
db.createUser({
  user: "ygg_monitor",
  pwd: passwordPrompt(),
  roles: [{ role: "clusterMonitor", db: "admin" }],
});
```

The optional Alloy configuration uses limited collectors and no collection
discovery. Add further privileges only if a verified collector needs them.

Create `/volume2/docker/alloy-monitoring-secrets` with restricted access.
Store five files without trailing newlines, readable by the Alloy container user and no other
unprivileged user. Use unique passwords, percent-encoded where required
by the URI syntax; use the actual database TLS policy (prefer TLS when
configured). The following are placeholders, not actual credentials:

- `pg-arr.dsn`: `postgresql://ygg_monitor:PASSWORD@pg-arr.ygg.nu:5432/postgres`
- `pg-atuin.dsn`: `postgresql://ygg_monitor:PASSWORD@pg-atuin.ygg.nu:5432/postgres`
- `pg-immich.dsn`: `postgresql://ygg_monitor:PASSWORD@pg-immich.ygg.nu:5432/postgres`
- `pg-keycloak.dsn`: `postgresql://ygg_monitor:PASSWORD@pg-keycloak.ygg.nu:5432/postgres`
- `mongo.dsn`: `mongodb://ygg_monitor:PASSWORD@mongo.ygg.nu:27017/admin?authSource=admin`

The ready-to-adapt [database Alloy file](optional/database.alloy) lives
outside the currently loaded directory. Once all five DSNs are ready,
add the following override to the deployed ygg-mon Compose service,
or use an equivalent Komodo-managed override outside the Git checkout.
The new directory has sibling file mounts, not a nested read-only mount.

```yaml
services:
  alloy:
    command: run --server.http.listen-addr=0.0.0.0:12345 --storage.path=/var/lib/alloy/data /etc/alloy-enabled
    volumes:
      - "../_persistent/loki/config.alloy:/etc/alloy-enabled/config.alloy:ro"
      - "../_persistent/prometheus/optional/database.alloy:/etc/alloy-enabled/database.alloy:ro"
      - "/volume2/docker/alloy-monitoring-secrets:/run/monitoring-secrets:ro"
```

If only a subset is ready, adapt a local copy of the database Alloy file
and remove the corresponding unused file/exporter/relabel blocks and
scrape targets before activation. Do not use empty DSNs. Ensure the
override remains part of subsequent Komodo deployments and recreate
Alloy when enabling it. Track the optional file in Komodo too if enabled.

Verify with `docker exec alloy alloy validate /etc/alloy-enabled`,
`pg_up{job="integrations/postgres"}` and
`mongodb_up{job="integrations/mongodb"}`. Expect one healthy series
per enabled database; inspect actual metric names before extending
functional alert rules. The default alert rules include backend-down
conditions for both optional jobs and generic scrape failure alerts.

Upstream references:
[Postgres](https://grafana.com/docs/alloy/latest/reference/components/prometheus/prometheus.exporter.postgres/),
[MongoDB](https://grafana.com/docs/alloy/latest/reference/components/prometheus/prometheus.exporter.mongodb/).

## ARR application metrics

Use Exportarr, one instance per application. A deployment example for
the five apps is provided in [exporters Compose template](optional/compose.exporters.yaml).
Place one API key per app in a restricted local file as described in the
template. ARR API keys may have write privileges: treat them as sensitive.
The template uses Compose secrets, limits resources and disables additional
expensive collection by default.

The template is a separate optional Compose project; do not deploy it
until its network path to the macvlan addresses is confirmed. It attaches
to the existing ygg-mon monitoring bridge for scrape traffic and relies
on the host's route to the application LAN. If the bridge cannot reach the
macvlan services, configure routing deliberately rather than publishing
exporter ports or assigning potentially conflicting LAN addresses.
Merge these scrape entries into the optional local scrape file described
in MONITORING.md. Do not add a new public ingress route.

```yaml
---
- job_name: exportarr
  scrape_interval: 120s
  scrape_timeout: 45s
  static_configs:
    - targets: ["exportarr-bazarr:9707"]
      labels:
        service_name: bazarr
    - targets: ["exportarr-lidarr:9707"]
      labels:
        service_name: lidarr
    - targets: ["exportarr-prowlarr:9707"]
      labels:
        service_name: prowlarr
    - targets: ["exportarr-radarr:9707"]
      labels:
        service_name: radarr
    - targets: ["exportarr-sonarr:9707"]
      labels:
        service_name: sonarr
```

Verify authenticated application metrics as well as `up`; a working
exporter listener alone is not proof of API access. The default rules include API availability and reported health-error alerts
for Lidarr, Prowlarr, Radarr and Sonarr, based on the v2.3.0 source and test
fixtures. Bazarr uses different metrics. Inspect queue and Bazarr metrics
before adding further alerts.
[Exportarr documentation](https://github.com/onedr0p/exportarr/tree/v2.3.0).

## Mosquitto

Create a dedicated monitoring account with read access to `$SYS/#`
only (include both subscription and receive ACLs if Dynamic Security is
used). Do not grant publish permission or subscribe to all application
topics. Use the broker's existing TLS policy and avoid high-cardinality
topic-level collection.

The optional Compose template includes a Mosquitto exporter service.
Select and pin a verified image digest for the documented maintained
Mosquitto exporter before deployment; provide its credentials via a
restricted local env file, not Git. The exporter only accepts username
and password as environment variables, so Docker administrators can
read them; do not reuse an application account.

Add the following optional scrape:

```yaml
---
- job_name: mosquitto
  static_configs:
    - targets: ["mosquitto-exporter:9234"]
```

Verify that broker statistics are actually returned and remain fresh.
Generic scrape failure alerting is already enabled. A broker telemetry
alert also checks for missing or nonadvancing `broker_uptime`, based on
this exporter's implementation. Verify that metric with the pinned image.
[Exporter documentation](https://github.com/rommelandrea/mosquitto-exporter).

## Activation and limitations

No optional exporter is deployed by default. Keep the existing TCP probes
as independent reachability checks. Deploy optional services incrementally
and verify connection, authentication, cardinality and resource usage.
These templates were not exercised on Pleiades. No database or broker
users were created and no API keys were retrieved.
