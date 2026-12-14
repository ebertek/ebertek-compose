"""Stage and reconcile explicitly owned Home Assistant configuration files."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path, PurePosixPath
from uuid import uuid4

FORBIDDEN = {
    "secrets.yaml",
    "known_devices.yaml",
    "backups",
    "logs",
    "traces",
    "recovery",
}
EXTENSIONS = {".yaml", ".yml", ".jinja", ".md"}
RELOAD_REQUIRED = {"configuration.yaml", "custom_templates", "custom_components"}
VALIDATION_FILES = {
    "editor": "check-editor-compatibility.py",
    "fixture_secrets": "secrets.fixture.yaml",
    "fixture_dirs": "directories.json",
    "prepare_fixtures": "prepare-fixtures.py",
    "regression": "check-local-patches.py",
}
VALIDATION_CHECKS = [
    "secret scan",
    "fixture preparation",
    "configuration",
    "editor",
    "regression",
]
DEPENDENCY_DIRS = ("custom_components", "deps")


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


def read_json(path, default=None):
    """Read an optional private JSON record."""
    return json.loads(path.read_bytes()) if path.is_file() else default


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


def command(*args, stdin=None, timeout=180):
    """Capture subprocess output without echoing diagnostics."""
    return subprocess.run(
        args, input=stdin, capture_output=True, check=False, timeout=timeout
    )


def git(path, *args):
    """Read Git metadata or blobs from the selected source."""
    result = command("git", "-C", str(path), *args)
    require(result.returncode == 0, "Git could not read the selected source")
    return result.stdout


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


def bundle(path, ref=None):
    """Read a staged tree or the exact blobs at an immutable Git revision."""
    if ref is None:
        manifest = confined(path, "allowlist.json").read_bytes()
        names = members(manifest)
        return None, view(path / "files", names), missing_files(path / "files", names)
    top = Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").strip()))
    rel = path.resolve().relative_to(top).as_posix()
    revision = (
        git(top, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        .decode()
        .strip()
    )
    prefix = rel + "/" if rel != "." else ""
    manifest = git(top, "show", f"{revision}:{prefix}allowlist.json")
    files = {name: None for name in members(manifest)}
    listing = git(top, "ls-tree", "-r", "-z", revision, "--", prefix + "files/")
    unexpected = []
    for row in listing.split(b"\0"):
        if not row:
            continue
        attributes, raw_path = row.split(b"\t", 1)
        name = os.fsdecode(raw_path)[len(prefix + "files/") :]
        if attributes.split()[0] != b"100644" or name not in files:
            unexpected.append(name)
        else:
            files[name] = git(top, "show", f"{revision}:{os.fsdecode(raw_path)}")
    return revision, files, sorted(unexpected)


def fingerprints(files):
    """Map each path to its content hash or missing marker."""
    return {k: digest(v) if v is not None else None for k, v in sorted(files.items())}


def encode(files):
    """Serialize private rollback and baseline file bytes losslessly."""
    return {
        k: base64.b64encode(v).decode() if v is not None else None
        for k, v in files.items()
    }


def decode(files):
    """Recover the original bytes from a private record."""
    return {
        k: base64.b64decode(v, validate=True) if v is not None else None
        for k, v in files.items()
    }


def reconcile(base, source, live):
    """Classify a source/live pair relative to deployed bytes."""
    if source is None or live is None:
        return "missing"
    if base is None:
        return "unbased-identical" if source == live else "unbased-different"
    if source == live:
        return "unchanged" if source == base else "identical-changes"
    if live == base:
        return "source-only"
    if source == base:
        return "live-only"
    return "concurrent"


def write(path, content, preserve=False, before_replace=None):
    """Replace one file atomically and sync its parent directory."""
    mode = uid = gid = None
    if preserve:
        old = path.stat(follow_symlinks=False)
        require(stat.S_ISREG(old.st_mode), "Managed live path is not a regular file")
        mode, uid, gid = stat.S_IMODE(old.st_mode), old.st_uid, old.st_gid
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            if preserve:
                if (uid, gid) != (os.geteuid(), os.getegid()):
                    os.fchown(out.fileno(), uid, gid)
                os.fchmod(out.fileno(), mode)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            if before_replace is not None:
                before_replace()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    sync_directory(path.parent)


def sync_directory(path):
    """Persist changes to directory entries."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    """Persist a private JSON record atomically."""
    write(path, canonical(value))


@contextmanager
def private_state(path):
    """Require a restricted operator-owned directory and serialize commands."""
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.geteuid()
        and st.st_mode & 0o077 == 0,
        "State directory must be private and owned by the operator",
    )
    with (path / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def snapshot(root, files):
    """Copy only the supplied configuration bytes into a private tree."""
    for name, value in files.items():
        require(value is not None, "Missing file cannot be staged")
        path = confined(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        write(path, value)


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


def scan(scanner, root):
    """Run a redacted credential scan before exporting or validating."""
    result = command(
        scanner, "dir", str(root), "--redact=100", "--no-banner", "--log-level", "error"
    )
    require(
        result.returncode == 0,
        "Secret scanner did not pass; review privately before continuing",
    )


def inspect_target(args):
    """Identify the container and its local writable config bind mount."""
    result = command("docker", "inspect", "--type", "container", args.container)
    require(result.returncode == 0, "Cannot inspect Home Assistant container")
    (container,) = json.loads(result.stdout)
    live = args.live.resolve(strict=True)
    mounts = [m for m in container["Mounts"] if m["Destination"] == "/config"]
    require(
        len(mounts) == 1
        and mounts[0]["Type"] == "bind"
        and mounts[0]["RW"]
        and Path(mounts[0]["Source"]).resolve(strict=True) == live
        and not any(
            m["Destination"].startswith("/config/") for m in container["Mounts"]
        )
        and live.is_dir(),
        "Live directory must match the container's writable /config bind mount",
    )
    info = live.stat()
    return {
        "container": container["Id"],
        "image": container["Image"],
        "path": str(live),
        "device": info.st_dev,
        "inode": info.st_ino,
    }, container["State"]["Status"]


def check_target(args, expected, *, stopped=False):
    """Require the same target, with Home Assistant stopped before file writes."""
    target, status = inspect_target(args)
    require(target == expected, "Live target changed since the approved operation")
    require(
        not stopped or status == "exited",
        "Stop Home Assistant before changing live files",
    )


def validation_assets(source, revision, overrides=None):
    """Read validation code and fixtures from the reviewed bundle commit."""
    require(revision, "Validation requires a reviewed Git revision")
    top = Path(os.fsdecode(git(source, "rev-parse", "--show-toplevel").strip()))
    folder = (source.resolve().relative_to(top) / "validation").as_posix()
    listing = git(top, "ls-tree", "-r", "-z", revision, "--", folder + "/")
    blobs = {}
    for row in listing.split(b"\0"):
        if row:
            attributes, path = row.split(b"\t", 1)
            if attributes.startswith(b"100644 blob "):
                blobs[os.fsdecode(path)] = attributes.rsplit(b" ", 1)[-1].decode()
    assets = {}
    for key, name in VALIDATION_FILES.items():
        blob = blobs.get(f"{folder}/{name}")
        require(blob, "Reviewed revision must contain all validation files")
        assets[key] = git(top, "cat-file", "blob", blob)
        override = getattr(overrides, key, None)
        require(
            not override or override.read_bytes() == assets[key],
            "Supplied validation file differs from the reviewed revision",
        )
    return assets


def dependency_paths(args, live):
    """Select the installed code directories under the verified config mount."""
    paths = {}
    for name in DEPENDENCY_DIRS:
        path = confined(live, name)
        if path.exists():
            require(path.is_dir(), "Installed dependency must be a directory")
            paths[name] = path
    require(
        all(p.resolve(strict=True) in paths.values() for p in args.dependency),
        "Use only installed dependencies under the verified config mount",
    )
    return paths


def dependency_link(root, name, path):
    """Validate a link against the dependency's path inside the container."""
    raw_target = os.readlink(path)
    target = PurePosixPath(raw_target)
    if target.is_absolute():
        mount = PurePosixPath("/config") / name
        require(
            target.is_relative_to(mount), "Dependency link points outside its mount"
        )
        target = target.relative_to(mount)
    else:
        target = path.parent.relative_to(root) / target
    require(".." not in target.parts, "Dependency link contains parent traversal")
    destination = confined(root, target.as_posix())
    mode = destination.lstat().st_mode
    require(
        (stat.S_ISDIR(mode) or stat.S_ISREG(mode))
        and not path.is_relative_to(destination),
        "Dependency link has an unsupported target",
    )
    return {"link": raw_target}


def dependency_entry(root, name, path):
    """Fingerprint a directory, regular file or contained dependency link."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode):
        return None
    if stat.S_ISLNK(mode):
        return dependency_link(root, name, path)
    require(stat.S_ISREG(mode), "Unsupported validation dependency entry")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def dependency_hashes(paths):
    """Fingerprint dependency contents and link targets without dereferencing links."""
    result = {}
    for name, root in paths.items():
        entries = {}
        for directory, dirs, files in os.walk(
            root, followlinks=False, onerror=raise_walk_error
        ):
            parent = Path(directory)
            for entry in dirs + files:
                path = parent / entry
                key = path.relative_to(root).as_posix()
                entries[key] = dependency_entry(root, name, path)
        result[name] = digest(canonical(entries))
    return result


def raise_walk_error(error):
    """Abort dependency hashing when a directory cannot be read."""
    raise error


def dependency_mounts(directory, dependencies, expected, components=None):
    """Stage installed dependencies, then overlay the reviewed component changes."""
    staged = {name: directory / name for name in dependencies}
    mounts = []
    for name, path in staged.items():
        shutil.copytree(dependencies[name], path, symlinks=True)
    require(
        dependency_hashes(staged) == expected,
        "Installed dependencies changed while staging validation",
    )
    if components:
        root = staged.setdefault("custom_components", directory / "custom_components")
        root.mkdir(exist_ok=True)
        for name, value in components.items():
            path = confined(directory, name)
            if value is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                write(path, value)
    for name, path in staged.items():
        mounts += ["-v", f"{path}:/config/{name}:ro"]
    return mounts


def run_isolated_check(label, script, stdin, mounts, image):
    """Run one sandboxed check and keep its diagnostic output private."""
    result = command(
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        f"{os.geteuid()}:{os.getegid()}",
        *mounts,
        "--entrypoint",
        "python",
        image,
        *script,
        stdin=stdin,
    )
    bad = label == "configuration" and re.search(
        rb"failed config|invalid config|\berror\b|\bwarning\b|deprecat",
        result.stdout + result.stderr,
        re.IGNORECASE,
    )
    require(result.returncode == 0 and not bad, f"Isolated {label} validation failed")
    print(f"Isolated {label} validation passed")


def isolated(args, source, assets, dependencies, receipt):
    """Run all checks using reviewed inputs and a private dependency snapshot."""
    scopes = [
        ("fixture preparation", ["-"], assets["prepare_fixtures"]),
        (
            "configuration",
            [
                "-m",
                "homeassistant",
                "--script",
                "check_config",
                "--config",
                "/config",
                "--fail-on-warnings",
            ],
            None,
        ),
        ("editor", ["-"], assets["editor"]),
        ("regression", ["-"], assets["regression"]),
    ]
    with tempfile.TemporaryDirectory(dir=args.state) as tmp:
        root = Path(tmp) / "config"
        root.mkdir()
        snapshot(root, source)
        components = {
            name: data for name, data in source.items() if component_domain(name)
        }
        components.update(dict.fromkeys(receipt.get("obsolete_components", ())))
        for name in json.loads(assets["fixture_dirs"]):
            parts = PurePosixPath(name).parts
            require(
                parts
                and name == "/".join(parts)
                and all(
                    part not in {"/", ".."} and not part.startswith(".")
                    for part in parts
                ),
                "Invalid synthetic directory",
            )
            confined(root, name).mkdir(parents=True, exist_ok=True)
        # Scan reviewed source only; installed dependencies may contain private files.
        scan(args.scanner, root)
        if (root / "custom_components").exists():
            shutil.rmtree(root / "custom_components")
        write(root / "secrets.yaml", assets["fixture_secrets"])
        mounts = ["-v", f"{root}:/config"]
        mounts += dependency_mounts(
            Path(tmp), dependencies, receipt["dependencies"], components
        )
        for label, script, stdin in scopes:
            run_isolated_check(label, script, stdin, mounts, receipt["target"]["image"])


def validation_record(revision, source, target, assets, dependencies, obsolete=()):
    """Bind a full validation pass to its exact inputs and live target."""
    return {
        "revision": revision,
        "source": fingerprints(source),
        "target": target,
        "assets": fingerprints(assets),
        "dependencies": dependencies,
        "obsolete_components": sorted(obsolete),
        "checks": VALIDATION_CHECKS,
    }


def prepared(expected, source, live, base, receipt, *, options=None):
    """Build an applicable plan only from matching validation and baseline evidence."""
    revision = expected["revision"]
    require(
        revision and receipt == expected,
        "Validate the exact source revision with the current image first",
    )
    old_names = set(base["files"]) if base else set()
    additions_enabled = getattr(options, "allow_additions", False)
    added = (
        set(source) - old_names
        if base
        else {name for name in source if additions_enabled and component_domain(name)}
    )
    removed = old_names - set(source)
    require(
        not removed
        or (
            removed == set(expected.get("obsolete_components", ()))
            and getattr(options, "allow_component_removals", False)
        ),
        "Allowlist removals need explicit reviewed component removal approval",
    )
    require(
        not base or base.get("live") == live_identity(expected["target"]),
        "Baseline belongs to a different live directory",
    )
    old = decode(base["files"]) if base else {}
    repair = {
        name
        for name in old.keys() & source.keys()
        if component_domain(name)
        and live[name] is None
        and old[name] == source[name]
        and getattr(options, "repair_missing_components", False)
    }
    require(
        all(live[name] in (None, old[name]) for name in removed),
        "Obsolete managed component file has an unrelated edit",
    )
    states = {k: reconcile(old.get(k), source[k], live[k]) for k in source}
    acceptable = {"unchanged", "source-only", "identical-changes", "unbased-identical"}
    require(
        all(
            state in acceptable or name in added | repair and state == "missing"
            for name, state in states.items()
        ),
        "Missing, unbased, live-only or concurrent content requires review",
    )
    live_root = Path(expected["target"]["path"])
    for name in sorted(added | repair | removed):
        path = confined(live_root, name)
        require(not path.exists() or path.is_file(), "Added path is not a regular file")
        require(
            all(
                not parent.exists() or parent.is_dir()
                for parent in path.parents
                if parent.is_relative_to(live_root)
            ),
            "A parent of the added path is not a directory",
        )
    return {
        "additions": sorted(added),
        "obsolete_components": sorted(removed),
        "repairs": sorted(repair),
        "revision": revision,
        "source": expected["source"],
        "live": fingerprints(live),
        "baseline": digest(canonical(base)),
        "target": expected["target"],
        "validation": digest(canonical(expected)),
    }


def live_identity(target):
    """Keep the live directory baseline usable after a container recreation."""
    return {key: target[key] for key in ("path", "device", "inode")}


def restore(args, live_target, target, expected):
    """Copy approved bytes while checking each current live file."""
    live_root = Path(live_target["path"])
    require(
        fingerprints(view(live_root, expected)) == expected,
        "Live files changed since the approved operation",
    )
    for name, data in target.items():
        path = confined(live_root, name)
        require(
            not path.exists() or path.is_file(),
            "Managed live path is not a regular file",
        )
        current = path.read_bytes() if path.is_file() else None
        current_hash = digest(current) if current is not None else None
        require(current_hash == expected[name], "Concurrent live edit detected")
        if data == current:
            continue

        def recheck(name=name, path=path, current=current):
            check_target(args, live_target, stopped=True)
            require(
                confined(live_root, name) == path
                and (
                    path.read_bytes() == current
                    if current is not None
                    else not path.exists()
                ),
                "Concurrent live edit detected",
            )

        if data is None:
            recheck()
            path.unlink()
            sync_directory(path.parent)
        elif current is None:
            recheck()
            create_private_file(live_root, path, data, recheck)
        else:
            write(path, data, preserve=True, before_replace=recheck)


def create_private_file(root, path, content, recheck):
    """Create an added file without replacing an intervening live path."""
    parent = root
    for part in path.relative_to(root).parts[:-1]:
        child = parent / part
        if not child.exists():
            child.mkdir(mode=0o700)
            owner = parent.stat()
            actual = child.stat()
            if (owner.st_uid, owner.st_gid) != (actual.st_uid, actual.st_gid):
                os.chown(child, owner.st_uid, owner.st_gid)
            sync_directory(parent)
        parent = child
    owner = parent.stat()
    with tempfile.NamedTemporaryFile(dir=parent, delete=False) as out:
        temp = Path(out.name)
        try:
            if (owner.st_uid, owner.st_gid) != (os.geteuid(), os.getegid()):
                os.fchown(out.fileno(), owner.st_uid, owner.st_gid)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            recheck()
            os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    sync_directory(parent)


def display_merge(args, base, source, live):
    """Write three-way review material privately without changing either tree."""
    require(
        base and args.output,
        "Three-way diff requires a baseline and private output path",
    )
    require(
        args.output.parent == args.state,
        "Diff output must be written directly in the private state directory",
    )
    with tempfile.TemporaryDirectory(dir=args.state) as folder:
        root = Path(folder)
        old = decode(base["files"])
        output = root / "comparison"
        output.mkdir(mode=0o700)
        for name in source.keys() & old.keys():
            if source[name] == live[name] or None in (
                source[name],
                live[name],
                old[name],
            ):
                continue
            for label, contents in (
                ("live", live[name]),
                ("base", old[name]),
                ("source", source[name]),
            ):
                write(root / label, contents)
            result = command(
                "git",
                "merge-file",
                "-p",
                "-L",
                "live",
                "-L",
                "baseline",
                "-L",
                "source",
                str(root / "live"),
                str(root / "base"),
                str(root / "source"),
            )
            require(0 <= result.returncode <= 127, "Three-way comparison failed")
            snapshot(output, {name: result.stdout})
            lines = unified_diff(
                live[name].decode().splitlines(keepends=True),
                result.stdout.decode().splitlines(keepends=True),
                fromfile="live/" + name,
                tofile="review/" + name,
            )
            snapshot(output, {name + ".diff": "".join(lines).encode()})
            print(f"{name}: {'conflicts' if result.returncode else 'review candidate'}")
        require(not args.output.exists(), "Use a new private diff output path")
        output.replace(args.output)


def export(args, live, source, base):
    """Stage scanned GUI changes outside the source and live trees."""
    require(
        args.output and base,
        "Export requires a baseline and a separate empty staging directory",
    )
    old = decode(base["files"])
    require(set(old) == set(source), "Allowlist changes need baseline migration first")
    states = {name: reconcile(old[name], source[name], live[name]) for name in live}
    require(
        all(
            v in {"unchanged", "live-only", "identical-changes"}
            for v in states.values()
        ),
        "Resolve non-live changes before exporting",
    )
    if args.dry_run:
        print(f"Dry run: would export {len(live)} allowlisted files")
        return
    require(
        args.output.parent == args.state and not args.output.exists(),
        "Export destination must be new and directly under the private state directory",
    )
    with tempfile.TemporaryDirectory(dir=args.state) as tmp:
        snapshot(Path(tmp), live)
        scan(args.scanner, tmp)
        args.output.mkdir(mode=0o700)
        snapshot(args.output, live)
    print(f"Staged {len(live)} files; review them in the private source worktree")


def finish_transaction(args, pending):
    """Finalize or roll back the fingerprinted pending transaction."""
    baseline_path = args.state / "baseline.json"
    pending_path = args.state / "pending.json"
    require(
        pending and pending["id"] == args.approval,
        "Approval does not match the recorded operation",
    )
    target = pending["plan"].get("target")
    require(target, "Legacy transaction requires manual recovery from its backup")
    check_target(args, target)
    desired = pending["plan"]["source"]
    after = desired | dict.fromkeys(pending["plan"].get("obsolete_components", ()))
    actual = view(Path(target["path"]), after)
    hashes = fingerprints(actual)
    before = decode(pending["before"])
    if args.operation == "rollback":
        prior = fingerprints(before)
        require(
            all(hashes[n] in (after[n], prior[n]) for n in after),
            "Live files contain an unrelated edit; manual three-way rollback required",
        )
    else:
        require(hashes == after, "Live files changed after apply")
    if args.dry_run:
        print("Dry run: matching transaction and live fingerprints")
        return
    if args.operation == "rollback":
        check_target(args, target, stopped=hashes != prior)
        restore(args, target, before, hashes)
        write_json(baseline_path, pending["baseline"])
        pending_path.unlink()
        sync_directory(args.state)
        print("Restored prior files; run validation and any approved reload")
        return
    require(not pending.get("finalized"), "Transaction already finalized")
    write_json(
        baseline_path,
        {
            "revision": pending["plan"]["revision"],
            "files": encode({name: actual[name] for name in desired}),
            "live": live_identity(target),
        },
    )
    pending["finalized"] = True
    write_json(pending_path, pending)
    print("Recorded verified deployment baseline")
    return


def apply_plan(args, plan, source, live, base):
    """Show the plan or back up and apply a separately approved transaction."""
    pending_path = args.state / "pending.json"
    approval = digest(canonical(plan))
    desired = source | dict.fromkeys(plan.get("obsolete_components", ()))
    changed = sorted(name for name in desired if live[name] != desired[name])
    noop = not changed and base is not None and base["revision"] == plan["revision"]
    if args.operation == "plan" or args.dry_run:
        print(
            json.dumps(
                {
                    "approval_fingerprint": approval,
                    "paths": changed,
                    "allowlist_additions": plan["additions"],
                    "obsolete_managed_components": plan.get("obsolete_components", ()),
                    "missing_component_repairs": plan.get("repairs", ()),
                    "result": "NOOP" if noop else "review",
                    "source_revision": plan["revision"],
                    "live_target": plan["target"]["path"],
                    "requires_stopped_container": bool(changed),
                    "manual_restart_review": any(
                        Path(n).parts[0] in RELOAD_REQUIRED for n in changed
                    ),
                },
                indent=2,
            )
        )
        return
    if noop:
        print("NOOP: adopted revision and managed files already match")
        return
    require(args.approval == approval, "Approval does not match the current plan")
    check_target(args, plan["target"], stopped=bool(changed))
    backup = args.state / (
        "backup-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    )
    backup.mkdir(mode=0o700)
    snapshot(backup, {name: data for name, data in live.items() if data is not None})
    transaction = {
        "id": approval,
        "plan": plan,
        "before": encode(live),
        "baseline": base,
    }
    write_json(backup / "transaction.json", transaction)
    write_json(pending_path, transaction)
    restore(args, plan["target"], desired, plan["live"])
    print("Recorded approved transaction; verify live configuration before finalize")


def status_summary(revision, source, live, base, extra):
    """Summarize differences without printing file contents."""
    old = decode(base["files"]) if base else {}
    return {
        "deployed_revision": base["revision"] if base else None,
        "selected_revision": revision,
        "unexpected_source": extra,
        "removed_from_allowlist": sorted(old.keys() - source.keys()),
        "files": {
            name: reconcile(old.get(name), data, live[name])
            for name, data in source.items()
        },
    }


def run(args):
    """Dispatch the selected reconciliation operation under the state lock."""
    require(
        not any(
            args.state.resolve().is_relative_to(root.resolve())
            for root in (args.source, args.live)
        ),
        "Keep private reconciliation state outside source and live trees",
    )
    with private_state(args.state):
        receipt_path = args.state / "validation.json"
        if args.operation == "validate":
            require(not args.dry_run, "Validation has no dry-run mode")
            if receipt_path.exists():
                receipt_path.unlink()
                sync_directory(args.state)
        base = read_json(args.state / "baseline.json")
        pending = read_json(args.state / "pending.json")
        if args.operation in {"finalize", "rollback"}:
            finish_transaction(args, pending)
            return

        revision, source, extra = bundle(args.source, args.ref)
        if args.operation in {"validate", "plan", "apply"}:
            require(
                not extra and all(value is not None for value in source.values()),
                "Unexpected or missing bundle files",
            )
            target = inspect_target(args)[0]
            live_root = Path(target["path"])
            assets = validation_assets(args.source, revision, args)
            dependencies = dependency_paths(args, live_root)
            validate_components(source)
            removed = set(base["files"]) - set(source) if base else set()
            require(
                all(component_domain(name) for name in removed),
                "Allowlist removals need a separately reviewed baseline migration",
            )
            expected = validation_record(
                revision,
                source,
                target,
                assets,
                dependency_hashes(dependencies),
                removed,
            )
            if args.operation == "validate":
                isolated(args, source, assets, dependencies, expected)
                check_target(args, target)
                require(
                    dependency_hashes(dependency_paths(args, live_root))
                    == expected["dependencies"],
                    "Installed dependencies changed during validation",
                )
                write_json(receipt_path, expected)
                return
            require(
                not pending or pending.get("finalized"),
                "Previous operation requires verification or rollback",
            )
            live = view(live_root, set(source) | removed)
            require(
                not base
                or not (source.keys() - base["files"].keys())
                or getattr(args, "allow_additions", False),
                "Allowlist changes need a separately reviewed baseline migration",
            )
            plan = prepared(
                expected, source, live, base, read_json(receipt_path), options=args
            )
            apply_plan(args, plan, source, live, base)
            return

        live = view(args.live, source)
        if args.operation == "status":
            status = status_summary(revision, source, live, base, extra)
            status["pending"] = bool(pending and not pending.get("finalized"))
            print(json.dumps(status, indent=2))
        elif args.operation == "diff":
            display_merge(args, base, source, live)
        else:
            require(
                not extra and all(value is not None for value in source.values()),
                "Unexpected or missing bundle files",
            )
            export(args, live, source, base)


def main():
    """Parse operator options and report safe failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=(
            "status",
            "diff",
            "export",
            "validate",
            "plan",
            "apply",
            "finalize",
            "rollback",
        ),
    )
    for name in ("live", "source", "state"):
        parser.add_argument(
            "--" + name, required=True, type=lambda s: Path(s).absolute()
        )
    for name in (
        "output",
        "editor",
        "fixture-secrets",
        "fixture-dirs",
        "prepare-fixtures",
        "regression",
    ):
        parser.add_argument("--" + name, type=lambda s: Path(s).absolute())
    parser.add_argument("--dependency", action="append", type=Path, default=[])
    parser.add_argument(
        "--ref", help="fixed Git revision; omit only to inspect a staged bundle"
    )
    parser.add_argument("--container", default="hass")
    parser.add_argument("--scanner", default="gitleaks")
    parser.add_argument(
        "--allow-additions",
        action="store_true",
        help="Permit a reviewed additive allowlist migration for plan and apply",
    )
    parser.add_argument(
        "--allow-component-removals",
        action="store_true",
        help="Permit deleting obsolete paths from the adopted component allowlist",
    )
    parser.add_argument(
        "--repair-missing-components",
        action="store_true",
        help="Permit restoring missing component files with unchanged adopted bytes",
    )
    parser.add_argument("--approval")
    parser.add_argument("--dry-run", action="store_true")
    os.umask(0o077)
    args = parser.parse_args()
    if (
        args.allow_additions
        or args.allow_component_removals
        or args.repair_missing_components
    ) and args.operation not in {"plan", "apply"}:
        parser.error("Managed file migration options apply to plan and apply only")
    try:
        run(args)
    except ReconciliationError as error:
        print("Stopped: " + str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print("Stopped: " + type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
