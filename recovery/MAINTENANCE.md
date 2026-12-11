# Production host maintenance

The standalone entrypoint checks or reconciles a host against the private
production profile for its role. It uses that role's production paths, the
enrolled hostname and machine identity, and the declared OS release. Use the
read-only check for an existing node before considering reconciliation. A
fresh replacement can use the same production checks after the operator has
reviewed and enrolled its machine identity and prepared the production
platform, mounts and interfaces.

The [isolated bootstrap](BOOTSTRAP.md) still checks separate target identities,
inputs and activation gates. The production maintenance entrypoint leaves
data restoration, stack deployment and container lifecycle with their
existing operators. Komodo retains ownership of stack deployment.

## Plan on an enrolled node

Use the operator's reviewed source material. `SOURCE_ROOT` is the root of
the private source checkout or the merged read-only runtime checkout. The
private profile is at `recovery/maintenance/<role>.json` relative to that
root. Set `ROLE` to the enrolled host role and use Python 3.11 or later.
Both `check` and `plan` are read-only unless you explicitly request a report.

```bash
sudo python3 -B Scripts/recovery/maintain.py plan --role "$ROLE" \
  --profile "$SOURCE_ROOT/recovery/maintenance/$ROLE.json" \
  --source-root "$SOURCE_ROOT"
```

The terminal summary gives counts for matched, missing, different and
unverifiable items, plus the number of actionable changes and manual items.
For private per-item details, add `--output "$PRIVATE_PLAN"` and choose a
root-owned mode-`0700` directory outside the source and deployment working
trees. The saved report has mode `0600`.

- `NOOP` means every declared observation matched. An explicit apply of that
  same plan performs zero changes.
- `CHANGES` means at least one declared item is missing or different. Review
  the actionable changes and resolve any manual items.
- `INCOMPLETE` means one or more observations could not be verified. Apply
  requires a complete plan.

The current profiles compare installed packages, exact declared service
accounts, regular files and their permissions, effective mounts, physical
NICs, Docker network properties and selected systemd state. Package updates,
mount and network changes, service enablement and existing account drift
remain owner-managed. Package presence checks allow newer versions unless
the private profile explicitly pins an installed version.

## Apply a reviewed plan

Use the exact plan ID from a completed plan with `apply_ready: true`.

```bash
sudo python3 -B Scripts/recovery/maintain.py apply --role "$ROLE" \
  --profile "$SOURCE_ROOT/recovery/maintenance/$ROLE.json" \
  --source-root "$SOURCE_ROOT" --expect-plan "$REVIEWED_PLAN_ID"
```

Apply recomputes the plan under a host-wide advisory lock. If changes are
still pending, it requires the reviewed token for the current observations. It can create an explicitly approved missing local
account or repair a declared managed file using the reviewed source hash.
A permission-only repair retains the file's contents and inode. Content
changes and creation use atomic installation and preserve the applicable
security attributes. Runtime services and schedules keep their current
state while files are reconciled. The tool repeats the checks and reports
the resulting state. Rerunning on a compliant host plans and applies zero
changes.

## Run through Komodo

The unscheduled **Maintain production hosts** action defaults to checking
both hosts. Pass `role=pleiades` or `role=hc` to select one role. For an
explicit apply, pass `mode=apply`, one role, and the reviewed `plan_id`. The
action invokes the same standalone entrypoint and prints the bounded
summary. The resource definition becomes available after the reviewed
sources are published and synchronized through the existing GitOps process.

For access without Komodo, run the same entrypoint from the host console
with the reviewed public tool and private production profile. For a fresh
replacement, update the private enrollment through source review once
the replacement machine's production identity and prerequisites have been
verified. Keep recovery-specific workload paths and rehearsal credentials
with the isolated workflow.
