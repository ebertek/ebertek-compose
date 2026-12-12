# Yggflare off-site backups

Pleiades keeps its normal local archive schedule and retention. The separate
Komodo action copies the latest complete archive to a dedicated encrypted Restic
repository. It uses the existing Storage Box SFTP transport and pinned SSH
host keys. Restic runs on the host. The application container needs no off-site
credential.

## Schedule and verification

The `Back up Yggflare offsite` action runs daily at 06:15 UTC, 15 minutes
after `Rotate Server Keys` at 06:00 UTC. Keep these schedules separate:
key rotation can briefly interrupt the Periphery connection. A terminal
dispatch during that gap can fail before the backup script starts. This leaves
the script's previous attempt evidence in place; check Komodo's action history too.

After merging a schedule change, review and apply the
`ebertek-compose-resources` Resource Sync. Verify the imported action schedule
and its next scheduled run; a source commit alone does not establish either.
Read the saved backup evidence with:

```bash
docker exec yggflare yggflare backup status --json
```

A completed off-site run reports `off_site.attempt.status: succeeded` at stage
`complete`, `off_site.verified.status: succeeded` at stage `restore`, and
`off_site.fresh: true`. Freshness uses the source archive timestamp, with a
36-hour limit. The top-level `restore_verified` and `restore_checked_at` fields
track a separate local restore check and can remain `null` after a successful
off-site restore. Confirm the stale-backup alert resolves after Prometheus
scrapes and evaluates the new evidence.

## Prerequisites and recovery

- Confirm the dedicated `restic/yggflare` destination is unused before
  initializing it, or confirm the expected existing repository ID. Retrieve
  the dedicated password from the private GitOps repository. Install it
  root-owned with mode 0400 or 0600 at
  `/root/.config/restic/yggflare-offsite/password`.
- Read the dedicated repository's ID with `restic cat config` over the
  existing pinned transport. Store the 64-character ID at
  `/root/.config/restic/yggflare-offsite/repository-id` as a root-owned
  private file. The action checks this ID before any work and never initializes
  a repository.
- Synchronize the reviewed Komodo action and check its first scheduled run.
  It verifies the source archive, confirms the file stayed stable, retrieves
  an independent copy by snapshot ID, compares SHA-256 and rehearses restoration
  in private scratch storage. It retains 14 daily, eight weekly and six
  monthly snapshots using the dedicated `yggflare` tag.
- For disaster recovery, use a protected isolated host with the private
  credentials. List the dedicated repository's snapshots, select a recovery
  point, and retrieve only its archive. Verify the archive and run a restore
  rehearsal before moving any data to application paths. Bring up the application
  with writes disabled and compare restored ownership and pending journals to
  the live services before resuming reconciliation.

The action reports a bounded failure stage to Komodo. Its root-owned evidence
files under `/var/lib/yggflare-offsite` report the latest attempt and the last
successful independent verification. Pausing the scheduled action leaves the
dedicated encrypted snapshots intact for recovery.
