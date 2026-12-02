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

The optional authenticated monitoring project uses a separate restricted
Alloy collector, embedded database exporters and loopback-only ARR/MQTT
exporters. The primary Alloy reads an optional host textfile inventory for independent
missing-telemetry alerts, without requiring any new bind mount. Follow the
[authenticated exporter rollout](OPTIONAL_EXPORTERS.md) to prepare local
credentials and activate groups incrementally.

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
