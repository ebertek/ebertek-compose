# First isolated recovery rehearsal

Start with the `hc` role. It has no required NFS mounts in the reviewed
profile and can exercise the independent bootstrap in install-only mode.
Use a disposable VM and a fresh AlmaLinux base
matching the private profile. The corresponding Pleiades rehearsal also
needs the approved Ubuntu base, isolated NFS exports and replacement macvlan
inputs. Use the OS version and package list recorded in the profile.

## Prepare the fresh host and independent inputs

- Use an isolated virtual switch or equivalent enforceable network boundary
  with no route to production services, networks, DNS, NAS or backup
  repositories. Use a hypervisor console. Record the isolation check and the
  planned VM lifetime before the install.
- Set an unused `recovery-` hostname and generate a new machine ID. Attach a
  guest NIC with a device and a unique MAC. Prepare the replacement root
  filesystem and required data mounts. Pass the exact source, filesystem
  type and local UUID for each mount. Use the approved storage identities
  and NIC name/MAC in the [bootstrap target JSON](BOOTSTRAP.md).
- Prepare Python 3.11 or later, Git, systemd, util-linux `findmnt`, the base
  package-query tools, Docker and its Compose plugin, and the packages
  specified by the role profile from approved installation media or a
  reviewed offline cache. Provision the approved physical or virtual
  hardware, device support, and any native runtime dependencies. The hc
  profile requires the recorded Healthchecks GnuPG build and its runtime
  dependencies on the replacement host. An unavailable or different build
  blocks preflight. Use the Pleiades profile for its additional networking
  tools and mounted storage requirements.
- Obtain the trusted public and private source revisions and exact independent
  kit inputs without relying on either production host, Komodo or production
  identity services. Keep the two source checkouts separate and private
  source files restricted. Supply the artifact with the pinned Periphery
  binary hash and a rehearsal-only Periphery configuration. Verify that
  any kit inputs used in the rehearsal meet the same format as their
  intended recovery inputs. Use only a rehearsal identity and rehearsal
  certificate material for the VM.
- Use the profile's exact numeric account identities and reviewed group
  mappings. Where a package creates conflicting defaults or a vendor file
  differs from the intended input, resolve the conflict on the disposable
  image before installing. The bootstrap refuses occupied identities,
  different destination files, symlinks, and mismatched mount or NIC
  identities. It can provision missing reviewed accounts on request.

On the preparation machine, use an absolute restricted output parent owned
by the user running assembly, mode `0700`, outside all source checkouts.
`PRIVATE_REVISION` must name the reviewed private checkout head. The
independent kit is a separate directory, mode `0700`, containing the
declared `credentials/`, `binaries/`, and role-specific `network/` inputs
with mode `0600`. Use `umask 077` when creating private checkouts and work
directories. Check out the public revision that will be installed.

```bash
umask 077
python3 Scripts/recovery/bundle.py plan --role hc \
  --private-repo "$PRIVATE_SOURCE" --private-revision "$PRIVATE_REVISION" \
  --kit "$INDEPENDENT_KIT"
python3 Scripts/recovery/bundle.py assemble --role hc \
  --private-repo "$PRIVATE_SOURCE" --private-revision "$PRIVATE_REVISION" \
  --kit "$INDEPENDENT_KIT" --output "$HANDOFF/bundle"
```

The planner reports aggregate input counts and blockers. The assembler
copies only declared inputs and checks the captured and native artifact
hashes. It builds a complete private directory before publishing it and
refuses to replace an earlier bundle. The bundle contains sensitive inputs.
Transfer it and the reviewed profile and target JSON over approved protected
media, then make the bundle root-owned on the VM. Keep bundle directories at
mode `0700` and files at mode `0600`. Prepare a clean, root-owned public
checkout at the verified revision on the replacement host for the privileged
preflight and install commands.

## Prepare the hc package closure

On a preparation workstation with RPM verification tools, obtain the
approved AlmaLinux and Docker packages for the captured release and target
architecture. Include their required dependencies in `$RPM_MEDIA/rpms`.
Prepare the approved vendor signing keys on the workstation and the VM.
Keep the media directory and its RPM subdirectory at mode `0700` and the
RPM files at mode `0600`. Use a trusted base OS image to supply Python, Git,
the DNF/RPM toolchain and the systemd and mount inspection tools.

```bash
python3 Scripts/recovery/prepare_hc.py catalog --profile "$PROFILE" \
  --source-revision "$PUBLIC_REVISION" --media "$RPM_MEDIA" \
  --architecture "$TARGET_ARCH"
```

Record and approve the reported package-lock SHA-256 with the independent
kit. Transfer the reviewed cache and lock to the isolated VM. Its exact
replacement NIC and filesystems must already be prepared. Run the package
plan before applying the same lock.

```bash
sudo python3 Scripts/recovery/prepare_hc.py plan --profile "$PROFILE" \
  --target "$TARGET" --source-revision "$PUBLIC_REVISION" \
  --media "$RPM_MEDIA" --lock-sha256 "$RPM_LOCK_SHA256"
sudo python3 Scripts/recovery/prepare_hc.py install --profile "$PROFILE" \
  --target "$TARGET" --source-revision "$PUBLIC_REVISION" \
  --media "$RPM_MEDIA" --lock-sha256 "$RPM_LOCK_SHA256"
```

The installer verifies every RPM hash, signature, name, epoch-version-release
and architecture. It blocks drift in already installed RPM identities and
installs the pending packages with network repositories disabled. Keep the
VM's egress isolation in force during package scriptlets. The custom
Healthchecks GnuPG build and libraries are a separate native artifact.
Transfer the reviewed archive from the independent kit, install it at the
profile path, and retain its recorded binary hash.

## Run the install-only rehearsal

Work from the isolated VM's console. Set `PUBLIC_REVISION` to the reviewed
public commit, `PROFILE` and `TARGET` to the VM's protected input files, and
`BUNDLE` to its absolute root-owned bundle. Run the preflight and retain
its bounded output in private rehearsal evidence.

```bash
sudo python3 Scripts/recovery/bootstrap.py preflight --role hc \
  --profile "$PROFILE" --source-revision "$PUBLIC_REVISION" \
  --bundle "$BUNDLE" --target "$TARGET"
sudo python3 Scripts/recovery/bootstrap.py install --role hc \
  --profile "$PROFILE" --source-revision "$PUBLIC_REVISION" \
  --bundle "$BUNDLE" --target "$TARGET"
sudo python3 Scripts/recovery/bootstrap.py preflight --role hc \
  --profile "$PROFILE" --source-revision "$PUBLIC_REVISION" \
  --bundle "$BUNDLE" --target "$TARGET" --expect-installed
```

For a repeatable run use the install-only rehearsal runner in place of
the individual commands. Set `EVIDENCE` to a new file under a root-owned
mode `0700` directory and record the actual number of operator actions
during preparation.

```bash
sudo python3 Scripts/recovery/rehearse_hc.py \
  --profile "$PROFILE" --source-revision "$PUBLIC_REVISION" \
  --private-revision "$PRIVATE_REVISION" --bundle "$BUNDLE" --target "$TARGET" \
  --manual-interventions "$MANUAL_INTERVENTIONS" --output "$EVIDENCE"
```

The runner records the source revisions, target and installation identity,
stage outcomes, elapsed time, and the declared intervention count. It
runs preflight, installation and verification, checks the same inputs after
a repeated install, and compares file identities and recovery-unit states.

For the manual path, rerun the same install, then rerun the verification. Require zero pending
inputs, a verified install-only journal for the same input set, and no
Periphery or Komodo activation. Check unit activity and enablement from the
console and confirm the network isolation remains in force. As a refusal
check, run preflight once with a separate target JSON copy containing a
wrong root filesystem UUID. Expect `FILESYSTEM_UUID_MISMATCH` and preserve
the verified target file for the real run. Keep both tests out of
production.

Record the public and private revisions, isolated target identity, kit
retrieval context, preflight and repeat-install results, refusal result,
observed inactive units, and any operator interventions in restricted
private evidence. A completed install-only journal proves materialization
for that isolated input set. Independent production recovery and application
restoration still require evidence. Leave `recovery_verified` false and
retain unresolved coverage blockers.

## First application data check

After the install-only run, the first application check is an isolated
Healthchecks SQLite readback. Obtain an existing encrypted recovery artifact
and its independently retrievable decryption capability. Record the
artifact identity, age and exact GnuPG build. With separate authorization
for recovery of those data, decrypt in a protected disposable workspace
using a dedicated keyring. Run SQLite integrity checking and approved
read-only checks on the restored copy. Keep the decrypted file and query
output inside the isolated environment. The
[existing snapshot tool](../Scripts/backup/healthchecks_snapshot.py)
describes the producing format.

For the in-memory readback, prepare the archived ciphertext, its separately
recorded checksum, the matching GnuPG binary and checksum, and a dedicated
mode `0700` keyring on the VM. Use a protected recovery user with access to
these files. An unlocked independent keyring or a separately held mode
`0600` passphrase file supplies decryption capability. Obtain that capability
from the independent kit.

```bash
python3 Scripts/recovery/readback_healthchecks.py \
  --target "$TARGET" --source-revision "$PUBLIC_REVISION" \
  --artifact "$ENCRYPTED_SNAPSHOT" --artifact-sha256 "$SNAPSHOT_SHA256" \
  --gpg "$GPG_BINARY" --gpg-sha256 "$GPG_SHA256" --keyring "$REHEARSAL_KEYRING" \
  --output "$PRIVATE_READBACK_REPORT"
```

Supply `--passphrase-file` for an offline passphrase reference if needed.
Supply `--expect-check-count` when independent evidence establishes the
expected count for that artifact. The tool verifies GnuPG's explicit
decryption status, checks SQLite integrity, and reads aggregate Healthchecks
data in memory. It writes the ciphertext and GnuPG identities, decryption
subkey fingerprint and bounded readback results to restricted evidence.

Record what was actually decrypted and read. A passing SQLite check can
support that particular recovery point. Application startup, notification
isolation, MariaDB recovery, Pleiades recovery and the full control-plane
restore each need their own verified results before any corresponding
coverage gate is cleared.
