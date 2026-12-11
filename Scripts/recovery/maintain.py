"""Plan or reconcile bounded host provisioning on an enrolled production node."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from bootstrap import (
    HOST_INPUT_ERRORS,
    PLATFORMS,
    Blocked,
    account_plan,
    checked_path,
    read_json,
    report_blocker,
    require,
    run,
    sha256,
    verify_mounts,
    verify_nics,
)
from bundle import inside_checkout
from inventory import (
    CommandRunner,
    InventoryError,
    docker_objects,
    network_record,
    package_inventory,
    write_private_report,
)

MANAGED = (Path("/etc/systemd/system"), Path("/etc/docker"), Path("/etc/containerd"))
HOST_LOCK_DIRECTORY = Path("/run")
PACKAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9+_.:-]*")
DIGEST = re.compile(r"[a-f0-9]{64}")
CATEGORIES = {
    "packages": "name",
    "accounts": "name",
    "files": "path",
    "mounts": "target",
    "nics": "name",
    "networks": "name",
    "units": "name",
}


def validate_profile(profile, role):
    """Refuse an incomplete declaration or a profile for an isolated target."""
    require(
        profile["schema_version"] == 1
        and profile["scope"] == "production"
        and profile["role"] == role
        and role in PLATFORMS,
        "PRODUCTION_PROFILE_MISMATCH",
    )
    identity = profile["identity"]
    require(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", identity["hostname"])
        and not identity["hostname"].startswith("recovery-")
        and DIGEST.fullmatch(identity["machine_id_sha256"])
        and identity["os_id"] == PLATFORMS[role]
        and identity["os_version"],
        "PRODUCTION_IDENTITY_REQUIRED",
    )
    for category, key in CATEGORIES.items():
        rows = profile[category]
        require(
            isinstance(rows, list) and (rows or category == "accounts"),
            "PRODUCTION_PROFILE_INCOMPLETE",
        )
        names = {row[key] for row in rows}
        require(
            len(names) == len(rows) and all(names), "DUPLICATE_OR_EMPTY_DECLARATION"
        )
    require(
        any(mount["target"] == "/" for mount in profile["mounts"]),
        "ROOT_MOUNT_REQUIRED",
    )
    for row in profile["files"]:
        path = checked_path(row["path"], True)
        require(
            DIGEST.fullmatch(row["sha256"])
            and re.fullmatch(r"0[0-7]{3}", row["mode"])
            and isinstance(row["uid"], int)
            and row["uid"] >= 0
            and isinstance(row["gid"], int)
            and row["gid"] >= 0,
            "INVALID_FILE_EXPECTATION",
        )
        if "source" in row:
            relative = checked_path(row["source"], False)
            require(
                relative.is_relative_to(Path("recovery/host-evidence") / role / "files")
                and any(
                    path.is_relative_to(parent) and path != parent for parent in MANAGED
                )
                and "ygg-compose" not in path.parts
                and row["mode"] in {"0600", "0640", "0644"},
                "MANAGED_FILE_OUTSIDE_SCOPE",
            )


def observed_identity():
    """Fingerprint this host without returning its raw machine ID."""
    machine = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    require(re.fullmatch(r"[a-f0-9]{32}", machine), "LIVE_IDENTITY_UNAVAILABLE")
    release = {}
    for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
        key, equals, value = line.partition("=")
        if equals:
            release[key] = value.strip("\"'")
    return {
        "hostname": socket.gethostname(),
        "machine_id_sha256": sha256(machine.encode("ascii")),
        "os_id": release["ID"],
        "os_version": release["VERSION_ID"],
    }


def verify_identity(profile):
    """Verify the machine, name and OS before any production probes or writes."""
    require(os.geteuid() == 0, "PRIVILEGED_PROBE_REQUIRED")
    identity = observed_identity()
    require(identity == profile["identity"], "PRODUCTION_IDENTITY_MISMATCH")
    return identity


def item(category, name, state, reason="", actual=None):
    """Build a bounded result for one declared production item."""
    return {
        "category": category,
        "name": name,
        "status": state,
        "reason": reason,
        "actual": actual,
        "action": None,
    }


def compare(category, name, expected, actual):
    """Compare only declared fields in an otherwise verified observation."""
    if actual is None:
        return item(category, name, "missing", "NOT_PRESENT")
    if any(field not in actual or actual[field] is None for field in expected):
        return item(category, name, "unverifiable", "OBSERVATION_INCOMPLETE", actual)
    state = (
        "matched"
        if all(actual[key] == value for key, value in expected.items())
        else "different"
    )
    return item(
        category,
        name,
        state,
        "" if state == "matched" else "DECLARATION_DIFFERS",
        actual,
    )


def installed_packages(role):
    """Reuse the local package inventory and require the role's package manager."""
    runner = CommandRunner()
    result = package_inventory(runner)
    expected = "dpkg" if PLATFORMS[role] == "ubuntu" else "rpm"
    require(
        not runner.errors and result["manager"] == expected and result["items"],
        "PACKAGE_INVENTORY_UNVERIFIABLE",
    )
    versions = {}
    for row in result["items"]:
        name = row["name"]
        versions.setdefault(name, set()).add(row["version"])
        if ":" in name:
            versions.setdefault(name.split(":", 1)[0], set()).add(row["version"])
    return versions


def package_status(row, current):
    """Compare presence and any version pinned in the production declaration."""
    name = row["name"]
    require(PACKAGE_NAME.fullmatch(name), "INVALID_PACKAGE_NAME")
    if name not in current:
        return item("packages", name, "missing", "PACKAGE_NOT_INSTALLED")
    actual = {"versions": sorted(current[name])}
    expected = {"versions": [row["version"]]} if "version" in row else {}
    return compare("packages", name, expected, actual)


def account_status(row):
    """Reuse the reviewed numeric identity validator for production accounts."""
    name = row["name"]
    try:
        commands = account_plan([row])
    except Blocked as error:
        if str(error) in {"ACCOUNT_ID_MISMATCH", "ACCOUNT_GROUP_MISMATCH"}:
            return item("accounts", name, "different", str(error))
        raise
    if commands:
        result = item(
            "accounts",
            name,
            "missing",
            "ACCOUNT_NOT_PRESENT",
            [list(command) for command in commands],
        )
        if row.get("provision") is True:
            result["action"] = "create-account"
        return result
    return item("accounts", name, "matched")


def file_stamp(metadata):
    """Capture identity and version information needed for a guarded replace."""
    return [
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    ]


def observed_file(path):
    """Hash a regular file and detect changes or symlinks during observation."""
    require(path.parent.resolve() == path.parent, "FILE_PARENT_SYMLINK")
    try:
        previous = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(previous.st_mode), "FILE_TYPE_UNVERIFIABLE")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(opened.st_mode) and file_stamp(opened) == file_stamp(previous),
            "FILE_CHANGED_DURING_CHECK",
        )
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(
            file_stamp(opened) == file_stamp(os.fstat(stream.fileno())),
            "FILE_CHANGED_DURING_CHECK",
        )
    require(file_stamp(opened) == file_stamp(path.lstat()), "FILE_CHANGED_DURING_CHECK")
    return {
        "stamp": file_stamp(opened),
        "sha256": digest,
        "uid": opened.st_uid,
        "gid": opened.st_gid,
        "mode": f"{stat.S_IMODE(opened.st_mode):04o}",
        "links": opened.st_nlink,
    }


def source_bytes(root, row):
    """Read the exact approved source artifact for a planned file change."""
    require(root is not None, "MANAGED_SOURCE_UNAVAILABLE")
    relative = checked_path(row["source"], False)
    path = root / relative
    require(
        root.is_absolute() and root.resolve() == root and path.resolve() == path,
        "MANAGED_SOURCE_SYMLINK",
    )
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        require(
            stat.S_ISREG(os.fstat(stream.fileno()).st_mode),
            "MANAGED_SOURCE_NOT_REGULAR",
        )
        data = stream.read()
    require(sha256(data) == row["sha256"], "MANAGED_SOURCE_HASH_MISMATCH")
    return data


def file_status(row, root):
    """Plan a file repair only when its reviewed inputs are available."""
    path = Path(row["path"])
    current = observed_file(path)
    expected = {key: row[key] for key in ("sha256", "uid", "gid", "mode")}
    result = compare("files", row["path"], expected, current)
    if result["status"] == "matched" or "source" not in row:
        return result
    if not path.parent.is_dir() or (current and current["links"] != 1):
        result["reason"] = "FILE_REQUIRES_MANUAL_HANDLING"
        return result
    try:
        verify_file_attributes(path, current, row["mode"])
        if current and current["sha256"] == row["sha256"]:
            result["action"] = "repair-file-metadata"
        else:
            source_bytes(root, row)
            result["action"] = "replace-file" if current else "create-file"
    except Blocked as error:
        result["reason"] = str(error)
    except OSError:
        result["reason"] = "MANAGED_FILE_PREREQUISITE_UNAVAILABLE"
    return result


def mount_status(row, mounts):
    """Resolve the effective mount and use the recovery identity rules."""
    target = row["target"]
    entries = [mount for mount in mounts if mount["target"] == target]
    if not entries:
        return item("mounts", target, "missing", "MOUNT_NOT_PRESENT")
    effective = [entry for entry in entries if entry["fstype"] != "autofs"]
    if (
        len(effective) == 1
        and not row["fstype"].startswith("nfs")
        and not effective[0].get("uuid")
    ):
        return item(
            "mounts", target, "unverifiable", "FILESYSTEM_UUID_UNAVAILABLE", entries
        )
    try:
        verify_mounts([row], entries)
    except Blocked as error:
        state = (
            "unverifiable"
            if str(error) == "MOUNT_MISSING_OR_AMBIGUOUS"
            else "different"
        )
        return item("mounts", target, state, str(error), entries)
    return item("mounts", target, "matched", actual=entries)


def nic_status(row, current):
    """Check the exact interface and detect duplicate hardware addresses."""
    name = row["name"]
    try:
        verify_nics([row], current)
    except Blocked as error:
        matches = [nic for nic in current if nic["mac"].lower() == row["mac"].lower()]
        state = (
            "missing"
            if not any(nic["name"] == name for nic in current)
            else "different"
        )
        if len(matches) > 1:
            state = "unverifiable"
        return item("nics", name, state, str(error), matches)
    return item("nics", name, "matched", actual=row)


def unit_status(row):
    """Observe unit presence, enablement and stable active state without writes."""
    name = row["name"]
    require(
        re.fullmatch(r"[A-Za-z0-9_@.:-]+\.(?:service|timer|socket)", name),
        "SYSTEMD_UNIT_NAME_INVALID",
    )
    try:
        raw = run(
            "systemctl",
            "show",
            "--property=LoadState,UnitFileState,ActiveState",
            "--",
            name,
        )
    except subprocess.CalledProcessError as error:
        if "LoadState=not-found" in (error.stdout or "").splitlines():
            return item("units", name, "missing", "UNIT_NOT_FOUND")
        raise
    fields = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    require(fields.get("LoadState"), "SYSTEMD_QUERY_INVALID")
    if fields["LoadState"] == "not-found":
        return item("units", name, "missing", "UNIT_NOT_FOUND")
    actual = {
        key: fields[value]
        for key, value in (
            ("load", "LoadState"),
            ("enabled", "UnitFileState"),
            ("active", "ActiveState"),
        )
        if fields.get(value)
    }
    expected = {key: value for key, value in row.items() if key != "name"}
    return compare("units", name, expected, actual)


def checked_items(category, rows, reader):
    """Keep collecting after a failed observation and report it distinctly."""
    results = []
    for row in rows:
        try:
            results.append(reader(row))
        except HOST_INPUT_ERRORS:
            results.append(
                item(
                    category, row[CATEGORIES[category]], "unverifiable", "PROBE_FAILED"
                )
            )
    return results


def shared_items(category, rows, collect, reader):
    """A failed shared live probe cannot turn into a list of missing items."""
    try:
        current = collect()
    except HOST_INPUT_ERRORS:
        return [
            item(category, row[CATEGORIES[category]], "unverifiable", "PROBE_FAILED")
            for row in rows
        ]
    return checked_items(category, rows, lambda row: reader(row, current))


def docker_networks():
    """Read only the filtered Docker network inventory."""
    runner = CommandRunner()
    networks = docker_objects(runner, "network", network_record)
    require(not runner.errors, "DOCKER_NETWORK_QUERY_FAILED")
    return {entry["name"]: entry for entry in networks}


def network_status(row, current):
    """Compare only declared properties; leave Docker networks untouched."""
    expected = {key: value for key, value in row.items() if key != "name"}
    actual = current.get(row["name"])
    return compare("networks", row["name"], expected, actual)


def mount_table():
    """Read the kernel mount table without probing paths or waking automounts."""
    result = json.loads(
        run("findmnt", "--json", "--list", "--output", "TARGET,SOURCE,FSTYPE,UUID")
    )["filesystems"]
    require(
        isinstance(result, list) and any(row["target"] == "/" for row in result),
        "MOUNT_TABLE_UNAVAILABLE",
    )
    return result


def physical_nics():
    """Enumerate physical network interfaces by name and hardware address."""
    return [
        {
            "name": path.name,
            "mac": (path / "address").read_text(encoding="ascii").strip(),
        }
        for path in sorted(Path("/sys/class/net").iterdir())
        if (path / "device").exists()
    ]


def plan(profile, root, role):
    """Collect all declared states and pin the resulting plan to this host."""
    validate_profile(profile, role)
    identity = verify_identity(profile)
    result = shared_items(
        "packages",
        profile["packages"],
        lambda: installed_packages(role),
        package_status,
    )
    result += checked_items("accounts", profile["accounts"], account_status)
    result += checked_items(
        "files", profile["files"], lambda row: file_status(row, root)
    )
    result += shared_items("mounts", profile["mounts"], mount_table, mount_status)
    result += shared_items("nics", profile["nics"], physical_nics, nic_status)
    result += shared_items(
        "networks", profile["networks"], docker_networks, network_status
    )
    result += checked_items("units", profile["units"], unit_status)
    plan_id = sha256(json.dumps([profile, identity, result], sort_keys=True).encode())
    return {
        "schema_version": 1,
        "report_type": "production_maintenance_plan",
        "host": role,
        "identity": identity,
        "plan_id": plan_id,
        "items": result,
        "recovery_verified": False,
    }


def summary(report):
    """Output counts and a plan token while keeping production details private."""
    results = report["items"]
    counts = dict.fromkeys(("matched", "missing", "different", "unverifiable"), 0)
    counts.update(Counter(row["status"] for row in results))
    actions = [row for row in results if row["action"]]
    pending = counts["missing"] + counts["different"]
    status = (
        "INCOMPLETE" if counts["unverifiable"] else "CHANGES" if pending else "NOOP"
    )
    return {
        "host": report["host"],
        "status": status,
        "counts": counts,
        "by_category": {
            category: dict(
                Counter(row["status"] for row in results if row["category"] == category)
            )
            for category in CATEGORIES
        },
        "planned_actions": len(actions),
        "manual_items": pending - len(actions),
        "apply_ready": status != "INCOMPLETE" and pending == len(actions),
        "plan_id": report["plan_id"],
        "recovery_verified": False,
    }


def file_attributes(path, current):
    """Preserve existing file attributes or assign the target's SELinux context."""
    if current:
        return {
            key: os.getxattr(path, key, follow_symlinks=False)
            for key in os.listxattr(path, follow_symlinks=False)
        }
    if Path("/sys/fs/selinux/enforce").exists():
        context = run("matchpathcon", "-n", str(path)).strip()
        require(
            bool(context) and context != "<<none>>", "FILE_SECURITY_CONTEXT_UNKNOWN"
        )
        return {"security.selinux": context.encode() + b"\x00"}
    return {}


def verify_file_attributes(path, current, mode):
    """Resolve attributes before writing and refuse an ambiguous ACL change."""
    attributes = file_attributes(path, current)
    require(
        not (
            current
            and "system.posix_acl_access" in attributes
            and current["mode"] != mode
        ),
        "FILE_ACL_REQUIRES_REVIEW",
    )
    return attributes


def repair_file_metadata(row, current, attributes):
    """Change only incorrect attributes and retain the file's inode and bytes."""
    path = Path(row["path"])
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        require(
            stat.S_ISREG(info.st_mode)
            and file_stamp(info) == current["stamp"]
            and observed_file(path) == current,
            "FILE_CHANGED_SINCE_PLAN",
        )
        if (info.st_uid, info.st_gid) != (row["uid"], row["gid"]):
            os.fchown(descriptor, row["uid"], row["gid"])
        if current["mode"] != row["mode"]:
            os.fchmod(descriptor, int(row["mode"], 8))
        for key, value in attributes.items():
            present = os.listxattr(descriptor)
            if key not in present or os.getxattr(descriptor, key) != value:
                os.setxattr(descriptor, key, value)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def reconcile_file(row, current, data, attributes):
    """Install one planned regular file atomically, retaining its attributes."""
    path = Path(row["path"])
    require(observed_file(path) == current, "FILE_CHANGED_SINCE_PLAN")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            os.fchown(temp.fileno(), row["uid"], row["gid"])
            os.fchmod(temp.fileno(), int(row["mode"], 8))
            for key, value in attributes.items():
                os.setxattr(temp.fileno(), key, value)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            require(observed_file(path) == current, "FILE_CHANGED_SINCE_PLAN")
            if current:
                os.replace(temporary, path)
            else:
                os.link(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def apply_changes(profile, root, changes):
    """Validate all file inputs first, then execute the approved changes."""
    files = {row["path"]: row for row in profile["files"]}
    file_changes = [row for row in changes if row["category"] == "files"]
    payloads = {
        row["name"]: source_bytes(root, files[row["name"]])
        for row in file_changes
        if row["action"] != "repair-file-metadata"
    }
    attributes = {
        row["name"]: verify_file_attributes(
            Path(row["name"]), row["actual"], files[row["name"]]["mode"]
        )
        for row in file_changes
    }
    for row in changes:
        name = row["name"]
        if row["action"] == "create-account":
            for command in row["actual"]:
                run(*command)
        elif row["action"] == "repair-file-metadata":
            repair_file_metadata(files[name], row["actual"], attributes[name])
        else:
            reconcile_file(files[name], row["actual"], payloads[name], attributes[name])


def reconcile(profile, root, role, expected):
    """Replan under a host-wide advisory lock and apply only the approved delta."""
    require(expected and DIGEST.fullmatch(expected), "APPROVED_PLAN_ID_REQUIRED")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(HOST_LOCK_DIRECTORY, flags)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = plan(profile, root, role)
        result = summary(current)
        if result["status"] == "NOOP":
            return current, 0
        require(expected == current["plan_id"], "PLAN_CHANGED")
        require(result["apply_ready"], "PLAN_REQUIRES_REVIEW")
        changes = [row for row in current["items"] if row["action"]]
        apply_changes(profile, root, changes)
        return (plan(profile, root, role) if changes else current), len(changes)
    finally:
        os.close(descriptor)


def main(argv=None):
    """Default to a read-only check and require a fresh approved plan to apply."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?", choices=("check", "plan", "apply"), default="check"
    )
    parser.add_argument("--role", required=True, choices=PLATFORMS)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expect-plan")
    args = parser.parse_args(argv)
    try:
        profile = read_json(args.profile)
        if args.command == "apply":
            report, applied = reconcile(
                profile, args.source_root, args.role, args.expect_plan
            )
        else:
            require(not args.expect_plan, "APPLY_REQUIRED_FOR_APPROVAL")
            report, applied = plan(profile, args.source_root, args.role), 0
        if args.output:
            output = args.output.absolute()
            require(not inside_checkout(output), "REPORT_INSIDE_SOURCE_CHECKOUT")
            write_private_report(report, output)
        result = {**summary(report), "applied": applied}
    except Blocked as error:
        return report_blocker(str(error))
    except (*HOST_INPUT_ERRORS, InventoryError):
        return report_blocker("PRODUCTION_CHECK_OR_APPLY_FAILED")
    print(json.dumps(result, sort_keys=True))
    return {"NOOP": 0, "CHANGES": 1, "INCOMPLETE": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
