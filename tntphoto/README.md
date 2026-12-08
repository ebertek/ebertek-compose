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
  The current WordPress digest gets the pool setting through the temporary
  read-only bind. The replacement WordPress image adds its own local FastCGI
  health check. Update its pinned digest and remove the temporary mount and
  file together after verifying the published image. Both new probes use a
  30-second interval, three retries and a 60-second startup grace period.
  MariaDB keeps its connection and InnoDB initialization check.
- Access logs use the configured server name, HTTP status, byte count and
  upstream address, status and timing. Raw HTTP warnings and errors,
  including upstream connection and FastCGI diagnostics, go to the
  root-only `/run/nginx-private/http-error.log` file inside the container.
  The Docker stdout and stderr stream collected by Alloy carries structured
  access outcomes and process-level messages. It excludes the private
  request error file. Watchdog access and error logging stay disabled.
  The private file uses a 16 MiB tmpfs and is cleared by container restart.
  Read it locally while investigating an incident and redact request data
  from any excerpt shared with others. Treat upstream addresses as internal
  operational data.
- Renovate continues opening WordPress image updates with immutable pins.
  These PRs require review because merging source changes can dispatch
  GitOps and lead to a deployment.

The merged repository's sync script was exercised in a disposable checkout
using synthetic environment overrides. It copied both configuration
directories and the compatibility pool file byte-for-byte, and removed the
old watchdog source. The private overlay directory listing only contained
environment files for tntphoto.

## Approved rollout and verification

- Confirm the WordPress image smoke test and the tntphoto job in Lint pass.
  Run the isolated regression with `python3 tntphoto/tests/fastcgi_recovery.py` on
  a Docker host with the test subnet 172.31.246.0/24 available. The test
  uses synthetic data, temporary certificates, loopback-published test
  ports and a separate Compose project. It checks every configured vhost,
  ACME serving, YOURLS loader routing, watchdog restrictions, the read-only
  mount topology, and recovery after a real PHP-FPM replacement. CI then
  builds the pinned WordPress PR source locally, adopts it without the pool
  bind, and rolls back to the original digest with the bind restored. It
  checks WordPress and Nginx health across both changes.
- Obtain approval for the Compose merge and deployment together if the
  active GitOps procedure runs on push. If deploying selectively, first
  verify that the merged GitOps revision contains the new upstream, both
  directories, and the WordPress pool file. Use the Komodo stack for
  tntphoto on hc.ebi.nu. Coordinate WordPress first for the pool setting,
  then Nginx for the new mounts. Select a service-only redeploy where
  dependencies are already running and review the command for forced
  recreation. The cutover requires recreating Nginx once for the new mounts.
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
- After the transitional deployment passes live checks, approve the
  WordPress image PR separately. Verify its published digest against the
  approved source and test the exact digest in isolation. Approve a
  downstream Compose change that adopts the digest and removes the
  compatibility pool bind, file and temporary CI candidate build steps.
  Compare MariaDB and Nginx container IDs before and after the
  WordPress-only update, and verify both health probes and live site checks.

## Rollback and limits

Keep the previous Compose revision, current image digest, validated emergency
Nginx configuration and all data mounts available. Roll back the WordPress
image with an approved source change to the prior digest and restore the
temporary pool bind in the same revision if it has been removed. For Nginx,
prepare an approved source rollback that retains the working dynamic
upstream, validate it with nginx -t and deploy through Komodo. If the mount
layout must be reverted, confirm both the Git-managed file and retained
legacy copy contain the dynamic resolver before recreating Nginx. Use the
running mount namespace and loaded-file checks after rollback. Preserve data
and certificates throughout.

The probes check FastCGI availability and do not exercise WordPress database
queries, real YOURLS links, active ACME renewals, or watchdog persistence.
A single backend can return errors while it is away. Docker health status
reports failure but does not by itself restart a running container.
