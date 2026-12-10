"""Audit recovery coverage against private inventory and declared evidence.

This command never creates backups, verifies a remote repository, or restores
services. A passing result means the supplied inventory and recorded evidence
meet the policy; it is not an independently performed recovery rehearsal.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from inventory import SAFE_TMPFS_OPTION, InventoryError, write_private_report


class ValidationError(ValueError):
    """An input does not satisfy the explicit recovery schema."""


SOURCE_FIELDS = {
    "backup": {
        "method",
        "consistency_ref",
        "offhost_ref",
        "restore_ref",
        "backup_evidence",
        "restore_evidence",
    },
    "git": {"repository", "path", "revision", "materialize_ref"},
    "external": {"identity", "verify_ref", "evidence"},
    "rebuildable": {"recipe_ref"},
    "host": {"bootstrap_ref"},
    "unknown": {"reason"},
}
BACKUP_METHODS = {
    "application-native",
    "logical-dump",
    "quiesced-copy",
    "filesystem-snapshot",
}


def _object(value, required, optional=()):
    if not isinstance(value, dict):
        raise ValidationError("Expected an object")
    if set(value) - set(required) - set(optional) or set(required) - set(value):
        raise ValidationError("Missing or unknown object fields")


def _text(value):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValidationError("Expected nonempty text")


def _array(value):
    if not isinstance(value, list):
        raise ValidationError("Expected an array")


def _path(value, absolute=True):
    _text(value)
    path = PurePosixPath(value)
    if (
        path.is_absolute() != absolute
        or str(path) != value
        or ".." in path.parts
        or any(char in value for char in "*?[]")
    ):
        raise ValidationError("Expected an exact canonical path")


def _name(value):
    _text(value)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValidationError("Expected an exact resource name")


def _positive_or_null(value):
    if value is not None and (
        not isinstance(value, int) or isinstance(value, bool) or value <= 0
    ):
        raise ValidationError("Age limits must be positive integers or null")


def _version(value):
    if not isinstance(value, int) or isinstance(value, bool) or value != 1:
        raise ValidationError("Unsupported schema version")


def _timestamp(value):
    _text(value)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("Invalid timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError("Timestamp must include a timezone")
    return parsed.astimezone(UTC)


def _evidence_shape(value):
    if value is None:
        return
    _object(value, {"status", "verified_at", "reference"})
    if value["status"] not in {"verified", "unverified"}:
        raise ValidationError("Unknown evidence status")
    _timestamp(value["verified_at"])
    _text(value["reference"])


def _validate_source(source):
    if not isinstance(source, dict):
        raise ValidationError("Expected a source object")
    category = source.get("classification")
    if category not in SOURCE_FIELDS:
        raise ValidationError("Unknown source classification")
    _object(source, {"type", "source", "classification"} | SOURCE_FIELDS[category])
    if source["type"] == "bind":
        _path(source["source"])
    elif source["type"] == "volume":
        _name(source["source"])
    else:
        raise ValidationError("Unknown source type")
    for key in SOURCE_FIELDS[category] - {
        "identity",
        "evidence",
        "backup_evidence",
        "restore_evidence",
    }:
        _text(source[key])
    if category == "backup":
        if source["method"] not in BACKUP_METHODS:
            raise ValidationError("Unknown consistency method")
        _evidence_shape(source["backup_evidence"])
        _evidence_shape(source["restore_evidence"])
    elif category == "git":
        _path(source["path"], absolute=False)
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source["revision"]):
            raise ValidationError("Git provenance needs a full commit ID")
    elif category == "external":
        identity = source["identity"]
        _object(identity, {"mount_source", "fstype", "uuid"})
        _text(identity["mount_source"])
        _text(identity["fstype"])
        if identity["uuid"] is not None:
            _text(identity["uuid"])
        _text(source["verify_ref"])
        _evidence_shape(source["evidence"])


def validate_policy(policy):
    """Reject ambiguous or unsupported policy input without guessing defaults."""
    _object(
        policy,
        {
            "schema_version",
            "host",
            "inventory_max_age_seconds",
            "evidence_max_age_seconds",
            "services",
            "sources",
            "bootstrap",
            "independent_credentials",
        },
    )
    _version(policy["schema_version"])
    if policy["host"] not in {"pleiades", "hc"}:
        raise ValidationError("Unknown host role")
    _positive_or_null(policy["inventory_max_age_seconds"])
    _positive_or_null(policy["evidence_max_age_seconds"])
    _array(policy["services"])
    services = set()
    for service in policy["services"]:
        _object(service, {"project", "service", "images"})
        _name(service["project"])
        _name(service["service"])
        _array(service["images"])
        for image in service["images"]:
            _text(image)
        key = (service["project"], service["service"])
        if key in services or len(set(service["images"])) != len(service["images"]):
            raise ValidationError("Duplicate service or image")
        services.add(key)
    _array(policy["sources"])
    sources = set()
    for source in policy["sources"]:
        _validate_source(source)
        key = (source["type"], source["source"])
        if key in sources:
            raise ValidationError("Duplicate source")
        sources.add(key)
    if policy["bootstrap"] is not None:
        _object(policy["bootstrap"], {"recipe_ref", "evidence"})
        _text(policy["bootstrap"]["recipe_ref"])
        _evidence_shape(policy["bootstrap"]["evidence"])
    credentials = policy["independent_credentials"]
    if credentials is not None:
        _object(
            credentials, {"location_ref", "survives_loss_of_both_hosts", "evidence"}
        )
        _text(credentials["location_ref"])
        if not isinstance(credentials["survives_loss_of_both_hosts"], bool):
            raise ValidationError("Credential independence must be explicit")
        _evidence_shape(credentials["evidence"])


def _validate_inventory_header(inventory):
    _object(
        inventory,
        {
            "schema_version",
            "host",
            "captured_at",
            "complete",
            "errors",
            "sensitivity",
            "system",
            "docker",
            "filesystems",
            "systemd",
            "packages",
        },
        {"managed_by", "report_type", "limitations", "cron"},
    )
    _version(inventory["schema_version"])
    _text(inventory["host"])
    _timestamp(inventory["captured_at"])
    if (
        not isinstance(inventory["complete"], bool)
        or inventory["sensitivity"] != "private"
    ):
        raise ValidationError("Invalid inventory status")
    _array(inventory["errors"])
    _array(inventory["filesystems"])
    if inventory.get("managed_by", "ygg-recovery") != "ygg-recovery":
        raise ValidationError("Unknown inventory producer")
    if inventory.get("report_type", "host_inventory") != "host_inventory":
        raise ValidationError("Wrong report type")
    if "limitations" in inventory:
        _array(inventory["limitations"])
        for limitation in inventory["limitations"]:
            _text(limitation)
    if "cron" in inventory and not isinstance(inventory["cron"], dict):
        raise ValidationError("Invalid cron inventory")
    for key in ("system", "systemd", "packages"):
        if not isinstance(inventory[key], dict):
            raise ValidationError("Missing host inventory")


def _validate_inventory(inventory):
    _validate_inventory_header(inventory)
    docker = inventory["docker"]
    if not isinstance(docker, dict):
        raise ValidationError("Missing Docker inventory")
    for key in ("containers", "volumes", "networks", "images"):
        _array(docker.get(key))
    _validate_images(docker["images"])
    _validate_containers(docker["containers"])
    _validate_volumes(docker["volumes"])
    _validate_filesystems(inventory["filesystems"])


def _validate_images(images):
    image_ids = set()
    for image in images:
        _object(image, {"id", "repo_digests", "registry_digest_available"})
        _text(image["id"])
        _array(image["repo_digests"])
        for digest in image["repo_digests"]:
            _text(digest)
            if not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[a-f0-9]{64}", digest
            ):
                raise ValidationError("Invalid registry digest")
        if (
            image["id"] in image_ids
            or not isinstance(image["registry_digest_available"], bool)
            or image["registry_digest_available"] != bool(image["repo_digests"])
        ):
            raise ValidationError("Invalid image recovery metadata")
        image_ids.add(image["id"])


def _validate_mount(mount):
    if not isinstance(mount, dict):
        raise ValidationError("Invalid mount")
    _text(mount.get("type"))
    _path(mount.get("target"))
    if not isinstance(mount.get("read_only"), bool):
        raise ValidationError("Unknown mount access mode")
    if mount["type"] == "bind":
        _path(mount.get("source"))
    elif mount["type"] == "volume":
        _name(mount.get("volume_name"))


def _validate_containers(containers):
    ids = set()
    for container in containers:
        if not isinstance(container, dict):
            raise ValidationError("Invalid container")
        for key in ("id", "name", "image", "image_id", "state"):
            _text(container.get(key))
        if container["id"] in ids:
            raise ValidationError("Duplicate container")
        ids.add(container["id"])
        if not isinstance(container.get("compose"), dict):
            raise ValidationError("Missing Compose metadata")
        for value in (
            container["compose"].get("project"),
            container["compose"].get("service"),
        ):
            if value is not None and not isinstance(value, str):
                raise ValidationError("Invalid Compose metadata")
        _array(container.get("mounts"))
        for mount in container["mounts"]:
            _validate_mount(mount)
        _validate_configured_tmpfs(container.get("configured_tmpfs", []))


def _validate_configured_tmpfs(items):
    _array(items)
    targets = set()
    for item in items:
        _object(item, {"target", "options", "redacted_option_count"})
        _path(item["target"])
        if item["target"] in targets:
            raise ValidationError("Duplicate configured tmpfs target")
        targets.add(item["target"])
        _array(item["options"])
        for option in item["options"]:
            if not isinstance(option, str) or not SAFE_TMPFS_OPTION.fullmatch(option):
                raise ValidationError("Invalid configured tmpfs option")
        count = item["redacted_option_count"]
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValidationError("Invalid tmpfs option redaction count")


def _validate_volumes(volumes):
    names = set()
    for volume in volumes:
        if not isinstance(volume, dict):
            raise ValidationError("Invalid volume")
        _name(volume.get("name"))
        if volume["name"] in names:
            raise ValidationError("Duplicate volume")
        names.add(volume["name"])


def _validate_filesystems(filesystems):
    filesystem_paths = set()
    for filesystem in filesystems:
        if not isinstance(filesystem, dict):
            raise ValidationError("Invalid filesystem")
        _path(filesystem.get("path"))
        if filesystem["path"] in filesystem_paths:
            raise ValidationError("Duplicate filesystem mapping")
        filesystem_paths.add(filesystem["path"])
        if "ambiguous" in filesystem and not isinstance(filesystem["ambiguous"], bool):
            raise ValidationError("Invalid filesystem ambiguity status")
        if filesystem.get("ambiguous") or "mount_candidates" in filesystem:
            _validate_mount_candidates(filesystem)


def _validate_mount_candidates(filesystem):
    candidates = filesystem.get("mount_candidates")
    _array(candidates)
    if filesystem.get("ambiguous") is not True or len(candidates) < 2:
        raise ValidationError("Inconsistent filesystem ambiguity metadata")
    _path(filesystem.get("mount_target"))
    for candidate in candidates:
        _object(candidate, {"mount_target", "mount_source", "fstype", "uuid"})
        if candidate["mount_target"] != filesystem["mount_target"] or not all(
            isinstance(value, str) for value in candidate.values()
        ):
            raise ValidationError("Invalid filesystem candidate identity")


def _block(report, code, **context):
    digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()[
        :12
    ]
    blocker = {"id": f"{code}-{digest}", "code": code, "context": context}
    if blocker not in report["blockers"]:
        report["blockers"].append(blocker)


def _check_age(report, timestamp, limit, now, category):
    age = (now - _timestamp(timestamp)).total_seconds()
    if age < 0:
        _block(report, "FUTURE_EVIDENCE", subject=category)
    elif limit is not None and age > limit:
        _block(report, "STALE_EVIDENCE", subject=category)


def _check_evidence(report, evidence, limit, now, category):
    if evidence is None or evidence["status"] != "verified":
        _block(report, "EVIDENCE_UNVERIFIED", subject=category)
    else:
        _check_age(report, evidence["verified_at"], limit, now, category)


def _check_sources(report, inventory, policy, now):
    filesystems = {item["path"]: item for item in inventory["filesystems"]}
    volume_paths = {
        item["name"]: item.get("mountpoint") for item in inventory["docker"]["volumes"]
    }
    limit = policy["evidence_max_age_seconds"]
    for source in policy["sources"]:
        subject = f"{source['type']}:{source['source']}"
        category = source["classification"]
        if category == "unknown":
            _block(report, "SOURCE_UNKNOWN", source=subject, reason=source["reason"])
        elif category == "backup":
            for kind in ("backup_evidence", "restore_evidence"):
                _check_evidence(report, source[kind], limit, now, f"{subject}:{kind}")
        elif category == "external":
            _check_evidence(report, source["evidence"], limit, now, subject)
            filesystem_path = (
                volume_paths.get(source["source"])
                if source["type"] == "volume"
                else source["source"]
            )
            observed = filesystems.get(filesystem_path)
            if observed is None:
                _block(report, "EXTERNAL_IDENTITY_MISSING", source=subject)
            elif observed.get("ambiguous"):
                _block(report, "EXTERNAL_IDENTITY_AMBIGUOUS", source=subject)
            elif observed.get("fstype") == "autofs":
                _block(report, "EXTERNAL_IDENTITY_UNVERIFIED", source=subject)
            else:
                identity = {key: observed.get(key) for key in source["identity"]}
                identity["uuid"] = identity["uuid"] or None
                if identity != source["identity"]:
                    _block(report, "EXTERNAL_IDENTITY_MISMATCH", source=subject)


def _check_mounts(report, container, sources, volume_names):
    configured_tmpfs = {
        item["target"] for item in container.get("configured_tmpfs", [])
    }
    for mount in container["mounts"]:
        report["counts"]["mounts"] += 1
        kind = mount["type"]
        if kind == "tmpfs":
            continue
        if mount["target"] in configured_tmpfs:
            _block(
                report,
                "TMPFS_MOUNT_OVERLAP_UNVERIFIED",
                container=container["id"],
                target=mount["target"],
            )
        source = mount.get("volume_name") if kind == "volume" else mount.get("source")
        if kind not in {"bind", "volume"}:
            _block(
                report,
                "MOUNT_TYPE_UNKNOWN",
                container=container["id"],
                target=mount["target"],
            )
        elif (kind, source) not in sources:
            _block(report, "MOUNT_UNDECLARED", type=kind, source=source)
        if kind == "volume" and source not in volume_names:
            _block(report, "VOLUME_INVENTORY_MISSING", volume=source)


def _check_containers(report, inventory, policy):
    services = {(s["project"], s["service"]): s for s in policy["services"]}
    sources = {(s["type"], s["source"]) for s in policy["sources"]}
    volume_names = {volume["name"] for volume in inventory["docker"]["volumes"]}
    images = {image["id"]: image for image in inventory["docker"]["images"]}
    for container in inventory["docker"]["containers"]:
        identity = container["id"]
        compose = container["compose"]
        key = (compose.get("project"), compose.get("service"))
        service = services.get(key)
        image = images.get(container["image_id"])
        digests = set(image["repo_digests"]) if image else set()
        if service is None:
            _block(report, "CONTAINER_UNDECLARED", container=identity)
        elif not ({container["image"], container["image_id"]} | digests) & set(
            service["images"]
        ):
            _block(report, "IMAGE_UNDECLARED", container=identity)
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", container["image_id"]):
            _block(report, "IMAGE_ID_MISSING", container=identity)
        if not digests:
            _block(report, "IMAGE_RECOVERY_UNVERIFIED", container=identity)
        _check_mounts(report, container, sources, volume_names)
    for volume in inventory["docker"]["volumes"]:
        if ("volume", volume["name"]) not in sources:
            _block(report, "VOLUME_UNDECLARED", volume=volume["name"])


def evaluate(inventory, policy, now=None):
    """Return a private report; evaluate only supplied data, never the host."""
    now = now or datetime.now(UTC)
    report = {
        "schema_version": 1,
        "report_type": "coverage",
        "managed_by": "ygg-recovery",
        "sensitivity": "private",
        "evaluated_at": now.isoformat(),
        "assurance": "supplied_inventory_and_recorded_evidence_only",
        "recovery_verified": False,
        "ready": False,
        "counts": {"containers": 0, "mounts": 0, "volumes": 0, "declared_sources": 0},
        "blockers": [],
    }
    for label, validator, data in (
        ("POLICY_INVALID", validate_policy, policy),
        ("INVENTORY_INVALID", _validate_inventory, inventory),
    ):
        try:
            validator(data)
        except (ValidationError, TypeError) as exc:
            _block(report, label, reason=str(exc))
            return report
    report["host"] = policy["host"]
    report["counts"].update(
        containers=len(inventory["docker"]["containers"]),
        volumes=len(inventory["docker"]["volumes"]),
        declared_sources=len(policy["sources"]),
    )
    if inventory["host"] != policy["host"]:
        _block(report, "HOST_MISMATCH")
        return report
    if not inventory["complete"] or inventory["errors"]:
        _block(report, "INVENTORY_INCOMPLETE")
    if not inventory["docker"]["containers"]:
        _block(report, "CONTAINERS_EMPTY")
    for key in ("inventory_max_age_seconds", "evidence_max_age_seconds"):
        if policy[key] is None:
            _block(report, "FRESHNESS_POLICY_UNSET", field=key)
    _check_age(
        report,
        inventory["captured_at"],
        policy["inventory_max_age_seconds"],
        now,
        "inventory",
    )
    bootstrap = policy["bootstrap"]
    if bootstrap is None:
        _block(report, "BOOTSTRAP_UNVERIFIED")
    else:
        _check_evidence(
            report,
            bootstrap["evidence"],
            policy["evidence_max_age_seconds"],
            now,
            "bootstrap",
        )
    credentials = policy["independent_credentials"]
    if credentials is None:
        _block(report, "RECOVERY_CREDENTIALS_MISSING")
    else:
        if not credentials["survives_loss_of_both_hosts"]:
            _block(report, "RECOVERY_CREDENTIALS_NOT_INDEPENDENT")
        _check_evidence(
            report,
            credentials["evidence"],
            policy["evidence_max_age_seconds"],
            now,
            "independent_credentials",
        )
    _check_containers(report, inventory, policy)
    _check_sources(report, inventory, policy, now)
    report["ready"] = not report["blockers"]
    return report


def public_summary(report):
    """Return only counts and opaque blocker IDs suitable for job logs."""
    return {
        "ready": report["ready"],
        "assurance": report["assurance"],
        "recovery_verified": False,
        "counts": report["counts"],
        "blockers": [{"id": b["id"], "code": b["code"]} for b in report["blockers"]],
    }


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("Duplicate JSON key")
        result[key] = value
    return result


def _read_json(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle, object_pairs_hook=_unique_pairs)


def main(argv=None):
    """Run the audit, with private details only in an explicitly named file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.output and args.output.resolve() in {
            args.inventory.resolve(),
            args.policy.resolve(),
        }:
            raise ValidationError("Output cannot replace an input")
        report = evaluate(_read_json(args.inventory), _read_json(args.policy))
        if args.output:
            write_private_report(report, args.output)
    except (OSError, ValueError, UnicodeError, InventoryError):
        print(json.dumps({"ready": False, "error": "INPUT_OR_OUTPUT_INVALID"}))
        return 2
    print(json.dumps(public_summary(report), sort_keys=True))
    if any(
        b["code"] in {"POLICY_INVALID", "INVENTORY_INVALID"} for b in report["blockers"]
    ):
        return 2
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
