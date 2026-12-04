# Home Assistant configuration reconciliation

Keep the public repository generic. Add the household bundle to the private
override repository and follow the existing source merge. A bundle has
`allowlist.json` and an exact `files/` tree with ordinary 100644 Git blobs.
Fixture/checker files sit outside that tree. The merged repository is a read-only
input to this utility. The writable live directory remains the GUI's working
configuration. Compose and Komodo stack redeployments never call this tool.

## Operator workflow

Use a private state directory outside both trees and a reviewed immutable merge
revision. Set the following arguments for the local project. The installed
operator must be able to read and preserve ownership of all allowlisted files.

```bash
bundle=/path/to/merged/ygg-hass/ha-config
live=/path/to/live/home-assistant
state=/path/to/private/reconciliation-state
rev=REVIEWED_MERGED_COMMIT
tool=(python3 Scripts/home-assistant/ha_config.py --source "$bundle" --ref "$rev" --live "$live" --state "$state")
"${tool[@]}" status
"${tool[@]}" validate --editor "$bundle/validation/check-editor-compatibility.py" \
  --fixture-secrets "$bundle/validation/secrets.fixture.yaml" \
  --prepare-fixtures "$bundle/validation/prepare-fixtures.py" \
  --fixture-dirs "$bundle/validation/directories.json" \
  --dependency "$live/custom_components"
"${tool[@]}" plan
```

Validation uses the exact local image ID of the installed container and
the project’s existing editor checker in a network-disconnected disposable
container. Gitleaks must be on PATH or supplied with `--scanner`. For
project-specific fixtures use the documented private paths. Do not mount live
registry data, databases, log directories, actual credentials or Docker
sockets. The validator accepts only explicit read-only custom dependency
mounts. Re-run after the production image or source changes.

Status classifies unchanged, source-only, live-only, concurrent, equal
independent changes, missing files, unbased files, and unexpected files in the
source bundle. Unmanaged live paths are outside comparison scope. The first
baseline requires byte-identical copies. An initial no-copy `apply` followed
by `finalize` explicitly adopts that validated revision. The tool refuses
file additions and removals during normal apply. Reconcile allowlist changes
through a separately reviewed migration. Change new files and credentials
through the appropriate owner workflow.

For a GUI-only change, use `export --dry-run` then `export --output` with a
fresh path directly under private state. Export runs Gitleaks and writes only the allowlisted
bytes. Review the export against the deployed baseline, check known secret
values locally, copy the approved files into a private source branch, and open
a PR. No export command commits, pushes or writes to a merged checkout.
Use `diff --output "$state/review-N"` for divergent changes. It creates private
three-way comparison material against the deployed baseline, including
conflicts. Even a clean auto-merge is just a review candidate. Keep the primary
GUI files byte-preserving and free of unsupported YAML tags.

Plan is read-only. After separate approval, run `apply --approval FINGERPRINT`
using the same source revision, image and state. Use `--dry-run` to print the
recomputed plan without copying. A changed input invalidates the fingerprint.
Close GUI editors during the copy. The tool serializes its own invocations and
rechecks each live file immediately before replacement. The GUI is a separate
writer and does not participate in this lock. The copy preserves file mode and
ownership and does not reload or restart Home Assistant.

Secure backups are timestamped in the private state directory. After copying,
run the existing project maintenance runner and editor check. Review active
automations, scripts, appliance cycles, incidents and backups before any
targeted reload. Some changes need normal restart approval. Confirm the
relevant live configuration and natural traces as appropriate before recording
the baseline with `finalize --approval FINGERPRINT`. Record later verification
gates separately. Failed or interrupted copies can use `rollback --approval
FINGERPRINT` if every current file is either the pre-copy or approved version.
If a GUI edit has intervened, use the backup for manual reconciliation. After
rollback repeat validation and any approved reload before resuming changes.

## Komodo

Use separate opt-in actions for status, export, isolated validation, plan and
the existing maintenance runner. Return statuses and path counts only. Keep
staging, diagnostics and backup data on the host. A future apply or rollback
action needs a distinct approval fingerprint, restricted roles, caller and
revision auditing, and the same deployment preflight. There is no hook from
routine source sync, stack deployment or a resource sync. Do not put an apply
or rollback action on a schedule.
