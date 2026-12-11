# Recovery of Pleiades and hc

## Required outcome

After complete loss of either host's local disks, recover its services,
application data, configuration, identities, and operational jobs with very few
operator interactions. The initial scope is `pleiades.ygg.nu` and `hc.ebi.nu`.
Recovery must also be possible when both hosts and Komodo are unavailable.

The intended operator workflow is to install a supported base operating system,
supply the host identity and independent recovery credentials, and start one
repeatable recovery procedure. A service-specific command remembered from an old
chat is a missing deployment dependency.

**This is the acceptance contract, not a claim that complete recovery is already
implemented or verified.** The current tools collect an inventory and audit its
coverage. They do not restore a host, provision all host prerequisites, or create
application backups. Those implementation and live-acceptance gates remain open
until backed by evidence.

## Source ownership

| Material                                                                                    | Authoritative location                                         |
| ------------------------------------------------------------------------------------------- | -------------------------------------------------------------- |
| Compose definitions, installers, recovery tools, templates and nonsecret host configuration | `ebertek/ebertek-compose`                                      |
| Credentials, private host configuration, runtime inventories and private recovery evidence  | `ebertek/ebertek-compose-secrets`                              |
| Merged inputs used for deployment                                                           | Generated `ebertek/ygg-compose`                                |
| Databases, uploads, media, persistent volumes and other mutable application state           | Versioned encrypted backups outside the failed host            |
| Bootstrap access and backup decryption capability                                           | A protected recovery kit available independently of both hosts |

The private repository is configuration source, not a substitute for consistent
database backups. A restore must not depend on fetching its only repository token
from an unavailable Keycloak or Komodo instance, or on obtaining its only backup
password from the disk being restored. Private keys and backup unlock material
need independent protected recovery copies; public code refers to their locations.

Include writable network shares in the destructive-deletion scenario. At least
one retained recovery copy must survive deletion propagated from a production
host, including through its mounted storage. Verify retention and deletion/pruning
protection independently; an encrypted mirror on a writable share is insufficient.

## Existing implementation to preserve

- [Komodo resources](../komodo/resources.toml) own stack assignments, operational
  schedules and GitOps deployment. Resource Sync, source synchronization and
  container deployment are separate operations.
- [Startup ordering](../Scripts/startup/32-ygg-compose.sh) separates core services
  from workloads needing NFS. Verify real NFS mounts before starting their writers.
- [Yggflare backup](../Scripts/backup/YGGFLARE.md) has its own archive, encrypted
  offsite copy and restoration checks. Preserve ownership and reconciliation state.
- [Komodo Core offsite backup](../Scripts/backup/komodo-core-offsite.sh) handles
  database archives. Its coverage must not be extended by assumption to Periphery
  configuration, keys or other directories.
- [Healthchecks snapshots](../Scripts/backup/healthchecks_snapshot.py) provide a
  separate SQLite recovery artifact. Preserve the configured encryption policy and
  historical decryption capability.
- [hc mirror](../Scripts/backup/hc-sync.sh) and
  [NAS mirror](../Scripts/backup/ygg-sync.sh) retain their current source/destination
  ownership. A mirror is not independent version history, and identical paths on
  different hosts do not contain the same data.

## Capture the actual host inventory

After this source revision is available on the host, run the appropriate command
from the merged checkout. The collector reads metadata; it does not stop workloads,
change configuration, or read container environments or command arguments.

Pleiades:

```bash
sudo python3 /home/docker/ygg-compose/Scripts/recovery/inventory.py \
  --host pleiades --output /root/ygg-recovery-inventory/pleiades.json
```

hc:

```bash
sudo python3 /root/ygg-compose/Scripts/recovery/inventory.py \
  --host hc --output /root/ygg-recovery-inventory/hc.json
```

The destination is a dedicated restricted directory. Reports are private, mode
`0600`, and their directory is mode `0700`. Standard output contains a bounded
summary. Keep reports in `recovery/inventory/` in the private source repository,
using a separate source checkout rather than editing the generated deployment
checkout. Do not upload a report to the public repository or a public CI artifact.

Reconcile all containers, including stopped workloads, with the intended recovery
scope. Record retired workloads explicitly instead of dropping unexplained data.
Inventory host units and their source paths as well as Compose services. A metadata
inventory does not copy their contents: approved private host configuration still
needs to be captured or represented by a reviewed provisioning recipe.

Docker volume metadata and configured tmpfs targets can overlap. Preserve both
declarations until the effective container filesystem is verified; a volume entry
alone does not establish that the application writes to it. Likewise, ambiguous
stacked mount-table entries and autofs placeholders do not establish the backing
storage identity or its health. These cases must remain explicit recovery blockers.

## Declare and check recovery coverage

Private host policies live at `recovery/hosts/pleiades.json` and
`recovery/hosts/hc.json` in `ebertek-compose-secrets`. Each exact observed bind source
and named volume needs an explicit classification:

| Classification | Required recovery information                                                                  |
| -------------- | ---------------------------------------------------------------------------------------------- |
| `backup`       | Consistency method, independent backup location, restore procedure and backup/restore evidence |
| `git`          | Authoritative repository, source path, immutable revision and materialization procedure        |
| `external`     | Verified backing mount identity and the independent storage recovery dependency                |
| `rebuildable`  | Explicit regeneration procedure                                                                |
| `host`         | Host provisioning recipe for a device, pseudo-filesystem or base-host resource                 |
| `unknown`      | A reason explaining what must still be established; always blocks readiness                    |

An application mounting a directory read-only does not make the directory
rebuildable. Named and anonymous Docker volumes require coverage just like bind
mounts. A broad parent-directory assertion must not silently classify an unknown
database as safely backed up.

Run the audit from the public source checkout, pointing at private input files:

```bash
python3 Scripts/recovery/coverage.py \
  --inventory /private/recovery/inventory/pleiades.json \
  --policy /private/recovery/hosts/pleiades.json \
  --output /private/recovery/reports/pleiades.json
```

`/private/recovery` in this example denotes the operator's restricted private
source/evidence directory; it is not a new required mount. Use the actual path.
Repeat for `hc`. The command does not print private paths or evidence contents in
its summary. Incomplete inventories, uncovered sources, missing bootstrap or
independent credentials, stale evidence, and unknown workloads block readiness.

Inventory/evidence freshness limits express the approved recovery policy. An
unset limit is incomplete policy; the audit does not invent an acceptable recovery
point age. A schema-valid policy is not proof that its referenced evidence exists
or that a restore has been independently witnessed. Review the evidence and retain
the corresponding private reports.

## Maintain production hosts

Use the [production maintenance entrypoint](MAINTENANCE.md) to compare an
enrolled host with its private production profile and explicitly reconcile
a reviewed plan. The isolated bootstrap and application-restoration gates
remain separate.

## Run the bootstrap

Use the [isolated bootstrap entrypoint](BOOTSTRAP.md) to plan, render and
install the source-owned host units from the reviewed private profiles.
The independent kit, approved replacement hardware and storage, and
validated recovery coverage remain required for the separately gated
control-plane start.

After restoring the operator's source checkouts and installing Codex on
Pleiades, run the [Codex user setup](../Scripts/codex/README.md) as the
operator. It restores the Codex defaults, global Ygg guidance, and MCP
client configuration.

## Recovery stages to implement and rehearse

- **Independent entry.** Obtain source, approved private configuration and backup
  access without either production host, production SSO or Komodo. Identify the
  target host, intended OS and source/image revisions.
- **Host provisioning.** Establish supported packages, users and stable UID/GID
  ownership, Docker/Compose, Periphery, storage, network interfaces, external
  Docker networks, mount dependencies, firewall/SSH policy and required devices.
  Reconcile replacement hardware instead of blindly replaying old NIC names.
- **Configuration and data recovery.** Restore private configuration and
  application-consistent recovery points. Preserve file ownership, permissions,
  symlinks, required ACLs and relevant platform attributes. Verify named-volume
  mappings and database/image compatibility before starting writers.
- **Control-plane recovery.** Recover Komodo's database, keys, configuration and
  agents. Prevent old schedules and external reconcilers from writing while the
  restored state is still under validation.
- **Service deployment.** Start prerequisites and databases in the defined order,
  then their consumers. Gate NFS workloads on verified mounts. Verify identity,
  proxy, DNS and application functionality before resuming automation.
- **Acceptance.** Compare against the pre-loss inventory, exercise application
  readback, verify monitoring and backups, and record recovery point age, elapsed
  time, any missing data and every manual intervention.

The recovery executor and host recipes must be developed against the captured
inventory. Do not implement destructive disk/network operations from guessed
values. An isolated rehearsal must prevent duplicate production addresses,
notifications, backup pruning, DNS/Cloudflare changes and competing reconcilers.

## Completion gates

- Every actual workload and data source is accounted for, including services
  outside Docker and services managed by another source repository.
- Every persistent database has a supported consistency and restoration method.
  Copying its live data directory alone does not establish that property.
- Backup retention preserves recovery points after accidental deletion; a sync job
  cannot satisfy that gate by itself.
- Repository access, backup passwords, decryption keys and required provider access
  survive loss of both hosts. Test this without reading originals on those hosts.
- Required host files and jobs are provisioned automatically. Necessary systemd
  units are installed by a host recipe, not by remembered manual commands.
- Recovery starts without Komodo and can recover Komodo itself.
- Repeating provisioning is safe, and an interrupted recovery can resume from
  verified stages without silently overwriting a different machine.
- A rehearsal proves application functionality and data recovery on each supported
  host platform. A passing source test or a started container is insufficient.

The [implementation backlog](IMPLEMENTATION.md) separates delivered tooling from
the remaining live inventory, backup, bootstrap and rehearsal work.
