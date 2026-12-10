"""Collect private recovery metadata without recording credentials or commands.

This is an inventory, not a backup or proof of recoverability. Docker inspection
is captured in memory and reduced to an explicit field allowlist. File contents,
container environments, arbitrary labels, command lines and unit contents never
enter the report. Run with sufficient local read permissions on the target host.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import stat
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
HOSTS = ("pleiades", "hc")
COMPOSE_LABELS = {
    "project": "com.docker.compose.project",
    "service": "com.docker.compose.service",
    "working_dir": "com.docker.compose.project.working_dir",
}
UNIT_SUFFIXES = {
    ".automount",
    ".mount",
    ".path",
    ".service",
    ".socket",
    ".target",
    ".timer",
}
SAFE_FILESYSTEM_TYPES = {
    "bind",
    "btrfs",
    "cifs",
    "ext4",
    "nfs",
    "nfs4",
    "none",
    "tmpfs",
    "xfs",
}
SAFE_NETWORK_OPTIONS = {
    "com.docker.network.bridge.name": r"[A-Za-z0-9_.:-]{1,64}",
    "com.docker.network.bridge.enable_ip_masquerade": r"true|false",
    "com.docker.network.driver.mtu": r"[0-9]{1,6}",
    "parent": r"[A-Za-z0-9_.:-]{1,64}",
}
SAFE_TMPFS_OPTION = re.compile(
    r"(?:rw|ro|exec|noexec|suid|nosuid|dev|nodev|sync|async|dirsync|"
    r"atime|noatime|relatime|strictatime|lazytime|nolazytime|"
    r"(?:uid|gid)=[0-9]{1,20}|mode=[0-7]{3,4}|"
    r"(?:size|nr_inodes|nr_blocks)=[0-9]{1,20}[kKmMgGtTpPeE%]?)"
)


class InventoryError(Exception):
    """An error whose code is safe to show without underlying tool output."""


class CommandRunner:
    """Run bounded local reads and retain only fixed error codes."""

    def __init__(self):
        self.errors = []

    def error(self, stage, code):
        """Append a sanitized failure without stdout, stderr or exception text."""
        self.errors.append({"stage": stage, "code": code})

    def text(self, command, stage):
        """Return captured stdout; never forward a subprocess error verbatim."""
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                check=False,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "LC_ALL": "C", "SYSTEMD_COLORS": "0"},
                timeout=30,
            )
        except FileNotFoundError:
            self.error(stage, "command_unavailable")
            return None
        except subprocess.TimeoutExpired:
            self.error(stage, "command_timeout")
            return None
        except OSError:
            self.error(stage, "command_unavailable")
            return None
        if result.returncode:
            self.error(stage, f"command_exit_{result.returncode}")
            return None
        return result.stdout

    def json(self, command, stage, allow_null=False):
        """Decode JSON without including malformed input in an error report."""
        value = self.text(command, stage)
        if value is None:
            return None
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            self.error(stage, "invalid_json")
            return None
        if decoded is None and not allow_null:
            self.error(stage, "invalid_structure")
        return decoded


def as_dict(value):
    """Normalize optional Docker object fields."""
    return value if isinstance(value, dict) else {}


def as_list(value):
    """Normalize optional Docker list fields."""
    return value if isinstance(value, list) else []


def as_text(value):
    """Only retain strings from explicitly selected metadata fields."""
    return value if isinstance(value, str) else ""


def selected_options(options, patterns):
    """Retain reviewed option values and identify every omitted option key."""
    safe = {}
    redacted = []
    for key, value in sorted(as_dict(options).items()):
        pattern = patterns.get(key)
        if pattern and isinstance(value, str) and re.fullmatch(pattern, value):
            safe[key] = value
        else:
            redacted.append(key)
    return safe, redacted


def valid_tmpfs_configuration(value):
    """Validate configured targets without accepting arbitrary inspect structure."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    return all(
        isinstance(target, str)
        and target.startswith("/")
        and str(PurePosixPath(target)) == target
        and ".." not in PurePosixPath(target).parts
        and not any(
            ord(character) < 32 or ord(character) == 127 for character in target
        )
        and isinstance(options, str)
        for target, options in value.items()
    )


def configured_tmpfs_records(value):
    """Preserve declarations separately from observed mounts; omit unknown options."""
    records = []
    for target, options in sorted(as_dict(value).items()):
        entries = [item.strip() for item in options.split(",") if item.strip()]
        selected = [item for item in entries if SAFE_TMPFS_OPTION.fullmatch(item)]
        records.append(
            {
                "target": target,
                "options": selected,
                "redacted_option_count": len(entries) - len(selected),
            }
        )
    return records


def container_record(raw):
    """Select recovery metadata; deliberately omit environment and command data."""
    config = as_dict(raw.get("Config"))
    labels = as_dict(config.get("Labels"))
    host_config = as_dict(raw.get("HostConfig"))
    state = as_dict(raw.get("State"))
    restart = as_dict(host_config.get("RestartPolicy"))
    compose = {key: as_text(labels.get(label)) for key, label in COMPOSE_LABELS.items()}
    files = as_text(labels.get("com.docker.compose.project.config_files"))
    compose["config_files"] = [item for item in files.split(",") if item]
    mounts = []
    for mount in as_list(raw.get("Mounts")):
        if not isinstance(mount, dict):
            continue
        mounts.append(
            {
                "type": as_text(mount.get("Type")),
                "source": as_text(mount.get("Source")),
                "target": as_text(mount.get("Destination")),
                "read_only": mount.get("RW") is False,
                "volume_name": as_text(mount.get("Name")),
                "propagation": as_text(mount.get("Propagation")),
            }
        )
    networks = []
    for name, endpoint in sorted(
        as_dict(as_dict(raw.get("NetworkSettings")).get("Networks")).items()
    ):
        endpoint = as_dict(endpoint)
        ipam = as_dict(endpoint.get("IPAMConfig"))
        networks.append(
            {
                "name": name,
                "ipv4_address": as_text(endpoint.get("IPAddress")),
                "ipv6_address": as_text(endpoint.get("GlobalIPv6Address")),
                "mac_address": as_text(endpoint.get("MacAddress")),
                "requested_ipv4_address": as_text(ipam.get("IPv4Address")),
                "requested_ipv6_address": as_text(ipam.get("IPv6Address")),
            }
        )
    return {
        "id": as_text(raw.get("Id")),
        "name": as_text(raw.get("Name")).lstrip("/"),
        "state": as_text(state.get("Status")),
        "running": state.get("Running") is True,
        "image": as_text(config.get("Image")),
        "image_id": as_text(raw.get("Image")),
        "compose": compose,
        "restart_policy": {
            "name": as_text(restart.get("Name")),
            "maximum_retry_count": restart.get("MaximumRetryCount", 0),
        },
        "configured_tmpfs": configured_tmpfs_records(host_config.get("Tmpfs")),
        "mounts": mounts,
        "networks": networks,
    }


def volume_record(raw):
    """Keep volume identity while withholding driver credentials and mount options."""
    patterns = {"type": "|".join(sorted(SAFE_FILESYSTEM_TYPES))}
    options, redacted = selected_options(raw.get("Options"), patterns)
    return {
        "name": as_text(raw.get("Name")),
        "driver": as_text(raw.get("Driver")),
        "mountpoint": as_text(raw.get("Mountpoint")),
        "scope": as_text(raw.get("Scope")),
        "options": options,
        "redacted_option_keys": redacted,
    }


def network_record(raw):
    """Keep topology without exporting arbitrary network-driver configuration."""
    options, redacted = selected_options(raw.get("Options"), SAFE_NETWORK_OPTIONS)
    ipam = as_dict(raw.get("IPAM"))
    configs = []
    for config in as_list(ipam.get("Config")):
        config = as_dict(config)
        selected = {}
        for key, output in (
            ("Subnet", "subnet"),
            ("IPRange", "ip_range"),
            ("Gateway", "gateway"),
        ):
            value = as_text(config.get(key))
            if not value:
                continue
            try:
                ipaddress.ip_network(value, strict=False)
            except ValueError:
                continue
            selected[output] = value
        configs.append(selected)
    return {
        "id": as_text(raw.get("Id")),
        "name": as_text(raw.get("Name")),
        "driver": as_text(raw.get("Driver")),
        "scope": as_text(raw.get("Scope")),
        "internal": raw.get("Internal") is True,
        "enable_ipv6": raw.get("EnableIPv6") is True,
        "compose_project": as_text(
            as_dict(raw.get("Labels")).get("com.docker.compose.project")
        ),
        "options": options,
        "redacted_option_keys": redacted,
        "ipam_driver": as_text(ipam.get("Driver")),
        "ipam_config": configs,
        "redacted_ipam_option_keys": sorted(as_dict(ipam.get("Options"))),
    }


def docker_objects(runner, kind, transform):
    """List all objects, including stopped containers and unused volumes."""
    command = ["docker", kind, "ls", "--quiet"]
    if kind == "container":
        command.extend(["--all", "--no-trunc"])
    listing = runner.text(command, f"docker.{kind}.list")
    if listing is None:
        return []
    records = []
    for identifier in listing.splitlines():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", identifier):
            runner.error(f"docker.{kind}.list", "invalid_identifier")
            continue
        raw = runner.json(
            ["docker", kind, "inspect", identifier], f"docker.{kind}.inspect"
        )
        if raw is None:
            continue
        if not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], dict):
            runner.error(f"docker.{kind}.inspect", "invalid_structure")
            continue
        if not valid_docker_object(raw[0], kind):
            runner.error(f"docker.{kind}.inspect", "incomplete_metadata")
            continue
        records.append(transform(raw[0]))
    return sorted(records, key=lambda value: value.get("name", ""))


def valid_docker_object(raw, kind):
    """Reject incomplete records rather than silently reporting an empty success."""
    if not as_text(raw.get("Name")):
        return False
    if kind != "container":
        return bool(as_text(raw.get("Driver")))
    if not all(
        isinstance(raw.get(key), dict) for key in ("Config", "HostConfig", "State")
    ):
        return False
    if not as_text(raw.get("Id")) or not as_text(raw["Config"].get("Image")):
        return False
    if not isinstance(raw.get("Mounts"), list) or not valid_tmpfs_configuration(
        raw["HostConfig"].get("Tmpfs")
    ):
        return False
    return all(
        isinstance(mount, dict)
        and as_text(mount.get("Type"))
        and as_text(mount.get("Destination"))
        and isinstance(mount.get("RW"), bool)
        for mount in raw["Mounts"]
    )


def docker_inventory(runner):
    """Collect Docker metadata while avoiding credential-bearing info fields."""
    info = runner.json(
        [
            "docker",
            "info",
            "--format",
            (
                '{"server_version":{{json .ServerVersion}},'
                '"cgroup_driver":{{json .CgroupDriver}},'
                '"cgroup_version":{{json .CgroupVersion}}}'
            ),
        ],
        "docker.info",
    )
    if info is not None and not isinstance(info, dict):
        runner.error("docker.info", "invalid_structure")
    info = as_dict(info)
    if not all(
        as_text(info.get(key))
        for key in ("server_version", "cgroup_driver", "cgroup_version")
    ):
        runner.error("docker.info", "incomplete_metadata")
    result = {
        "server_version": as_text(info.get("server_version")),
        "cgroup_driver": as_text(info.get("cgroup_driver")),
        "cgroup_version": as_text(info.get("cgroup_version")),
        "containers": docker_objects(runner, "container", container_record),
        "volumes": docker_objects(runner, "volume", volume_record),
        "networks": docker_objects(runner, "network", network_record),
    }
    result["images"] = image_inventory(result["containers"], runner)
    return result


def image_inventory(containers, runner):
    """Record pullable immutable references separately from local image IDs."""
    records = []
    for image_id in sorted({item["image_id"] for item in containers}):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            runner.error("docker.images", "invalid_image_id")
            continue
        digests = runner.json(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                "{{json .RepoDigests}}",
                image_id,
            ],
            "docker.images",
            allow_null=True,
        )
        if digests is not None and not isinstance(digests, list):
            runner.error("docker.images", "invalid_structure")
        valid = [
            value
            for value in as_list(digests)
            if isinstance(value, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}", value)
        ]
        if len(valid) != len(as_list(digests)):
            runner.error("docker.images", "invalid_digest_reference")
        records.append(
            {
                "id": image_id,
                "repo_digests": sorted(valid),
                "registry_digest_available": bool(valid),
            }
        )
    return records


def os_inventory(root, runner):
    """Read only distribution identity from os-release, without shell evaluation."""
    release = {}
    try:
        for line in (root / "etc/os-release").read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition("=")
            if separator and key in {"ID", "VERSION_ID"}:
                values = shlex.split(value)
                release[key] = values[0] if values else ""
    except (OSError, ValueError):
        runner.error("system.os_release", "unreadable_metadata")
    if not release.get("ID") or not release.get("VERSION_ID"):
        runner.error("system.os_release", "incomplete_metadata")
    return {
        "node_name": platform.node(),
        "os_id": release.get("ID", ""),
        "os_version": release.get("VERSION_ID", ""),
        "kernel": platform.release(),
        "architecture": platform.machine(),
        "effective_uid": os.geteuid(),
    }


def unit_file_record(path, root):
    """Hash regular unit files; record symlinks without following their targets."""
    details = path.lstat()
    result = {
        "path": "/" + path.relative_to(root).as_posix(),
        "mode": f"{stat.S_IMODE(details.st_mode):04o}",
        "uid": details.st_uid,
        "gid": details.st_gid,
    }
    if stat.S_ISLNK(details.st_mode):
        result["symlink_target"] = os.readlink(path)
        return result
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise InventoryError("unsupported_unit_file")
        result["sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    return result


def systemd_inventory(root, runner):
    """List enabled units and local definitions without exposing unit contents."""
    raw = runner.text(
        [
            "systemctl",
            "list-unit-files",
            "--type=service,timer",
            "--no-pager",
            "--no-legend",
            "--plain",
            "--full",
        ],
        "systemd.unit_files",
    )
    unit_files = []
    for line in (raw or "").splitlines():
        fields = line.split()
        if len(fields) not in (2, 3) or not re.fullmatch(
            r"\S+\.(service|timer)", fields[0]
        ):
            runner.error("systemd.unit_files", "invalid_structure")
            continue
        unit_files.append(
            {
                "unit": fields[0],
                "state": fields[1],
                "preset": fields[2] if len(fields) == 3 else "",
            }
        )
    files = []
    for directory in (root / "etc/systemd/system", root / "etc/systemd/user"):
        try:
            for path in sorted(directory.rglob("*")):
                drop_in = path.suffix == ".conf" and path.parent.name.endswith(".d")
                if path.suffix not in UNIT_SUFFIXES and not drop_in:
                    continue
                files.append(unit_file_record(path, root))
        except (OSError, InventoryError):
            runner.error("systemd.local_unit_files", "unreadable_metadata")
    return {
        "unit_files": sorted(unit_files, key=lambda value: value["unit"]),
        "enabled_units": sorted(
            [
                unit
                for unit in unit_files
                if unit["state"] in {"enabled", "enabled-runtime"}
            ],
            key=lambda value: value["unit"],
        ),
        "runtime_units": systemd_runtime(runner),
        "local_unit_files": files,
    }


def systemd_runtime(runner):
    """Include active disabled/static services while discarding descriptions."""
    raw = runner.text(
        [
            "systemctl",
            "list-units",
            "--all",
            "--type=service",
            "--no-pager",
            "--no-legend",
            "--plain",
            "--full",
        ],
        "systemd.runtime_units",
    )
    records = []
    for line in (raw or "").splitlines():
        fields = line.lstrip("● ").split(None, 4)
        if len(fields) < 4 or not re.fullmatch(r"\S+\.service", fields[0]):
            runner.error("systemd.runtime_units", "invalid_structure")
            continue
        records.append(dict(zip(("unit", "load", "active", "sub"), fields[:4])))
    return sorted(records, key=lambda value: value["unit"])


def directory_metadata(path, root, runner):
    """Enumerate regular files and links without following symlink directories."""
    records = []
    try:
        with os.scandir(path) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                records.extend(directory_metadata(entry_path, root, runner))
            else:
                records.append(unit_file_record(entry_path, root))
    except (OSError, InventoryError):
        runner.error("cron.files", "unreadable_metadata")
    return records


def cron_inventory(root, runner):
    """Record cron file existence and hashes without reading commands into output."""
    locations = []
    records = []
    paths = (
        "etc/crontab",
        "etc/anacrontab",
        "etc/cron.d",
        "etc/cron.hourly",
        "etc/cron.daily",
        "etc/cron.weekly",
        "etc/cron.monthly",
        "var/spool/cron",
    )
    for relative in paths:
        path = root / relative
        location = {"path": "/" + relative, "present": False}
        try:
            metadata = path.lstat()
            location["present"] = True
            if stat.S_ISDIR(metadata.st_mode):
                records.extend(directory_metadata(path, root, runner))
            else:
                records.append(unit_file_record(path, root))
        except FileNotFoundError:
            pass
        except (OSError, InventoryError):
            runner.error("cron.files", "unreadable_metadata")
        locations.append(location)
    return {
        "locations": locations,
        "files": sorted(records, key=lambda item: item["path"]),
    }


def filesystem_source(value):
    """Omit URI-style mount sources that may contain embedded credentials."""
    value = as_text(value)
    if "@" in value or "://" in value:
        return "<redacted>"
    return value


def filesystem_identity(mount):
    """Select only backing identity fields from a mount-table entry."""
    return {
        "mount_target": mount["target"],
        "mount_source": filesystem_source(mount.get("source")),
        "fstype": as_text(mount.get("fstype")),
        "uuid": as_text(mount.get("uuid")),
    }


def filesystem_mapping(path, candidates):
    """Keep tied mount-table rows ambiguous rather than guessing the active layer."""
    longest = max(len(item["target"]) for item in candidates)
    identities = [
        filesystem_identity(mount)
        for mount in candidates
        if len(mount["target"]) == longest
    ]
    identities.sort(key=lambda item: json.dumps(item, sort_keys=True))
    record = {"path": path, "mapped": True, "ambiguous": len(identities) > 1}
    if record["ambiguous"]:
        record["mount_target"] = identities[0]["mount_target"]
        record["mount_candidates"] = identities
    else:
        record.update(identities[0])
    return record


def filesystem_inventory(docker, runner):
    """Associate paths with the local mount table without walking NFS directories."""
    raw = runner.json(
        ["findmnt", "--json", "--list", "--output", "TARGET,SOURCE,FSTYPE,UUID"],
        "filesystems",
    )
    if raw is not None and not isinstance(raw, dict):
        runner.error("filesystems", "invalid_structure")
    mounts = as_list(as_dict(raw).get("filesystems"))
    paths = {"/"}
    for container in docker["containers"]:
        paths.update(
            mount["source"]
            for mount in container["mounts"]
            if mount["type"] == "bind" and mount["source"].startswith("/")
        )
    paths.update(
        volume["mountpoint"]
        for volume in docker["volumes"]
        if volume["mountpoint"].startswith("/")
    )
    records = []
    for path in sorted(paths):
        candidates = [
            mount
            for mount in mounts
            if isinstance(mount, dict)
            and as_text(mount.get("target")).startswith("/")
            and PurePosixPath(path).is_relative_to(mount["target"])
        ]
        if not candidates:
            if raw is not None:
                runner.error("filesystems", "path_not_mapped")
            records.append({"path": path, "mapped": False})
            continue
        records.append(filesystem_mapping(path, candidates))
    return records


def package_inventory(runner):
    """Record installed package names and versions, never repository credentials."""
    if shutil.which("dpkg-query"):
        manager = "dpkg"
        command = [
            "dpkg-query",
            "-W",
            "-f=${binary:Package}\t${Version}\t${db:Status-Abbrev}\n",
        ]
    elif shutil.which("rpm"):
        manager = "rpm"
        command = ["rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}-%{RELEASE}.%{ARCH}\n"]
    else:
        runner.error("packages", "package_manager_unavailable")
        return {"manager": "", "items": []}
    output = runner.text(command, "packages")
    items = []
    for line in (output or "").splitlines():
        fields = line.split("\t")
        if len(fields) < 2 or (
            manager == "dpkg" and (len(fields) != 3 or not fields[2].startswith("ii"))
        ):
            continue
        items.append({"name": fields[0], "version": fields[1]})
    return {"manager": manager, "items": sorted(items, key=lambda value: value["name"])}


def collect_inventory(host, runner=None, system_root=Path("/")):
    """Collect explicit metadata; completeness never implies successful recovery."""
    if host not in HOSTS:
        raise InventoryError("unknown_host")
    runner = runner or CommandRunner()
    docker = docker_inventory(runner)
    report = {
        "schema_version": SCHEMA_VERSION,
        "report_type": "host_inventory",
        "managed_by": "ygg-recovery",
        "sensitivity": "private",
        "host": host,
        "captured_at": datetime.now(UTC).isoformat(),
        "system": os_inventory(system_root, runner),
        "docker": docker,
        "filesystems": filesystem_inventory(docker, runner),
        "systemd": systemd_inventory(system_root, runner),
        "cron": cron_inventory(system_root, runner),
        "packages": package_inventory(runner),
        "limitations": [
            "Metadata inventory only; application state and recoverability are not verified.",
            "Credentials, environments, commands and configuration contents are excluded.",
            "Driver options marked redacted require a separately reviewed private source.",
            "Per-user systemd definitions under home directories are not enumerated.",
            "Filesystem mapping uses mount-table prefixes and does not resolve source symlinks.",
            "Configured tmpfs targets do not establish the effective container mount type.",
            "Equal-target mount-table layers remain ambiguous without effective mount evidence.",
        ],
    }
    report["errors"] = runner.errors
    report["complete"] = not runner.errors
    return report


def open_private_parent(path):
    """Open/create a private report directory without traversing symlinks."""
    if ".." in path.parts:
        raise InventoryError("unsafe_output_path")
    path = path.absolute()
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parent.parts[1:]:
            try:
                os.mkdir(part, mode=0o700, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=descriptor,
            )
            os.close(descriptor)
            descriptor = child
        metadata = os.fstat(descriptor)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise InventoryError("output_directory_must_be_owned_and_0700")
        return descriptor
    except (OSError, InventoryError):
        os.close(descriptor)
        raise


def write_private_report(report, path):
    """Atomically write a mode-0600 report in a dedicated mode-0700 directory."""
    document = {
        "report_type": "recovery_report",
        **report,
        "managed_by": "ygg-recovery",
    }
    path = Path(path)
    descriptor = open_private_parent(path)
    temporary = ".inventory-" + secrets.token_hex(12)
    try:
        try:
            previous = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            previous = None
        if previous is not None and (
            not stat.S_ISREG(previous.st_mode)
            or previous.st_uid != os.geteuid()
            or stat.S_IMODE(previous.st_mode) != 0o600
            or previous.st_nlink != 1
        ):
            raise InventoryError("unsafe_existing_output")
        if previous is not None:
            previous_descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            with os.fdopen(previous_descriptor, "r", encoding="utf-8") as handle:
                try:
                    existing = json.load(handle)
                except (ValueError, UnicodeError) as exc:
                    raise InventoryError(
                        "existing_output_is_not_a_recovery_report"
                    ) from exc
            if not isinstance(existing, dict) or (
                existing.get("managed_by") != "ygg-recovery"
                or existing.get("report_type") != document["report_type"]
                or existing.get("host") != document.get("host")
            ):
                raise InventoryError(
                    "existing_output_is_not_a_matching_recovery_report"
                )
        file_descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=descriptor,
        )
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        try:
            os.unlink(temporary, dir_fd=descriptor)
        except FileNotFoundError:
            pass
        os.close(descriptor)


def summary(report, saved):
    """Return counts suitable for logs; keep all host details in the private file."""
    docker = report["docker"]
    return {
        "schema_version": SCHEMA_VERSION,
        "complete": report["complete"],
        "recovery_verified": False,
        "report_saved": saved,
        "containers": len(docker["containers"]),
        "running_containers": sum(item["running"] for item in docker["containers"]),
        "volumes": len(docker["volumes"]),
        "networks": len(docker["networks"]),
        "local_unit_files": len(report["systemd"]["local_unit_files"]),
        "errors": len(report["errors"]),
    }


def main(argv=None):
    """Collect local read-only evidence and optionally save a private report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=HOSTS, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        report = collect_inventory(args.host)
        if args.output is not None:
            write_private_report(report, args.output)
    except InventoryError as exc:
        print(json.dumps({"complete": False, "error": str(exc)}))
        return 2
    except OSError:
        print(json.dumps({"complete": False, "error": "output_unavailable"}))
        return 2
    except (KeyError, TypeError, ValueError):
        print(json.dumps({"complete": False, "error": "invalid_inventory_metadata"}))
        return 2
    print(json.dumps(summary(report, args.output is not None), sort_keys=True))
    return 0 if report["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
