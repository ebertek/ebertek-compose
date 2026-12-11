"""Render host units and provision a separately identified recovery target."""

import argparse
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from string import Template

from coverage import evaluate

REPO = Path(__file__).resolve().parents[2]
TEMPLATES = REPO / "recovery" / "units"
SYSTEMD = Path("/etc/systemd/system")
PLATFORMS = {"pleiades": "ubuntu", "hc": "almalinux"}
STAGES = ("platform", "storage-and-network", "accounts", "files", "control-plane")
CORE_UNIT = "ygg-recovery-komodo-core.service"
STARTABLE = {"periphery.service", CORE_UNIT}
WORKLOAD = Path("/srv/ygg-recovery/workload")
INSTALL_STATE = Path("/var/lib/ygg-recovery")
MACVLAN_PROFILE = Path("/etc/ygg-recovery/macvlan.env")
MACVLAN_FIELDS = {
    "YGG_RECOVERY_NETWORK",
    "YGG_PARENT",
    "YGG_HOST_IFACE",
    "YGG_DOCKER_NET",
} | {
    f"YGG_{field}{family}"
    for field in ("DOCKER_SUBNET", "DOCKER_GATEWAY", "DOCKER_RANGE", "HOST_ADDR")
    for family in (4, 6)
}
DESTINATIONS = (Path("/etc"), Path("/usr/local/bin"), Path("/usr/local/libexec"))
HOST_INPUT_ERRORS = (
    OSError,
    KeyError,
    TypeError,
    ValueError,
    subprocess.SubprocessError,
)


class Blocked(ValueError):
    """Use a fixed code suitable for a recovery terminal log."""


def report_blocker(code):
    """Return one bounded, machine-readable failure from a recovery tool."""
    print(json.dumps({"blocked": code, "recovery_verified": False}))
    return 2


def require(condition, code):
    """Fail closed without printing input contents."""
    if not condition:
        raise Blocked(code)


def unique_pairs(items):
    """Reject duplicate keys in private inputs."""
    result = {}
    for key, value in items:
        require(key not in result, "DUPLICATE_INPUT_FIELD")
        result[key] = value
    return result


def read_json(path):
    """Parse strict JSON without expanding shell or systemd syntax."""
    return json.loads(path.read_bytes(), object_pairs_hook=unique_pairs)


def sha256(data):
    """Return a content digest."""
    return hashlib.sha256(data).hexdigest()


def file_stamp(metadata):
    """Identify a file and its version for before-and-after checks."""
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def checked_path(value, absolute):
    """Accept an unambiguous canonical path spelling."""
    path = Path(value)
    require(
        path.is_absolute() == absolute
        and path != Path(".")
        and ".." not in path.parts
        and str(path) == value,
        "INVALID_PATH",
    )
    return path


def run(*arguments, timeout=120):
    """Run a bounded argument vector without printing stderr or environment."""
    require(isinstance(arguments[0], str), "INVALID_COMMAND")
    return subprocess.run(
        arguments, check=True, timeout=timeout, capture_output=True, text=True
    ).stdout


def read_private(root, relative):
    """Read from a dedicated input directory without traversing symlinks."""
    source = root / checked_path(relative, False)
    require(
        root.is_absolute() and root.resolve() == root and source.resolve() == source,
        "INPUT_SYMLINK",
    )
    require(
        root.stat().st_uid == os.geteuid()
        and stat.S_IMODE(root.stat().st_mode) == 0o700,
        "INPUT_DIRECTORY_MODE",
    )
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with os.fdopen(os.open(source, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            require(
                stat.S_ISREG(before.st_mode)
                and before.st_uid == os.geteuid()
                and stat.S_IMODE(before.st_mode) == 0o600,
                "INPUT_FILE_MODE",
            )
            data = stream.read()
            after = os.fstat(stream.fileno())
    except FileNotFoundError as error:
        raise Blocked("REQUIRED_INPUT_MISSING") from error
    require(
        (before.st_mtime_ns, before.st_ctime_ns, before.st_size)
        == (after.st_mtime_ns, after.st_ctime_ns, len(data)),
        "INPUT_CHANGED",
    )
    return data


def render_unit(unit):
    """Render a repository template with single-line private operands."""
    name = checked_path(unit["template"], False)
    require(len(name.parts) == 1 and name.suffix == ".in", "INVALID_TEMPLATE")
    path = TEMPLATES / name
    require(path.is_file() and not path.is_symlink(), "TEMPLATE_MISSING")
    template = Template(path.read_text(encoding="utf-8"))
    values = unit["parameters"]
    require(set(template.get_identifiers()) == set(values), "TEMPLATE_PARAMETERS")
    require(
        all(
            isinstance(value, str) and value.isprintable() for value in values.values()
        ),
        "INVALID_UNIT_OPERAND",
    )
    return template.substitute(values).encode()


def revision_check(expected):
    """Pin the installer and tracked templates to the reviewed public revision."""
    require(re.fullmatch(r"[a-f0-9]{40}", expected), "INVALID_SOURCE_REVISION")
    require(
        run("git", "-C", str(REPO), "rev-parse", "HEAD").strip() == expected,
        "SOURCE_REVISION_MISMATCH",
    )
    require(
        not run(
            "git",
            "-C",
            str(REPO),
            "status",
            "--porcelain",
            "--",
            "Scripts/recovery",
            "recovery/units",
        ).strip(),
        "SOURCE_TREE_DIRTY",
    )


def verify_target(role, target, hostname, machine_id):
    """Authorize only the explicitly identified isolated recovery host."""
    require(role in PLATFORMS and target["role"] == role, "ROLE_MISMATCH")
    require(target["isolated"] is True, "TARGET_ISOLATION_REQUIRED")
    require(
        re.fullmatch(r"recovery-[a-z0-9][a-z0-9-]{0,47}", hostname)
        and hostname == target["hostname"],
        "TARGET_HOSTNAME_MISMATCH",
    )
    require(
        re.fullmatch(r"[a-f0-9]{32}", machine_id)
        and machine_id == target["machine_id"],
        "TARGET_MACHINE_MISMATCH",
    )


def verify_nics(expected, actual):
    """Require one matching MAC address on the approved replacement interface."""
    require(expected, "NIC_IDENTITY_REQUIRED")
    names = set()
    for nic in expected:
        name, mac = nic["name"], nic["mac"].lower()
        require(
            re.fullmatch(r"[a-f0-9]{2}(?::[a-f0-9]{2}){5}", mac) and name not in names,
            "INVALID_NIC_IDENTITY",
        )
        matches = [item["name"] for item in actual if item["mac"].lower() == mac]
        require(matches == [name], "NIC_MISSING_OR_AMBIGUOUS")
        names.add(name)


def verify_mounts(expected, actual):
    """Require the effective mount identity without probing the mount directory."""
    require(expected, "MOUNT_IDENTITY_REQUIRED")
    targets = set()
    for item in expected:
        target = item["target"]
        checked_path(target, True)
        require(
            target not in targets and item["source"] and item["fstype"] != "autofs",
            "INVALID_MOUNT_IDENTITY",
        )
        candidates = [
            row
            for row in actual
            if row["target"] == target and row["fstype"] != "autofs"
        ]
        require(len(candidates) == 1, "MOUNT_MISSING_OR_AMBIGUOUS")
        row = candidates[0]
        require(
            all(item[key] == row.get(key) for key in ("source", "fstype")),
            "MOUNT_SOURCE_MISMATCH",
        )
        if not item["fstype"].startswith("nfs"):
            require(
                item.get("uuid") and item["uuid"] == row.get("uuid"),
                "FILESYSTEM_UUID_MISMATCH",
            )
        targets.add(target)
    return targets


def verify_required_mounts(required, expected):
    """Check that the operator mapped each path needed by the boot profile."""
    for value in required:
        path = checked_path(value, True)
        require(
            any(
                row["target"] != "/"
                and path.is_relative_to(Path(row["target"]))
                and (not row["fstype"].startswith("autofs"))
                for row in expected
            ),
            "REQUIRED_MOUNT_UNMAPPED",
        )


def verify_macvlan(data, nics):
    """Validate complete target-specific inputs without sourcing EnvironmentFile."""
    variables = {}
    for line in data.decode().splitlines():
        key, equals, value = line.partition("=")
        require(
            equals
            and key in MACVLAN_FIELDS
            and key not in variables
            and re.fullmatch(r"[A-Za-z0-9._:/-]+", value),
            "INVALID_MACVLAN_PROFILE",
        )
        variables[key] = value
    require(
        set(variables) == MACVLAN_FIELDS and variables["YGG_RECOVERY_NETWORK"] == "1",
        "MACVLAN_PROFILE_INCOMPLETE",
    )
    parent = variables["YGG_PARENT"]
    require(
        parent in {nic["name"] for nic in nics}
        and parent != variables["YGG_HOST_IFACE"],
        "MACVLAN_PARENT_MISMATCH",
    )
    require(
        all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", variables[key])
            for key in ("YGG_PARENT", "YGG_HOST_IFACE", "YGG_DOCKER_NET")
        ),
        "INVALID_MACVLAN_NAME",
    )
    for family in (4, 6):
        subnet = ipaddress.ip_network(variables[f"YGG_DOCKER_SUBNET{family}"])
        pool = ipaddress.ip_network(variables[f"YGG_DOCKER_RANGE{family}"])
        gateway = ipaddress.ip_address(variables[f"YGG_DOCKER_GATEWAY{family}"])
        host = ipaddress.ip_interface(variables[f"YGG_HOST_ADDR{family}"])
        require(
            subnet.version == pool.version == gateway.version == host.version == family
            and pool.subnet_of(subnet)
            and gateway in subnet
            and host.ip in pool
            and host.ip != gateway
            and host.network.num_addresses == 1,
            "MACVLAN_SUBNET_MISMATCH",
        )
    return variables


def verify_existing_macvlan(variables):
    """Refuse to reuse a Docker network with different effective settings."""
    network = variables["YGG_DOCKER_NET"]
    if (
        network
        not in run("docker", "network", "ls", "--format", "{{.Name}}").splitlines()
    ):
        return
    fmt = "{{json .Driver}}\t{{json .Options.parent}}\t{{json .IPAM.Config}}"
    fields = (
        run("docker", "network", "inspect", "--format", fmt, network)
        .strip()
        .split("\t")
    )
    driver, parent, ipam = map(json.loads, fields)
    actual = set()
    for item in ipam:
        family = ipaddress.ip_network(item["Subnet"]).version
        addresses = item.get("AuxiliaryAddresses") or {}
        actual.add(
            (
                item.get("Subnet"),
                item.get("Gateway"),
                item.get("IPRange"),
                addresses.get(f"host{family}", addresses.get("host")),
            )
        )
    expected = {
        (
            variables[f"YGG_DOCKER_SUBNET{family}"],
            variables[f"YGG_DOCKER_GATEWAY{family}"],
            variables[f"YGG_DOCKER_RANGE{family}"],
            variables[f"YGG_HOST_ADDR{family}"].split("/")[0],
        )
        for family in (4, 6)
    }
    require(
        driver == "macvlan"
        and parent == variables["YGG_PARENT"]
        and actual == expected,
        "DOCKER_NETWORK_IDENTITY_MISMATCH",
    )


def platform_check(manifest):
    """Validate the prepared platform and installed package prerequisites."""
    os_release = {}
    for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
        key, equals, value = line.partition("=")
        if equals:
            os_release[key] = value.strip("'\"")
    role = manifest["role"]
    require(
        os_release.get("ID") == PLATFORMS[role]
        and os_release.get("VERSION_ID") == manifest["version"],
        "PLATFORM_MISMATCH",
    )
    for package in manifest["packages"]:
        require(
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9+_.:-]*", package),
            "INVALID_PACKAGE_NAME",
        )
        if PLATFORMS[role] == "ubuntu":
            status = run("dpkg-query", "-W", "-f=${db:Status-Status}", package)
            require(status == "installed", "PACKAGE_MISSING")
        else:
            run("rpm", "-q", "--", package)


def storage_check(manifest, target):
    """Check live NIC and mount evidence before any install or service starts."""
    interfaces = [
        {"name": path.name, "mac": (path / "address").read_text().strip()}
        for path in Path("/sys/class/net").iterdir()
        if (path / "device").exists()
    ]
    verify_nics(target["nics"], interfaces)
    mounts = json.loads(
        run("findmnt", "--json", "--list", "--output", "TARGET,SOURCE,FSTYPE,UUID")
    )["filesystems"]
    require("/" in verify_mounts(target["mounts"], mounts), "ROOT_MOUNT_REQUIRED")
    verify_required_mounts(manifest["required_mounts"], target["mounts"])


def lookup_account(database, value):
    """Return no record when the host identity database has no such entry."""
    try:
        return database(value)
    except KeyError:
        return None


def group_creation(groups):
    """Check group names and numeric identities before planning their creation."""
    commands = []
    for group, number in groups.items():
        require(
            re.fullmatch(r"[a-z_][a-z0-9_-]*", group) and number >= 0,
            "INVALID_ACCOUNT_GROUP",
        )
        named = lookup_account(grp.getgrnam, group)
        numbered = lookup_account(grp.getgrgid, number)
        if named or numbered:
            require(
                named
                and numbered
                and named.gr_gid == number
                and numbered.gr_name == group,
                "ACCOUNT_GROUP_MISMATCH",
            )
        else:
            require(number > 0, "PRIVILEGED_GROUP_MISSING")
            commands.append(("groupadd", "--gid", str(number), group))
    return commands


def account_plan(accounts):
    """Check all account identities before building any creation commands."""
    commands = []
    for account in accounts:
        name, uid, gid = (account[key] for key in ("name", "uid", "gid"))
        groups = account["groups"]
        require(
            re.fullmatch(r"[a-z_][a-z0-9_-]*", name)
            and uid > 0
            and groups[account["group"]] == gid
            and set(groups.values()) == set(account["memberships"]),
            "INVALID_ACCOUNT_IDENTITY",
        )
        commands.extend(group_creation(groups))
        home, shell = (
            str(checked_path(account[key], True)) for key in ("home", "shell")
        )
        user = lookup_account(pwd.getpwnam, name)
        if not user:
            require(not lookup_account(pwd.getpwuid, uid), "ACCOUNT_ID_MISMATCH")
            command = [
                "useradd",
                "--no-create-home",
                "--uid",
                str(uid),
                "--gid",
                str(gid),
                "--home-dir",
                home,
                "--shell",
                shell,
            ]
            supplemental = [group for group, number in groups.items() if number != gid]
            if supplemental:
                command.extend(["--groups", ",".join(sorted(supplemental))])
            commands.append((*command, name))
            continue
        require(
            (user.pw_uid, user.pw_gid, user.pw_dir, user.pw_shell)
            == (uid, gid, home, shell),
            "ACCOUNT_ID_MISMATCH",
        )
        require(
            set(account["memberships"])
            == set(os.getgrouplist(user.pw_name, user.pw_gid)),
            "ACCOUNT_GROUP_MISMATCH",
        )
    return list(dict.fromkeys(commands))


def check_accounts(accounts, provision=False):
    """Optionally provision exact missing service accounts on the recovery target."""
    commands = account_plan(accounts)
    require(not commands or provision, "ACCOUNT_MISSING")
    for command in commands:
        run(*command)
    require(not commands or not account_plan(accounts), "ACCOUNT_INSTALL_INCOMPLETE")


def installed_artifact(path, data, mode, owner, group):
    """Check an existing destination, refusing a different file or symlink."""
    require(
        path.is_absolute()
        and path.parent.resolve() == path.parent
        and not path.is_symlink(),
        "INSTALL_SYMLINK",
    )
    if path.exists():
        details = path.lstat()
        require(
            stat.S_ISREG(details.st_mode)
            and details.st_uid == owner
            and details.st_gid == group
            and stat.S_IMODE(details.st_mode) == mode
            and path.read_bytes() == data,
            "INSTALL_EXISTING_FILE_DIFFERS",
        )
        return True
    require(
        all(not parent.exists() or parent.is_dir() for parent in path.parents),
        "INSTALL_PARENT_NOT_DIRECTORY",
    )
    return False


def materialize(path, data, mode, owner, group):
    """Install a new file without following links or replacing other contents."""
    if installed_artifact(path, data, mode, owner, group):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        os.fchown(temp.fileno(), owner, group)
        os.fchmod(temp.fileno(), mode)
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def install_plan(manifest, bundle):
    """Validate all templates and artifact inputs before changing the target."""
    files = []
    for unit in manifest["units"]:
        target = SYSTEMD / checked_path(unit["target"], False)
        require(target.suffix in {".service", ".timer", ".conf"}, "INVALID_UNIT_TARGET")
        files.append((target, render_unit(unit), 0o644, 0, 0))
    for item in manifest["files"]:
        target = checked_path(item["target"], True)
        require(
            any(
                target.is_relative_to(base) and target != base for base in DESTINATIONS
            ),
            "INVALID_ARTIFACT_TARGET",
        )
        if "source" in item:
            relative = checked_path(item["source"], False)
            source = REPO / relative
            require(
                relative.is_relative_to(Path("Scripts/recovery"))
                and source.resolve() == source,
                "INVALID_PUBLIC_ARTIFACT",
            )
            data = source.read_bytes()
            trusted_digest = sha256(data)
        else:
            data = read_private(bundle, item["input"])
            trusted_digest = item.get("sha256")
        require(
            bool(data) and (trusted_digest is None or sha256(data) == trusted_digest),
            "CAPTURE_HASH_MISMATCH",
        )
        mode = int(item["mode"], 8)
        require(
            mode in {0o600, 0o640, 0o644, 0o700, 0o750, 0o755}
            and (trusted_digest is not None or mode == 0o600),
            "INVALID_ARTIFACT_MODE",
        )
        files.append((target, data, mode, item["uid"], item["gid"]))
    require(len({item[0] for item in files}) == len(files), "DUPLICATE_INSTALL_TARGET")
    return files


def verify_backup_owner(manifest):
    """Keep the original Restic owner and leave application coverage to the audit."""
    jobs = {
        unit["target"]
        for unit in manifest["units"]
        if unit["target"].startswith("restic-")
    }
    if jobs:
        owner = manifest.get("restic_owner", {})
        require(
            manifest["role"] == "pleiades"
            and owner.get("systemd_units")
            and set(owner["systemd_units"]) == jobs
            and owner.get("repository_id_evidence")
            and owner.get("credential_reference"),
            "BACKUP_OWNERSHIP_UNRESOLVED",
        )


def verify_binaries(manifest, files=()):
    """Require executable regular files matching the approved native builds."""
    planned = {path: (sha256(data), mode) for path, data, mode, _, _ in files}
    for item in manifest["binaries"]:
        path = checked_path(item["path"], True)
        if path in planned:
            digest, mode = planned[path]
            require(digest == item["sha256"] and mode & 0o111, "NATIVE_BINARY_MISMATCH")
            continue
        require(
            path.is_file() and path.resolve() == path and os.access(path, os.X_OK),
            "NATIVE_BINARY_MISSING",
        )
        with path.open("rb") as stream:
            require(
                hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"],
                "NATIVE_BINARY_MISMATCH",
            )


def record(path, value):
    """Persist a stage boundary before entering the next stage."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            descriptor = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temp.unlink(missing_ok=True)


def resume(path, identity, actions):
    """Recheck completed stages and retry safely after a partial attempt."""
    state = (
        read_json(path) if path.exists() else {"identity": identity, "completed": []}
    )
    require(
        state["identity"] == identity
        and state["completed"] == list(STAGES[: len(state["completed"])]),
        "JOURNAL_MISMATCH",
    )
    for stage, action in actions:
        action()
        if stage not in state["completed"]:
            state["completed"].append(stage)
            record(path, state)
    return state["completed"]


def check_activation(manifest, target, inventory, policy):
    """Start only reviewed control-plane services after the existing coverage gate."""
    require(
        not manifest["blocking_issues"] and inventory and policy,
        "RECOVERY_COVERAGE_REQUIRED",
    )
    result = evaluate(read_json(inventory), read_json(policy))
    require(
        result["ready"] and result.get("host") == manifest["role"],
        "RECOVERY_COVERAGE_BLOCKED",
    )
    units = manifest["control_plane"]
    require(
        units and len(units) == len(set(units)) and set(units) <= STARTABLE,
        "CONTROL_PLANE_UNRESOLVED",
    )
    if CORE_UNIT in units:
        expected = target["workload_revision"]
        require(
            re.fullmatch(r"[a-f0-9]{40}", expected) and WORKLOAD.resolve() == WORKLOAD,
            "WORKLOAD_SOURCE_UNRESOLVED",
        )
        git = (
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(WORKLOAD),
        )
        require(
            run(*git, "rev-parse", "HEAD").strip() == expected
            and not run(*git, "status", "--porcelain").strip(),
            "WORKLOAD_SOURCE_MISMATCH",
        )
    return units


def start_control_plane(manifest, units):
    """Start only the reviewed, already validated control-plane units."""
    verify_binaries(manifest)
    run("systemctl", "daemon-reload")
    for unit in units:
        run("systemctl", "start", unit, timeout=330)


def target_network(role, target, files):
    """Resolve the required Pleiades network input from the install plan."""
    if role != "pleiades":
        return None
    data = next(
        (data for path, data, _, _, _ in files if path == MACVLAN_PROFILE), None
    )
    require(data, "MACVLAN_PROFILE_MISSING")
    return verify_macvlan(data, target["nics"])


def installation_identity(source_revision, manifest, target, files):
    """Pin installed inputs while allowing separately gated blockers to be resolved."""
    installation_manifest = {
        key: value for key, value in manifest.items() if key != "blocking_issues"
    }
    return sha256(
        json.dumps(
            [
                source_revision,
                installation_manifest,
                target,
                [
                    (str(path), sha256(data), mode, uid, gid)
                    for path, data, mode, uid, gid in files
                ],
            ],
            sort_keys=True,
        ).encode()
    )


def load_target(role, path):
    """Identify the isolated target before checking its host prerequisites."""
    require(os.geteuid() == 0 and path, "ROOT_AND_TARGET_REQUIRED")
    target = read_json(path)
    machine_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    verify_target(role, target, socket.gethostname(), machine_id)
    return target


def platform_tools(role, account_commands):
    """Check the local tools used during preflight and installation."""
    package_query = "dpkg-query" if PLATFORMS[role] == "ubuntu" else "rpm"
    commands = {"git", "findmnt", "systemctl", "docker", package_query}
    commands.update(command[0] for command in account_commands)
    if role == "pleiades":
        commands.update(("ip", "sysctl"))
    require(all(shutil.which(command) for command in commands), "HOST_TOOL_MISSING")
    try:
        run("docker", "compose", "version", "--short")
    except subprocess.SubprocessError as error:
        raise Blocked("DOCKER_COMPOSE_UNAVAILABLE") from error


def verify_install_journal(identity):
    """Require the completed install-only journal for this exact input set."""
    data = read_private(INSTALL_STATE, "stages.json")
    state = json.loads(data, object_pairs_hook=unique_pairs)
    require(
        state["identity"] == identity and state["completed"] == list(STAGES[:-1]),
        "INSTALL_ONLY_JOURNAL_MISMATCH",
    )


def preflight(args, manifest, files):
    """Check fresh-host prerequisites and optionally verify an install-only result."""
    role = manifest["role"]
    target = load_target(role, args.target)
    account_commands = account_plan(manifest["accounts"])
    require(not account_commands or args.provision_accounts, "ACCOUNT_MISSING")
    platform_tools(role, account_commands)
    platform_check(manifest)
    storage_check(manifest, target)
    target_network(role, target, files)
    verify_binaries(manifest, files)
    installed = sum(installed_artifact(*item) for item in files)
    if args.expect_installed:
        require(installed == len(files) and not account_commands, "INSTALL_INCOMPLETE")
        verify_binaries(manifest)
        verify_install_journal(
            installation_identity(args.source_revision, manifest, target, files)
        )
    return {
        "role": role,
        "installed_inputs": installed,
        "pending_inputs": len(files) - installed,
        "pending_account_operations": len(account_commands),
        "install_only_journal_verified": args.expect_installed,
        "recovery_verified": False,
    }


def install(args, manifest, files):
    """Apply ordered stages on the explicitly named recovery host."""
    target = load_target(manifest["role"], args.target)
    network = target_network(manifest["role"], target, files)
    units = (
        check_activation(manifest, target, args.inventory, args.policy)
        if args.activate
        else []
    )
    identity = installation_identity(args.source_revision, manifest, target, files)
    work = INSTALL_STATE
    require(not work.is_symlink(), "JOURNAL_SYMLINK")
    work.mkdir(mode=0o700, exist_ok=True)
    require(
        work.stat().st_uid == 0 and stat.S_IMODE(work.stat().st_mode) == 0o700,
        "JOURNAL_DIRECTORY_MODE",
    )

    def install_files():
        verify_binaries(manifest, files)
        for path, data, mode, uid, gid in files:
            materialize(path, data, mode, uid, gid)
        verify_binaries(manifest)

    actions = [
        ("platform", lambda: platform_check(manifest)),
        ("storage-and-network", lambda: storage_check(manifest, target)),
        (
            "accounts",
            lambda: check_accounts(manifest["accounts"], args.provision_accounts),
        ),
        ("files", install_files),
    ]
    if args.activate:

        def activate():
            if network:
                verify_existing_macvlan(network)
            start_control_plane(manifest, units)

        actions.append(
            (
                "control-plane",
                activate,
            )
        )
    lock = os.open(
        work / "bootstrap.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(lock, "w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = work / "stages.json"
        require(not journal.is_symlink(), "JOURNAL_SYMLINK")
        return resume(journal, identity, actions)


def main(argv=None):
    """Offer offline plan/render and a guarded, separate install operation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "render", "preflight", "install"))
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--role", choices=PLATFORMS, required=True)
    parser.add_argument("--source-revision")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--provision-accounts", action="store_true")
    parser.add_argument("--expect-installed", action="store_true")
    parser.add_argument("--activate", action="store_true")
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = read_json(args.profile)
        require(
            manifest["version_schema"] == 1 and manifest["role"] == args.role,
            "ROLE_MISMATCH",
        )
        require(
            len({unit["target"] for unit in manifest["units"]})
            == len(manifest["units"]),
            "DUPLICATE_INSTALL_TARGET",
        )
        require(
            not args.expect_installed or args.command == "preflight",
            "PREFLIGHT_REQUIRED",
        )
        require(
            not args.activate or args.command == "install",
            "INSTALL_REQUIRED_FOR_ACTIVATION",
        )
        if args.command in {"preflight", "install"}:
            require(args.source_revision and args.bundle, "SOURCE_AND_BUNDLE_REQUIRED")
            revision_check(args.source_revision)
            verify_backup_owner(manifest)
            files = install_plan(manifest, args.bundle)
            if args.command == "preflight":
                result = preflight(args, manifest, files)
            else:
                result = {"completed": install(args, manifest, files)}
        else:
            units = [
                (checked_path(unit["target"], False), render_unit(unit))
                for unit in manifest["units"]
            ]
            result = {
                "role": args.role,
                "units": len(units),
                "stages": list(STAGES),
                "blockers": manifest["blocking_issues"],
            }
            if args.bundle:
                result["validated_install_inputs"] = len(
                    install_plan(manifest, args.bundle)
                )
            if args.command == "render":
                root = args.output
                require(
                    root and root.is_absolute() and root.resolve() == root,
                    "RENDER_OUTPUT_REQUIRED",
                )
                root.mkdir(mode=0o700, exist_ok=True)
                require(
                    root.stat().st_uid == os.geteuid()
                    and stat.S_IMODE(root.stat().st_mode) == 0o700,
                    "RENDER_DIRECTORY_MODE",
                )
                for path, data in units:
                    materialize(root / path, data, 0o600, os.geteuid(), os.getegid())
    except Blocked as error:
        print(json.dumps({"blocked": str(error)}))
        return 2
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"blocked": "INPUT_OR_HOST_OPERATION_FAILED"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
