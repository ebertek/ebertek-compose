"""Path, content and ownership checks for Home Assistant configuration."""

import hashlib
import json
import re
from pathlib import PurePosixPath

FORBIDDEN = {
    "secrets.yaml",
    "known_devices.yaml",
    "backups",
    "logs",
    "traces",
    "recovery",
}

EXTENSIONS = {".yaml", ".yml", ".jinja", ".md"}


class ReconciliationError(ValueError):
    """An expected refusal whose message contains no configuration data."""


def require(condition, message):
    """Stop before any write when a required invariant is false."""
    if not condition:
        raise ReconciliationError(message)


def digest(value):
    """Fingerprint file bytes using SHA-256."""
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    """Encode stable JSON for private records and fingerprints."""
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def component_domain(name):
    """Allow only named top-level Python modules and HA manifests in a domain."""
    match = re.fullmatch(
        r"custom_components/([a-z][a-z0-9_]*)/(?:[a-z_][a-z0-9_]*\.py|manifest\.json)",
        name,
    )
    return match[1] if match else None


def safe_name(name):
    """Restrict the bundle to relative configuration paths."""
    parts = PurePosixPath(name).parts
    return (
        parts
        and name == "/".join(parts)
        and bool(re.fullmatch(r"[a-zA-Z0-9 _./-]+", name))
        and all(
            part not in ("/", "..")
            and not part.startswith(".")
            and part.casefold() not in FORBIDDEN
            for part in parts
        )
        and (
            component_domain(name) is not None
            if parts[0] == "custom_components"
            else PurePosixPath(name).suffix in EXTENSIONS
        )
    )


def members(manifest):
    """Validate and sort the exact source allowlist."""
    names = json.loads(manifest)
    require(
        isinstance(names, list)
        and names
        and all(isinstance(n, str) and safe_name(n) for n in names)
        and len(names) == len(set(names)),
        "Invalid allowlist",
    )
    return sorted(names)


def confined(root, name):
    """Resolve a managed relative path without accepting symlinks."""
    parts = PurePosixPath(name).parts
    require(
        parts and not any(part in ("/", "..") for part in parts), "Invalid managed path"
    )
    path = root
    require(not path.is_symlink(), "Symlink used as a managed root")
    for part in PurePosixPath(name).parts:
        path /= part
        require(not path.is_symlink(), "Symlink in a managed path")
    return path


def view(root, names):
    """Read the selected file bytes and preserve missing-file evidence."""
    return {
        name: path.read_bytes() if path.is_file() else None
        for name in names
        if (path := confined(root, name))
    }


def missing_files(root, files):
    """List bundle paths that are outside the allowlist or unsafe."""
    require(
        not root.is_symlink() and root.is_dir(),
        "Bundle files directory is missing or unsafe",
    )
    entries = [p for p in root.rglob("*") if not p.is_dir() or p.is_symlink()]
    return sorted(
        p.relative_to(root).as_posix()
        for p in entries
        if p.is_symlink() or p.relative_to(root).as_posix() not in files
    )


def validate_components(files):
    """Check that each selected custom integration is a complete code bundle."""
    domains = {component_domain(name) for name in files} - {None}
    for domain in sorted(domains):
        root = f"custom_components/{domain}"
        manifest = json.loads(files.get(f"{root}/manifest.json") or b"null")
        require(
            isinstance(manifest, dict)
            and manifest.get("domain") == domain
            and isinstance(manifest.get("version"), str)
            and manifest["version"]
            and f"{root}/__init__.py" in files,
            "Managed component requires its initializer and matching versioned manifest",
        )
    for name, value in files.items():
        if component_domain(name) and name.endswith(".py"):
            try:
                compile(value, name, "exec")
            except SyntaxError as error:
                raise ReconciliationError(
                    "Managed component Python did not compile"
                ) from error


def verify_migration_paths(root, names):
    """Refuse non-file destinations before an approved transaction starts."""
    for name in sorted(names):
        path = confined(root, name)
        require(
            not path.exists() or path.is_file(), "Managed path is not a regular file"
        )
        require(
            all(
                not parent.exists() or parent.is_dir()
                for parent in path.parents
                if parent.is_relative_to(root)
            ),
            "A parent of the managed path is not a directory",
        )
