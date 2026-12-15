# Home Assistant configuration reconciliation

Keep the public repository generic. Add the household bundle to the private
override repository and follow the existing source merge. A bundle has
`allowlist.json` and an exact `files/` tree with ordinary 100644 Git blobs.
Fixture/checker files sit outside that tree. The merged repository is a read-only
input to this utility. The writable live directory remains the GUI's working
configuration. Compose and Komodo stack redeployments never call this tool.

## Operator workflow

Run on the Home Assistant Docker host using its local Docker engine. Use a
private state directory outside both trees and a reviewed immutable merge
revision. The operator must be able to read and preserve file ownership. The
live path must be the container's writable `/config` bind mount.

```bash
bundle=/path/to/merged/ygg-hass/ha-config
live=/path/to/live/home-assistant
state=/path/to/private/reconciliation-state
rev=REVIEWED_MERGED_COMMIT
tool=(python3 Scripts/home-assistant/ha_config.py --source "$bundle" --ref "$rev" --live "$live" --state "$state")
"${tool[@]}" status
"${tool[@]}" validate
"${tool[@]}" plan
```

Validation runs the secret scan, fixture preparation, `check_config`, editor
checks and project regressions. It reads all fixtures and checkers from the
reviewed Git revision and runs the Home Assistant checks in the installed
image with networking disabled. Any explicit fixture or checker arguments
must match the committed bytes. The disposable container gets private,
read-only snapshots of installed `custom_components` and `deps` directories
when present. Links to files and directories within the same dependency mount
are preserved, including Spook's absolute `/config/custom_components/` links.
Keep runtime registries, databases, logs, credentials and Docker
sockets out of the rehearsal. Gitleaks must be on PATH or supplied with
`--scanner`. A failed run clears the prior receipt. Revalidate after a revision,
container or dependency change.

Status classifies unchanged, source-only, live-only, concurrent, equal
independent changes, missing files, unbased files, and unexpected files in the
source bundle. Unmanaged live paths are outside comparison scope. The first
baseline requires byte-identical copies. An initial no-copy `apply` followed
by `finalize` explicitly adopts that validated revision. Normal apply requires the same
allowlist as the adopted baseline. For a reviewed additive migration, pass
`--allow-additions` to both `plan` and `apply`. Review the listed additions
and approval fingerprint together. The tool accepts missing paths and
byte-identical live copies for added entries. Conflicting paths, removals and
missing previously managed files still require review. The transaction records
which files were absent. Rollback removes only files installed by that
transaction and leaves any newly created directories in place.

For a GUI-only change, use `export --dry-run` then `export --output` with a
fresh path directly under private state. Export runs Gitleaks and writes only the allowlisted
bytes. Review the export against the deployed baseline, check known secret
values locally, copy the approved files into a private source branch, and open
a PR. No export command commits, pushes or writes to a merged checkout.
Use `diff --output "$state/review-N"` for divergent changes. It creates private
three-way comparison material against the deployed baseline, including
conflicts. Even a clean auto-merge is just a review candidate. Keep the primary
GUI files byte-preserving and free of unsupported YAML tags.

Plan reports the target, file changes and whether the container must be
stopped. After separate approval, run `apply --approval FINGERPRINT` using the
same revision, container, mount and state. Use `--dry-run` to recompute the
plan. A zero-copy adoption can run while Home Assistant is running.

For changes that write files, review active automations, scripts, appliance
cycles and backups before the approved maintenance window. Stop the Home
Assistant container and keep host-side editors and other config writers
quiescent. The tool checks the original mount and stopped container before
replacements and preserves file ownership and mode. After a successful copy,
start the same container with separate authorization. Run the existing
maintenance and editor checks and confirm relevant runtime behavior before
recording the baseline with `finalize --approval FINGERPRINT`.

The tool records a private backup and transaction before copying. After a
failed or interrupted copy, keep Home Assistant stopped and run
`rollback --approval FINGERPRINT` against the original container and mount.
Rollback accepts only files matching the pre-copy or approved bytes. If an
unrelated edit or target change intervenes, use the backup for manual
reconciliation. Validate the restored files before starting Home Assistant.
Older receipts require revalidation. A baseline created by earlier tooling
must be reconciled with the verified live target before reuse.

## Phase 5 maintenance

On Pleiades, run the versioned maintenance runner against the installed
Home Assistant image, baselines and report directory.

```bash
python3 /home/docker/ygg-compose/Scripts/home-assistant/maintenance/run.py
```

The runner reads the editor and project regression checks directly from
the private bundle at the adopted reconciliation commit. Publishing a
newer bundle or editing a host copy does not change those checks. If the
normal deployment checkout does not have the adopted commit, pass
`--source /path/to/verified-ygg-compose/ygg-hass/ha-config` with a checkout
that contains it. The runner stops if it cannot load the adopted checks.
It uses the separate host `maintenance/inspect-config.py` for runtime
reference inspection.

For an existing host with a standalone `maintenance/run.py`, archive that
file and the old `maintenance/check-local-patches.py` in private backup
storage. Point the old `maintenance/run.py` entry point at the versioned
runner with a symlink after the new runner is published. Keep the report
directory, inspection script and both baseline files in place. Future
editor and regression updates come from the adopted Git revision and
require no checker copies on the host.

The runner reads the adopted reconciliation baseline for managed files and
the local `maintenance/approved-baseline.json` for the wider configuration
scope. A GUI edit appears as drift until it is reconciled. The
`--record-approved-baseline` option records only the wider scope and refuses
to advance it while managed drift exists. The runner uses existing local sudo
access to obtain fingerprints from the private reconciliation state.

The checkers, state, and reports are under `/volume2/docker/hass/modernization`
on Pleiades. Keep baselines, reports, and any optional API token file on the
host. The CI drift tests use synthetic files and simulated Docker responses.

### Custom component inventory and recovery

The maintenance runner reads `components/inventory.json` from the generated
bundle's committed `HEAD`. With this inventory present, component files have
their own drift report. Other GUI and configuration checks keep the existing
baseline. Without an inventory the runner keeps its broader file comparison.

- Repository-managed component paths and hashes come from the adopted
  reconciliation baseline. The inventory adds an exact permissions check.
  An extra file, missing path or ownership conflict fails maintenance.
- Community packages use installed Marketplace or legacy HACS records.
  Catalog availability alone does not establish ownership. A new release
  recorded by the same installed repository with a matching manifest is
  reported as a lifecycle update. Capture its verified bytes and backup
  before adopting it into the recovery inventory. A same-release byte change,
  unknown repository, inconsistent version or new installation needs review.
- Individually approved unmanaged files and packages retain their fingerprints.
  Approved linked integrations must retain their targets. The scanner follows
  no integration symlink outside the custom component root and omits Python
  bytecode caches.

The wider-baseline recording option cannot adopt an unexplained component
change. Update the private inventory through source review. The scanner reads
files and store metadata without executing integration code or contacting the
package service. Run it against a restricted, isolated restore before
re-enrolling a replacement host:

```bash
sudo python3 -B Scripts/home-assistant/maintenance/components.py \
  /path/to/isolated-ha-config --verify-inventory /path/to/pinned/inventory.json
```

Recover the exact code, file permissions, Marketplace or HACS storage and
the associated HA registry from the same verified backup. Keep the whole
application backup for credentials, databases, and other state. A managed
component still follows the separate repository reconciliation workflow.
Avoid using an update or a fresh installation to validate an existing backup.

## Komodo

Use separate opt-in actions for status, export, isolated validation, plan and
the existing maintenance runner. Return statuses and path counts only. Keep
staging, diagnostics and backup data on the host. A future apply or rollback
action needs a distinct approval fingerprint, restricted roles, caller and
revision auditing, and the same deployment preflight. There is no hook from
routine source sync, stack deployment or a resource sync. Do not put an apply
or rollback action on a schedule.

## Managed custom integrations

Use the same exact `files/` allowlist for a private, source-owned custom
integration. The supported paths are `custom_components/<domain>/manifest.json`
and explicitly named top-level `.py` modules within that domain. A matching
versioned manifest and `__init__.py` are required. Git supplies immutable
100644 blobs and the validator binds content hashes to the revision, installed
image, dependency snapshot and exact target. Version code independently of its
Home Assistant activation configuration. Do not have a package manager and this
tool both write the same integration paths.

The disconnected validator overlays candidate code on the copied installed
`custom_components` directory and excludes any explicitly obsolete managed
paths from that copy. Other installed integrations remain available to the
configuration check. No validation mount points into the live directory.
The private bundle can exercise its dormant integration with an installed-image
fixture before separately approving an activation configuration change.

- **Install:** use the usual `--allow-additions` approval sequence for the
  exact paths. With no adopted baseline, this flag may also restore missing
  component code from Git if the other managed live files already match their
  reviewed revision. An existing, differing file is a conflict.
- **Inspect and repair:** a repeated plan against the same adopted revision
  and identical files reports `NOOP`. If expected component files are missing,
  revalidate and use `--repair-missing-components` for the reviewed plan and
  apply. The selected file must match its adopted bytes. A file changed in
  place, a mixed repair and upgrade of that same path, or a non-regular path
  requires review. The option never overwrites a locally edited component.
- **Upgrade or roll back:** validate the selected immutable candidate, stop HA
  during the approved file transaction, then start separately and verify.
  Roll back only against the recorded transaction fingerprint and target. The
  backups and journal preserve existing bytes and their absence. HA runtime
  state remains backed up and restored separately. A rollback of source code
  does not migrate or replace runtime state.
- **Retire:** approve deactivation and verify the component is no longer loaded
  before approving removal of its exact obsolete allowlist paths. To retire an
  owned file, remove it from both the source tree and allowlist, validate, and
  use `--allow-component-removals` for plan and apply. The source change alone
  does not remove live files. The tool removes only formerly adopted component
  paths that still match the old bytes, preserves absent files and unrelated
  code, and does not prune directories. Rollback restores the prior manifest,
  module bytes and baseline as appropriate.
- **Replacement host:** restore the encrypted application data and HA backup
  as appropriate, including its registry, secrets and private `.storage`
  checkpoints. Recover the reviewed merged Git revision and verify the HA
  image. Archive the old mount-bound reconciliation state in private recovery
  evidence. Adopt the verified replacement target with a separate private
  state directory and approved additions where managed code is absent. A
  stale checkpoint never becomes a fresh sample. Do not use the former host's
  device/inode binding as authorization to write the replacement.
