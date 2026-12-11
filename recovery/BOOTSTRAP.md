# Bootstrap an isolated recovery host

Use Python 3.11 or later from a clean checkout of the reviewed public revision.
The private source repository supplies the profile, captured provenance, and
references to the independent credential kit. Prepare the replacement host
using the approved base OS, package sources, numeric accounts, and storage.
Obtain the private inputs before starting either production control plane.

## Plan and render

Set `ROLE` to `pleiades` or `hc` and `PROFILE` to that role's private
bootstrap JSON file. `RENDER_DIR` is a new absolute directory or an existing
directory owned by you with mode `0700`.

```bash
python3 Scripts/recovery/bootstrap.py plan --role "$ROLE" --profile "$PROFILE"
python3 Scripts/recovery/bootstrap.py render --role "$ROLE" --profile "$PROFILE" \
  --output "$RENDER_DIR"
```

The plan lists the ordered stages and remaining blockers. Rendered systemd
units are private. Compare them with the captured intent and review any
replacement NIC mappings, addresses, application secrets, and isolated
network settings before preparing an install bundle.

## Assemble the bundle and check the fresh host

The [first isolated rehearsal](REHEARSAL.md) lists the exact host and kit
prerequisites, explains deterministic bundle assembly from the reviewed
private profile, and gives the install-only verification commands. Run
`bootstrap.py preflight` on the isolated target before installing. It checks
the installed packages and tools, numeric identities, mounts, NICs, native
binaries, and destination file conflicts without applying stages.

## Install on the recovery target

Prepare an isolated system with a unique hostname beginning with
`recovery-`. The target JSON describes `role`, `hostname`, `machine_id`,
`isolated: true`, `nics` containing exact `name` and `mac` pairs, and
`mounts` containing exact `target`, `source`, `fstype` and, for local
filesystems, `uuid`. Include the root filesystem and all required storage.
Resolve the configured NFS server and export against the mounted filesystem
before installing. A lone automount or ambiguous effective filesystem blocks
the stage. Pass `workload_revision` for the separately prepared, clean,
isolated workload checkout when preparing a Komodo Core start.

The bundle is an absolute root-owned directory with mode `0700`. Place each
exact file named by the profile's `input` fields there with mode `0600`.
Use captured, hash-pinned bytes for static host inputs and independently
retrieved credentials for entry points marked as kit inputs. Supply the
reviewed native executable builds and their runtime dependencies. The tool
validates packages and accounts on the prepared OS. Host-specific package
repositories, network profiles, and storage provisioning are operator inputs
until independently reproducing them has been verified.

The Pleiades bundle also needs a target-specific macvlan environment file.
Set `YGG_RECOVERY_NETWORK=1`, `YGG_PARENT`, `YGG_HOST_IFACE`, and
`YGG_DOCKER_NET`. For both address families, supply `YGG_DOCKER_SUBNET4`,
`YGG_DOCKER_GATEWAY4`, `YGG_DOCKER_RANGE4`, and `YGG_HOST_ADDR4`, with the
corresponding `6` suffix for IPv6. Use the approved replacement NIC and
isolated address pools. Match the Docker network name expected by the isolated
workload checkout. The installer validates the settings and refuses a
pre-existing Docker network with different settings at activation.
The network reserves the host addresses under distinct `host4` and `host6`
names. A legacy network is accepted only when both address families already
reserve the expected host addresses; recovery does not recreate a mismatched
network.

```bash
sudo python3 Scripts/recovery/bootstrap.py install --role "$ROLE" \
  --profile "$PROFILE" --source-revision "$PUBLIC_REVISION" \
  --bundle "$BUNDLE" --target "$TARGET"
```

Install validates the platform, NICs, storage, and accounts before putting
files in place. It accepts a file already installed with the expected bytes,
owner, and mode. A different file blocks the operation and requires review.
A missing service account blocks by default. On the isolated target,
`--provision-accounts` creates the exact reviewed numeric identities when
their names and IDs are free. It leaves homes and application ownership alone.
A locked journal under `/var/lib/ygg-recovery` records the completed stages.
Rerun the same command after an interruption. Every run rechecks the earlier
stages and verifies the journal against the same source, target and inputs.
The journal pins every installed artifact and all materialization settings.
The advisory `blocking_issues` list may be resolved between install and
activation without invalidating the journal. Activation still checks the
current list and requires passing recovery coverage.

The command installs source-owned units without enabling or starting them.
A separate `--activate --inventory "$INVENTORY" --policy "$POLICY"` invocation
requires the existing coverage gate to pass and the private profile blockers
to be resolved. The supported start list covers native Periphery and, for the
approved Pleiades target, the restored Komodo Core and database. The Komodo
unit uses the isolated workload checkout at `/srv/ygg-recovery/workload`.
Prepare it independently of Komodo and verify restored state and isolated
networking before requesting activation. The install and activation commands
leave the Restic timers disabled. The adopted Restic definition retains the
existing owner, scope, exclusions and retention and requires a separate
decision before enabling those jobs on a replacement host.

An isolated rehearsal still needs proof of independent credentials, database
consistency and restores, safe offsite retention, application readback, and
the operator-approved cutover. The installer does not authorize cutover.
