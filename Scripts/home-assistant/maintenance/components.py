"""Read-only inventory and drift validation for Home Assistant custom components."""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath

BASE = "custom_components"
PROVIDERS = ("marketplace", "hacs")


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def read_store(path):
    """Read an optional HA Store file without following a symlink."""
    if not path.exists() and not path.is_symlink():
        return {}
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Non-regular storage entry")
    return json.loads(path.read_text())["data"]


def installed_repositories(config):
    """Project only installed integration records from supported store schemas."""
    for provider in PROVIDERS:
        storage = config / ".storage" / f"{provider}.repositories"
        if storage.exists() or storage.is_symlink():
            break
    records = read_store(storage)
    if not isinstance(records, dict):
        raise ValueError("Unexpected community repository metadata")
    result = {}
    for key, row in records.items():
        domain = row.get("domain")
        if row.get("category") != "integration" or row.get("installed") is not True:
            continue
        if not isinstance(domain, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", domain):
            raise ValueError("Installed repository lacks an integration domain")
        if domain in result:
            raise ValueError("Multiple installed repository records for a domain")
        result[domain] = {
            "provider": provider,
            "id": str(key),
            "repository": row.get("full_name"),
            "release": row.get("version_installed"),
            "commit": row.get("installed_commit"),
        }
    return result


def _link_target(path, root):
    """Resolve HA's /config symlinks against the inspected or restored tree."""
    link = os.readlink(path)
    if link.startswith(f"/config/{BASE}/"):
        target = root / link.removeprefix(f"/config/{BASE}/")
    else:
        target = path.parent / link
    try:
        resolved = target.resolve(strict=True)
        return link, resolved if resolved.is_relative_to(root) else None
    except (OSError, RuntimeError):
        return link, None


def _manifest(directory):
    path = directory / "manifest.json"
    if not path.exists() and not path.is_symlink():
        return {}
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Non-regular integration manifest")
    data = json.loads(path.read_text())
    return {
        key: data.get(key)
        for key in ("domain", "version", "documentation", "issue_tracker")
    }


def _cached(name):
    return name == "__pycache__" or name.endswith((".pyc", ".pyo"))


def component_tree(path, root):
    """Fingerprint code, resources, links and modes without importing code."""
    rows = []
    permissions = []
    unsafe = []
    paths = {}

    def visit(entry):
        info = entry.lstat()
        mode = stat.S_IMODE(info.st_mode)
        relative = entry.relative_to(path).as_posix()
        if stat.S_ISLNK(info.st_mode):
            kind = "link"
            payload, target = _link_target(entry, root)
            if target is None:
                unsafe.append(relative)
        elif stat.S_ISDIR(info.st_mode):
            kind = "directory"
            payload = None
        elif stat.S_ISREG(info.st_mode):
            kind = "file"
            with entry.open("rb") as stream:
                payload = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            kind = "unsupported"
            payload = None
            unsafe.append(relative)
        if kind != "link" and mode & 0o7022:
            unsafe.append(relative)
        rows.append((relative, kind, payload))
        permissions.append((relative, kind, mode, info.st_uid, info.st_gid))
        if kind != "directory":
            paths[relative] = (kind, payload)
        if kind == "directory":
            for child in sorted(entry.iterdir()):
                if not _cached(child.name):
                    visit(child)

    visit(path)
    kind = rows[0][1]
    result = {
        "kind": kind,
        "tree_sha256": _digest(rows),
        "permissions_sha256": _digest(permissions),
        "root_permissions": list(permissions[0][2:]),
        "unsafe_paths": sorted(set(unsafe)),
        "paths": paths,
    }
    if kind == "directory":
        result.update(_manifest(path))
    elif kind == "link":
        result["target"], target = _link_target(path, root)
        if target and target.is_dir():
            result.update(_manifest(target))
    return result


def observe(config):
    """Observe every installed item and matching local store metadata."""
    root = config / BASE
    if not root.is_dir():
        return {"entries": {}, "stores": installed_repositories(config)}
    if root.is_symlink():
        raise ValueError("The custom components root is a symlink")
    return {
        "entries": {
            path.name: component_tree(path, root)
            for path in sorted(root.iterdir())
            if not _cached(path.name)
        },
        "stores": installed_repositories(config),
    }


def _release_matches_manifest(item, store):
    version = item.get("version")
    release = store.get("release")
    commit = store.get("commit")
    if not all(isinstance(s, str) and s for s in (version, release, commit)):
        return False
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        return False
    return release.removeprefix("v") == version.removeprefix("v") or release == commit


def _store_identity(row):
    repository = row.get("repository")
    return row.get("id"), repository.casefold() if isinstance(repository, str) else None


def compare_components(approved, current, managed):
    """Keep package lifecycle observations separate from unexplained changes."""
    if approved.get("schema") != 1 or not isinstance(approved.get("entries"), dict):
        raise ValueError("Unsupported or incomplete custom component inventory")
    inventory = approved["entries"]
    entries = current["entries"]
    stores = current["stores"]
    owned = {}
    for name, fingerprint in managed.items():
        path = PurePosixPath(name)
        if path.parts[0] == BASE:
            owned.setdefault(path.parts[1], {})[
                path.relative_to(PurePosixPath(*path.parts[:2])).as_posix()
            ] = (
                "file",
                fingerprint,
            )
    problems = {}
    lifecycle = {}
    observations = {}
    # Installed metadata without a tree is still relevant to reconciliation.
    for name in sorted(
        inventory.keys() | entries.keys() | stores.keys() | owned.keys()
    ):
        expected = inventory.get(name)
        found = entries.get(name)
        actual_store = stores.get(name)
        issues = problems.setdefault(name, [])
        if expected is None:
            issues.append("absent from approved inventory")
        if found is None:
            issues.append("installed component or artifact missing")
        if not expected or not found:
            continue
        category = expected.get("ownership")
        observations[name] = {
            key: found.get(key) for key in ("kind", "version", "tree_sha256")
        }
        if found.get("unsafe_paths"):
            issues.append("unsafe ownership modes, special files, or links")
        for field in ("kind", "domain", "root_permissions"):
            if found.get(field) != expected.get(field):
                issues.append(f"{field} differs")
        if name in owned or category == "repository":
            if category != "repository" or name not in owned or actual_store:
                issues.append("repository ownership conflict")
            if {k: tuple(v) for k, v in found["paths"].items()} != owned.get(name):
                issues.append("repository-managed paths or bytes differ")
        elif category == "community":
            prior = expected.get("store", {})
            if (
                not actual_store
                or None in _store_identity(prior)
                or (_store_identity(actual_store) != _store_identity(prior))
            ):
                issues.append("installed community repository identity differs")
            elif any(
                actual_store[key] != prior.get(key) for key in ("release", "commit")
            ):
                unchanged_tree = all(
                    found[key] == expected.get(key)
                    for key in ("tree_sha256", "permissions_sha256")
                )
                matching_new_release = (
                    actual_store["release"] != prior.get("release")
                    and actual_store["commit"] != prior.get("commit")
                    and _release_matches_manifest(found, actual_store)
                )
                if unchanged_tree or matching_new_release:
                    lifecycle[name] = {
                        "previous": prior,
                        "installed": actual_store,
                        "permissions_changed": found["permissions_sha256"]
                        != expected["permissions_sha256"],
                    }
                else:
                    issues.append(
                        "new community revision lacks a matching release and manifest"
                    )
        elif category == "alias":
            parent = expected.get("parent")
            if (
                parent not in inventory
                or inventory[parent].get("ownership") != "community"
            ):
                issues.append("unknown community alias parent")
            if found.get("target") != expected.get("target") or actual_store:
                issues.append("community alias target or owner differs")
        elif category != "unmanaged" or actual_store:
            issues.append("unmanaged ownership conflict")

        if name not in lifecycle:
            if found["permissions_sha256"] != expected.get("permissions_sha256"):
                issues.append("file permissions or ownership differ")
            if category in ("unmanaged", "community") and (
                found["tree_sha256"] != expected.get("tree_sha256")
            ):
                issues.append(
                    "installed bytes changed without an approved community release"
                )
    return {
        "unexpected": {name: issues for name, issues in problems.items() if issues},
        "lifecycle_updates": lifecycle,
        "observed": observations,
    }


def main():
    """Inspect an isolated tree or verify its exact approved recovery contents."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--verify-inventory", type=Path)
    args = parser.parse_args()
    current = observe(args.config.resolve(strict=True))
    if args.verify_inventory is None:
        print(json.dumps(current))
        return 0
    approved = json.loads(args.verify_inventory.read_text())
    if approved.get("schema") != 1:
        raise ValueError("Unsupported custom component inventory")
    expected = approved["entries"]
    changes = []
    for name in sorted(
        expected.keys() | current["entries"].keys() | current["stores"].keys()
    ):
        item = current["entries"].get(name, {})
        reference = expected.get(name, {})
        if (
            item.get("tree_sha256") != reference.get("tree_sha256")
            or item.get("permissions_sha256") != reference.get("permissions_sha256")
            or current["stores"].get(name) != reference.get("store")
            or not item
            or not reference
            or item["unsafe_paths"]
        ):
            changes.append(name)
    print(
        json.dumps(
            {
                "items_verified": len(expected) - len(set(changes) & expected.keys()),
                "mismatches": changes,
            }
        )
    )
    return int(bool(changes))


if __name__ == "__main__":
    raise SystemExit(main())
