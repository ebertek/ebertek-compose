# December 8, 2026 FastCGI outage

## Impact and recovery

At approximately 13:45 UTC, WordPress and MariaDB were recreated on
hc.ebi.nu. WordPress moved to a different Docker bridge address and MariaDB
took the previous one. Nginx had resolved the WordPress name once when it
loaded its configuration. It continued to send FastCGI requests to the old
address and received connection refusals. Nginx's TLS port check and
WordPress's configuration syntax check both stayed healthy during the
outage. At 13:57:50 UTC, service recovered after the upstream was configured
to re-resolve through Docker DNS and Nginx was gracefully reloaded.

The emergency fix was applied to the legacy Nginx directory. Production
incident inspection found that the overlapping, individual bind for
default.conf was absent from the container's mount namespace after an atomic
replacement. Docker inspect still listed the configured bind. Runtime
mountinfo, file checksums and inodes showed that Nginx read the legacy copy.

## What initiated the change

- The [source WordPress image digest change](https://github.com/ebertek/ebertek-compose/commit/56386578402dbbe5cdb77057a021d539ba056047)
  was merged at 05:33:22 UTC. The [13:44:59 UTC sync run](https://github.com/ebertek/ygg-compose/actions/runs/48073533485)
  produced deployment revision [b510c42](https://github.com/ebertek/ygg-compose/commit/b510c4226ebc043a068c989c1ec157a6266b1ec8)
  at 13:45:13 UTC. The new WordPress digest was the only tntphoto change in
  that revision. The saved Komodo inventory at 14:41 UTC reports b510c42 as
  the deployed and latest revision for tntphoto on hc.ebi.nu.
- The [GitOps procedure](../komodo/resources.toml) includes tntphoto in
  its changed-stack deploy stage. The revision contains no MariaDB change.
  The Komodo execution record and the host's Docker events are still needed
  to identify the caller, exact Compose command and reason MariaDB was also
  recreated. Review the procedure and tntphoto update history around
  13:44–13:47 UTC. Correlate the deploy command with the container create
  events, image IDs and Compose config hashes.

The stack definition selects the Compose run directory. Review the active
Komodo configuration for any additional tracked files and wrapper arguments.
A config-only Git change can update files under a directory bind without
reloading Nginx. Use the approved validation and graceful reload procedure
for later config-only changes.

## Corrective changes

- Nginx resolves the FastCGI upstream via Docker's embedded DNS with a
  10-second validity and a 5-second resolver timeout. The shared upstream
  zone lets Nginx follow address changes without reloading. DNS recovery can
  still take time while PHP-FPM or Docker DNS is unavailable.
- The Git-managed conf.d and snippets directories are each mounted
  read-only. The main config, MIME types and FastCGI parameters retain
  their read-only file mounts. The include set is nginx.conf, mime.types,
  fastcgi_params, conf.d/default.conf, conf.d/ygg-watchdog.conf, and the
  dotfile and PHP-FPM snippets. The cutover adds conf.d/fpm-healthcheck.conf.
  This covers the files reported by the incident's nginx -T. Certificates,
  ACME data, WordPress, YOURLS, and other application mounts keep their
  existing paths. Keep the legacy directory and backups available for recovery.
- Nginx checks a native PHP-FPM ping through the same upstream used by the
  sites. The listener binds to 127.0.0.1:18081 inside Nginx and is absent from
  Compose port mappings. Site virtual hosts return 404 for the ping path.
  The pinned WordPress image supplies the pool setting and performs its own
  local FastCGI check. Both probes use a 30-second interval, three retries
  and a 60-second startup grace period.
  MariaDB keeps its connection and InnoDB initialization check.
- Access logs use the configured server name, HTTP status, byte count and
  upstream address, status and timing. Raw HTTP warnings and errors,
  including upstream connection and FastCGI diagnostics, go to the
  `/run/nginx-private/http-error.log` file inside the container. Only root
  and the Nginx worker account can access the active log. The Docker stdout
  and stderr stream collected by Alloy carries structured
  access outcomes and process-level messages. It excludes the private
  request error file. Watchdog access and error logging stay disabled.
  The private file uses a 16 MiB tmpfs and is cleared by container restart.
  Read it locally while investigating an incident and redact request data
  from any excerpt shared with others. Treat upstream addresses as internal
  operational data.
- Renovate continues opening WordPress image updates with immutable pins.
  These PRs require review because merging source changes can dispatch
  GitOps and lead to a deployment.

## Verified production rollout

The operator verified deployment revision
[189f0ab](https://github.com/ebertek/ygg-compose/commit/189f0ab871ec2b3b91bbe2e57a2df1ce4940c268)
on hc.ebi.nu. WordPress runs digest
`sha256:1dc18312993e7ed3ef0bf4903652120bdeae808b5a9339b638a5cb082bf34fa1`.
All six containers were healthy and both functional probes passed. Nginx
used dynamic Docker DNS and the Git-managed read-only configuration
directories. The overlapping legacy mount was gone. The private error log
and its 16 MiB tmpfs were operational. During the WordPress image update,
Nginx was not recreated and MariaDB and the watchdog kept their container IDs.

## Private error-log maintenance

The Nginx entrypoint starts a maintenance loop in the container. It checks
every five seconds and rotates the active file at 2 MiB. It renames the
active file on the same filesystem and signals the verified Nginx master
with USR1 so workers reopen their file descriptors without a reload. The
active path can appear while a worker still holds the old inode. Maintenance
checks the master's descriptors first, then consults the worker descriptors
as the Nginx worker UID using the container's existing permissions. It keeps
the `.pending` file named until every inspected process has the active log
open and has released the old inode. An inaccessible or stalled worker keeps
the rotation pending and triggers another reopen attempt. Pressure eviction
only removes confirmed archives, oldest first, at 75% tmpfs utilization.
The two newest closed archives are root-only. The 16 MiB mount is the hard
capacity. A burst can fill the active log between polls and lose diagnostics.
The active and archived logs are cleared on container restart.

Docker logs receive an `nginx_private_log_usage` JSON event once a minute,
on rotation state changes and on warnings. It reports used bytes, capacity,
utilization before and after archive eviction, and how many archives were
removed. The `reopen_pending` field remains set while a reopen is
unconfirmed. Repeated warnings warrant local inspection of the Nginx master,
workers and private directory. The private
error content stays inside Nginx's filesystem.

In Loki, inspect utilization using the Docker collector labels and the
event field. Add `| level="warn"` to focus on pressure and maintenance
failures. A repeating event also confirms the maintenance loop is running.

```logql
{job="integrations/docker",namespace="tntphoto",service_name="nginx"}
  | json
  | event="nginx_private_log_usage"
```

### Alerting

The Grafana rules query Loki using the Docker collector labels above. The
existing Alloy service on hc forwards Docker telemetry to central Loki.
An alert-specific Loki datasource UID leaves Grafana's existing default
Loki datasource intact. Each rule selects the same internal Alertmanager
contact point, and Alertmanager uses its existing infrastructure Discord
receiver. The rules aggregate the container streams before evaluation and
do not modify Grafana's default notification policies.

| Condition          | Threshold                                                                              |
| ------------------ | -------------------------------------------------------------------------------------- |
| Missing heartbeat  | No maintenance event in five minutes for two consecutive minutes                       |
| Sustained pressure | At least 75% after eviction across the two-minute sample window for five minutes       |
| Repeated errors    | At least three rotation, eviction or measurement errors in five minutes for one minute |
| Persistent reopen  | Pending on all observed samples in the two-minute window for three minutes             |

Verify the heartbeat query returns fresh events from hc before enabling
the Grafana rule group. When applying the changes separately, start Nginx
maintenance first and then apply the Grafana service update. For a live
notification check, use one approved test alert through the existing
routing with a synthetic summary. The isolated CI test uses an Alertmanager
receiver that discards notifications and exercises forwarding without a
Discord webhook.

## Approved rollout and verification

- Run `python3 tntphoto/tests/fastcgi_recovery.py` on a Docker host with the
  test subnet 172.31.246.0/24 available. The integration uses the published
  digest in Compose, synthetic application data, temporary certificates
  and loopback-published ports in a disposable project. It checks both
  health probes without the compatibility mount, the configured vhosts,
  YOURLS loader, ACME handling, watchdog restrictions and Nginx recovery
  after WordPress moves to a different IP. It also checks Nginx worker
  logging after repeated rotations, archive permissions and eviction, and
  the sanitized utilization records.
- Treat approval to merge the Compose change as a deployment decision
  when GitOps is active. Verify the merged checkout drops the compatibility
  file and bind and retains the exact approved WordPress digest. For this
  cleanup, target WordPress only when existing dependencies can be reused.
  Record container IDs before and after to confirm Nginx, MariaDB and the
  watchdog have been retained. Roll out private log maintenance separately
  with an approved Nginx-only recreation to apply its entrypoint bind.
  Verify the Nginx probe and utilization heartbeat after that rollout.
- On hc.ebi.nu, check `docker exec nginx nginx -t`, confirm the loaded
  include set with `docker exec nginx nginx -T 2>&1 | grep '^# configuration file '`,
  and compare the files in the running mount namespace against the approved
  checkout. Confirm only the existing 80/443 publications and that
  18081 is bound to container loopback. Check the probe with
  `docker exec nginx wget -q -O - http://127.0.0.1:18081/_fpm_ping`
  and confirm the exact body is pong.
- Verify HTTPS and expected content on tnt.photo, ebertek.com and
  linda-ebert.com with and without www, and on luxy.ebertek.com. Verify a
  known YOURLS short link at x.tnt.photo against its expected redirect.
  Confirm HTTP ACME handling against an existing challenge if available
  and check public ping paths remain inaccessible. For the watchdog,
  use the approved monitoring check and confirm its UI remains
  unavailable on the public vhost. Keep real ping IDs out of logs and
  command output. The lindi-david.se aliases appear in the Compose
  network declaration without a corresponding Nginx virtual host in this
  stack. Verify their intended routing separately.

## Rollback and limits

Keep the verified deployment revision and approved image digests available.
To roll back the bind cleanup alone, restore the former pool file and
read-only bind from the verified deployment revision and keep the current
image digest. To roll back to the older image that lacks native ping
configuration, restore that file and bind in the same source revision as
the older digest. Validate the assembled Compose configuration and redeploy
WordPress only through the approved Komodo path. Confirm Nginx receives
pong, check WordPress Docker health and run a site smoke test. Verify the
local FastCGI probe when the restored image includes it. Check the Nginx,
MariaDB and watchdog container IDs.

Before rolling back maintenance, pause the four Grafana rules via their
provisioning file to suppress expected missing heartbeats. For a permanent
rollback, provision `deleteRules` for the four UIDs, verify they are gone,
then remove the dedicated contact point and datasource before dropping the
alerting bind. Grafana persists provisioned rules after a file is removed.

Remove the Nginx entrypoint script and its bind together. Retain the
Git-managed dynamic upstream, read-only directories, 16 MiB tmpfs, and
private error log. Validate with nginx -t
and apply the approved Nginx-only rollback through Komodo. Keep the
legacy configuration, certificates and data backups available for recovery.

The probes check FastCGI availability and do not exercise WordPress database
queries, real YOURLS links, active ACME renewals, or watchdog persistence.
A single backend can return errors while it is away. Docker health status
reports failure but does not by itself restart a running container.
