# Ygg monitoring coverage

This is a repository-level audit of all 14 Compose stacks. Direct Prometheus
scrapes, Alloy remote-write integrations and TCP probes are complementary.
A healthy scrape or TCP connection is not proof of a healthy application.
The deployment and live metric schemas must still be verified.

## Coverage by Compose stack

| Stack        | Native or existing exporter                            | TCP-only coverage                                                                  | Remaining gaps                                                                |
| ------------ | ------------------------------------------------------ | ---------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| ebertek      | Alloy node and cAdvisor remote write                   | —                                                                                  | BIND statistics exporter; offsite service checks                              |
| tntphoto     | —                                                      | —                                                                                  | MariaDB, NGINX, WordPress, Healthchecks (optional authenticated scrape below) |
| ygg-arr      | Recyclarr, Unpackerr                                   | Bazarr, Lidarr, PostgreSQL, Prowlarr, Radarr, Requestrr, Sonarr                    | ARR API and SQL metrics                                                       |
| ygg-birdnet  | BirdNET                                                | —                                                                                  | Verify native metric names before functional rules                            |
| ygg-core     | Cloudflared, Keycloak, OAuth2 Proxy, Traefik, Yggflare | NGINX, PostgreSQL                                                                  | Autoheal and Cloudflare DDNS: container/log health; SQL metrics               |
| ygg-download | Mousehole                                              | qBittorrent                                                                        | Gluetun VPN functionality and qBittorrent API metrics                         |
| ygg-gramps   | Redis via Alloy                                        | Gramps                                                                             | Celery worker/task health                                                     |
| ygg-hass     | Frigate, Home Assistant, InfluxDB                      | ESPHome, Music Assistant, Alexa skill, Matter, MQTT, Scrypted, Vonage, Zigbee2MQTT | PS5 MQTT and device-level application metrics                                 |
| ygg-home     | —                                                      | Books, Picard, Plex, Tautulli, TinyMediaManager                                    | Bjornify, PlexTraktSync, Ofelia, Wolf and Plex API metrics                    |
| ygg-immich   | Immich API/microservices, Redis via Alloy              | ML, PostgreSQL                                                                     | SQL and ML application-level metrics                                          |
| ygg-komodo   | —                                                      | Komodo, MongoDB                                                                    | MongoDB authenticated exporter                                                |
| ygg-mon      | Alertmanager, Alloy, Grafana, Loki, Prometheus         | Kuma, MCP Grafana                                                                  | Kuma authenticated metrics (optional below)                                   |
| ygg-other    | Atuin                                                  | Browser, CloudBeaver, IRC, PostgreSQL, SMTP, Visit, Vaultwarden                    | acme.sh renewal, SQL, mail queue and application metrics                      |
| ygg          | Alloy node and cAdvisor remote write                   | —                                                                                  | Verify live remote host telemetry                                             |

The existing remote-write configuration includes node and Docker telemetry,
plus an expected Windows exporter sender. The Pleiades Alloy TCP probes run
only on Pleiades, using the Compose-assigned IPv4 addresses. Offsite services
and host-networked/batch workloads are deliberately not assigned guessed
listener ports. No external Traefik or Cloudflare route is added.

37 TCP listeners are covered. If a service is intentionally stopped,
silence its service-specific alert. Keep the probe list and the corresponding
missing-telemetry expressions synchronized when adding/removing services.
A listener is checked every 60 seconds with a five-second timeout.

## Optional authenticated native metrics

The existing Alloy process provides embedded database exporters. Exportarr
and MQTT exporters use opt-in profiles in their existing stacks, and
Prometheus scrapes them, Kuma and Healthchecks directly. Alloy reads an
optional host textfile inventory for missing-telemetry alerts. Follow the
[authenticated exporter rollout](OPTIONAL_EXPORTERS.md) to prepare local
credentials and activate groups incrementally.

## Pleiades cgroup memory contention

The existing capacity alerts still use cAdvisor working set at 85%/95%.
Working set includes reclaimable slab, so a high value is not by itself
evidence of allocation stalls or a leak.

The cgroup v2 collector reads Docker systemd scopes under
`/sys/fs/cgroup/system.slice`. The `cgroup-memory` service in `ygg-mon`
collects every 30 seconds into a dedicated Docker volume. The existing
Alloy container mounts that volume read-only and uses a textfile-only
component with job `integrations/cgroup_memory`. No additional Alloy
process, public endpoint, credentials or Docker socket is required.

Container identities are joined with cAdvisor by instance and cgroup ID.
Counters are converted to rates before IDs are aggregated into stable
Compose service labels. Unsupported optional event counters are omitted.

### Fresh-host deployment and updates

Deploy the synchronized `ygg-mon` stack through Komodo. The Compose definition
includes the collector, its pinned Python runtime, volume initialization and
Alloy wiring. No host Python installation, manual `systemctl` command or host
file permission change is needed for ongoing collection.

The short-lived `cgroup-memory-init` service sets ownership on its dedicated
metrics volume. It has no host files, cgroups, source code, network or Docker
socket mounted. The collector then runs as UID/GID `65534:65534`, with all
capabilities dropped, a read-only root filesystem and read-only mounts for
host cgroups and the public collector code. Its only writable mount is the
metrics volume. Code changes restart the collector through the stack's
tracked configuration; code is never executed as host root.

This deployment requires Linux cgroup v2, the rootful Docker systemd cgroup
layout and read access to the relevant memory files. Unsupported layouts
fail explicitly. Alloy does not depend on collector health, so its existing
host and application telemetry remains independent. Hosts without
`YGG_CGROUP_TEXTFILE_DIR` do not scrape the new component.

The loop publishes immediately, handles SIGTERM and exits nonzero after a
collection failure so Docker's restart policy can act. A failed run leaves
its previous timestamp unchanged. The healthcheck tests timestamp freshness;
file existence or a running process alone is not sufficient. Samples older
than three minutes are excluded from contention and slab alerts. Missing
collector telemetry alerts after ten minutes while host telemetry is up.

### Verify telemetry and alerts

Allow roughly a minute for the initial collection, Alloy scrape and rule
evaluation, then run on Pleiades:

```sh
docker inspect --format '{{.State.Health.Status}}' ygg-cgroup-memory
docker logs --tail 20 ygg-cgroup-memory
docker exec prometheus promtool query instant http://localhost:9090 'time() - ygg_cgroup_memory_collected_timestamp_seconds{job="integrations/cgroup_memory",namespace="pleiades"}'
docker exec prometheus promtool query instant http://localhost:9090 'node_textfile_scrape_error{job="integrations/cgroup_memory",namespace="pleiades"}'
docker exec prometheus promtool query instant http://localhost:9090 'ygg:container_memory_identity unless on (instance, id) ygg_cgroup_memory_slab_bytes{job="integrations/cgroup_memory",namespace="pleiades"}'
docker exec prometheus promtool query instant http://localhost:9090 'ygg:container_memory_slab_bytes{name="immich"} / 1024^2'
docker exec prometheus promtool query instant http://localhost:9090 'ygg:container_memory_pressure:percent5m{name="immich"}'
docker exec prometheus promtool query instant http://localhost:9090 'ygg:container_memory_events:rate5m{name="immich"}'
docker exec prometheus promtool query instant http://localhost:9090 'ALERTS{alertstate="firing",alertname=~"Ygg(Container.*|CgroupMemory.*|HostSwapActivity)"}'
```

Expect healthy status, a collection age below 180 seconds, zero textfile
scrape errors and no unmatched container identities. Both slab and PSI
series should exist for Immich. Rate rules need at least two samples, and
the five-minute rate window needs time to fill. Existing cAdvisor OOM metrics
and host swap counters remain independent of this collector.

The existing node exporter keeps its optional inventory directory. Its
relabel stage drops only `ygg_cgroup_memory_*` from the legacy directory;
this prevents the old timer from duplicating metrics or hiding a failed
Compose collector. Check any enabled `ygg_optional_expected_targets` inventory
still appears after deployment.

### Retire an existing host timer

Existing installations keep running until the replacement has been accepted.
The migration is a separate, explicit action; normal stack deployment does
not stop host services or remove host files. From the synchronized checkout:

```sh
cd /home/docker/ygg-compose
sudo python3 Scripts/monitoring/retire_cgroup_memory_timer.py
sudo python3 Scripts/monitoring/retire_cgroup_memory_timer.py --apply
```

The first command is read-only. Both commands require fresh metrics from the
new job, an active freshness recording rule and matching cAdvisor coverage.
The helper recognizes the exact root-owned script and unit files from the
original rollout. It rejects changed files, symlinks, writable privileged
files, systemd drop-ins and unrelated output metrics. A fresh host with no
legacy installation needs no migration.

Explicit apply disables the known timer, stops its service and removes only
its recognized `/volume2/docker/ygg_cgroup_memory.prom` file. Disabled unit
files and the root-owned installed script remain available for rollback.
Repeat apply is safe. An unfamiliar or incomplete legacy installation needs
operator review; the helper will not guess ownership. `--prometheus-url` can
select another reachable private Prometheus base URL without embedding
credentials.

Initial alert thresholds (Pleiades only):

- Full container memory PSI: warning above 0.5% for 10 minutes, critical
  above 2% for 5 minutes. Both some and full PSI are recorded for diagnosis.
- Hard-limit encounters: more than 10 events/second for 10 minutes.
- Socket throttling: more than 1 event/second for 10 minutes.
- Unreclaimable slab: above 512 MiB for 30 minutes; investigate, not proof
  of a leak. Reclaimable slab is recorded without an independent alert.
- Container OOM: any new cAdvisor OOM event in the last 10 minutes.
- Host swap traffic: combined swap-in/out above 1 MiB/s (4 KiB pages)
  with host memory PSI some above 0.5%, sustained for 15 minutes.
  Swap occupancy alone does not alert.

All rates use five-minute windows except OOM detection. Limit and socket
events are indicators of possible contention, not counts of unique
failures. The warning thresholds are starting points, to be tuned using
production telemetry rather than a single snapshot. Critical PSI
notifications inhibit the matching warning; existing Discord routing
is retained.

### Rollback and acceptance gates

Rollback requires a coordinated source revert of the collector, Alloy
pipeline and Prometheus selectors. Reenabling an old timer alone cannot
restore telemetry while the new Alloy configuration drops its output.
Keep the healthy replacement running until the rollback configuration is
reviewed and ready. Do not remove the metrics volume or disable alerts as a
shortcut.

CI exercises the real collector image against synthetic cgroups with a
fresh Docker volume, its unprivileged user, the production Alloy textfile
and relabel pipeline, preserved optional inventory and container recreation.
Unit tests cover failed collection, stale health, graceful shutdown and
refusal to retire unknown files. Prometheus rule tests ensure a legacy
timestamp cannot mask a missing replacement. These checks do not replace
verification of Pleiades cgroup visibility, complete live container coverage,
Komodo deployment, host reboot behavior or the explicitly applied migration.

## Alerts and rollout

Alertmanager already sends warning and critical alerts and their resolved
notifications to the existing Discord receiver. The independent heartbeat
continues to use its original offsite receiver, and NAS forecast cadence is
unchanged. No secret or destination is changed.

Deploy the updated OAuth2 Proxy, Atuin, Grafana/Prometheus and Alloy
configuration before judging new targets. Check configuration and reload
Prometheus (or recreate it through the deployment system):

```sh
docker exec prometheus promtool check config /etc/prometheus/prometheus.yml
docker exec alertmanager amtool check-config /etc/alertmanager/alertmanager.yml
docker exec alloy alloy validate /etc/alloy/config.alloy
docker kill --signal=HUP prometheus
```

Komodo tracks the Alloy, Alertmanager and Prometheus configuration files in
`komodo/resources.toml` and restarts the affected services on changes once the
resource sync is applied. For manual updates, validate all three configurations
above before signaling the processes:

```sh
docker kill --signal=HUP alloy
docker kill --signal=HUP alertmanager
docker kill --signal=HUP prometheus
```

The Pleiades Alloy reload is essential: a bind mount update alone does not
activate a new Alloy graph. Offsite Alloy uses host-local configuration files
and is not changed by this Komodo tracking. Query these in Prometheus:

- `up == 0` — failed direct or Alloy scrapes.
- `up{job=~"atuin|grafana|oauth2_proxy|recyclarr"}` — new or corrected jobs.
- `count(up{job="integrations/tcp_probe"})` — expect 37.
- `probe_success{job="integrations/tcp_probe"} == 0` — unavailable listeners.
- `probe_success{job="integrations/gluetun_health"}` — VPN health HTTP probe; expect 1.
- `up{job="integrations/gluetun_health"}` — expect 1.
- `redis_up{job="integrations/redis"}` — backend status for both Redis instances.
- `ALERTS{alertstate="firing"}` — active alerts.

Use the existing offsite heartbeat and a controlled temporary test alert
to confirm Discord delivery after rollout. Do not stop a production service
just to test alerts. Live check results, existing Kuma notification settings,
metric cardinality and optional credentials are deployment-specific.

## Correlated alerts and Gluetun

Complete loss of TCP scrape status for 15 minutes (plus 2-minute hold), or
all current TCP exporter scrapes failing for 2 minutes, triggers one
critical pipeline alert. Per-service missing/scrape-failed alerts require
at least one current healthy TCP exporter scrape. This does not suppress
ordinary service connection failures when the exporter is healthy.

Gluetun exposes its read-only HTTP health server on port 9999 on its
existing LAN address. It does not expose its control API or add a public
route. The existing LAN qBittorrent and Mousehole listener ports remain
allowed; VPN input and kill-switch configuration are unchanged.
Recreating Gluetun can interrupt downloads. Redeploy the download stack
including its namespace-sharing qBittorrent and Mousehole containers
and verify their health and VPN connectivity after the rollout.

For additional authenticated exporters, see
[optional exporter setup](OPTIONAL_EXPORTERS.md). No credentials or extra
exporter containers are required for the default deployment.
