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

## Komodo

Use separate opt-in actions for status, export, isolated validation, plan and
the existing maintenance runner. Return statuses and path counts only. Keep
staging, diagnostics and backup data on the host. A future apply or rollback
action needs a distinct approval fingerprint, restricted roles, caller and
revision auditing, and the same deployment preflight. There is no hook from
routine source sync, stack deployment or a resource sync. Do not put an apply
or rollback action on a schedule.
