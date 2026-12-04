"""Stage and reconcile Home Assistant YAML without reformatting it."""

import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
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
RELOAD_REQUIRED = {"configuration.yaml", "custom_templates"}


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
        and PurePosixPath(name).suffix in EXTENSIONS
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
    rel = path.relative_to(top).as_posix()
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


def write(path, content, preserve=False):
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
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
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


def scan(scanner, root):
    """Run a redacted credential scan before exporting or validating."""
    result = command(
        scanner, "dir", str(root), "--redact=100", "--no-banner", "--log-level", "error"
    )
    require(
        result.returncode == 0,
        "Secret scanner did not pass; review privately before continuing",
    )


def validation_mounts(root, dependencies):
    """Mount only the isolated bundle and explicit read-only code dependencies."""
    mounts = ["-v", f"{root}:/config"]
    for dependency in dependencies:
        dependency = dependency.absolute()
        require(
            dependency.is_dir() and dependency.name in {"custom_components", "deps"},
            "Only custom_components and deps can be mounted for validation",
        )
        mounts += ["-v", f"{dependency}:/config/{dependency.name}:ro"]
    return mounts


def isolated(args, source):
    """Run existing checks in the installed image with networking disconnected."""
    require(
        args.editor and args.fixture_secrets,
        "Supply the installed editor checker and inert secrets fixture",
    )
    scopes = [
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
        ("editor", ["-"], args.editor.read_bytes()),
    ]
    if args.prepare_fixtures:
        scopes.insert(
            0, ("fixture preparation", ["-"], args.prepare_fixtures.read_bytes())
        )
    if args.regression:
        scopes.append(("regression", ["-"], args.regression.read_bytes()))
    image = command("docker", "inspect", "--format", "{{.Image}}", args.container)
    require(image.returncode == 0, "Cannot identify the installed Home Assistant image")
    image_id = image.stdout.decode().strip()
    with tempfile.TemporaryDirectory(dir=args.state) as tmp:
        root = Path(tmp)
        snapshot(root, source)
        if args.fixture_dirs:
            for name in json.loads(args.fixture_dirs.read_bytes()):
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
        scan(args.scanner, root)
        write(root / "secrets.yaml", args.fixture_secrets.read_bytes())
        mounts = validation_mounts(root, args.dependency)
        for label, script, stdin in scopes:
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
                image_id,
                *script,
                stdin=stdin,
            )
            bad = label == "configuration" and re.search(
                rb"failed config|invalid config|\berror\b|\bwarning\b|deprecat",
                result.stdout + result.stderr,
                re.IGNORECASE,
            )
            require(
                result.returncode == 0 and not bad,
                f"Isolated {label} validation failed",
            )
            print(f"Isolated {label} validation passed")
    return image_id


def validation_record(revision, source, image):
    """Bind validation to source bytes, revision and local image."""
    return {"revision": revision, "source": fingerprints(source), "image": image}


def prepared(expected, source, live, base, receipt):
    """Build an applicable plan only from matching validation and baseline evidence."""
    revision = expected["revision"]
    require(
        revision and receipt == expected,
        "Validate the exact source revision with the current image first",
    )
    require(
        not base or set(base["files"]) == set(source),
        "Allowlist changes need a separately reviewed baseline migration",
    )
    old = decode(base["files"]) if base else {}
    states = {k: reconcile(old.get(k), source[k], live[k]) for k in source}
    acceptable = {"unchanged", "source-only", "identical-changes", "unbased-identical"}
    require(
        all(v in acceptable for v in states.values()),
        "Missing, unbased, live-only or concurrent content requires review",
    )
    return {
        "revision": revision,
        "source": expected["source"],
        "live": fingerprints(live),
        "baseline": digest(canonical(base)),
        "image": expected["image"],
    }


def restore(live_root, target, expected):
    """Copy approved bytes while checking each current live file."""
    require(
        fingerprints(view(live_root, expected)) == expected,
        "Live files changed since the approved operation",
    )
    for name, data in target.items():
        path = confined(live_root, name)
        current = path.read_bytes()
        require(digest(current) == expected[name], "Concurrent live edit detected")
        if data != current:
            write(path, data, preserve=True)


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
    after = pending["plan"]["source"]
    actual = view(args.live, after)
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
        restore(args.live, before, hashes)
        write_json(baseline_path, pending["baseline"])
        pending_path.unlink()
        print("Restored prior files; run validation and any approved reload")
        return
    require(not pending.get("finalized"), "Transaction already finalized")
    write_json(
        baseline_path,
        {"revision": pending["plan"]["revision"], "files": encode(actual)},
    )
    pending["finalized"] = True
    write_json(pending_path, pending)
    print("Recorded verified deployment baseline")
    return


def apply_plan(args, plan, source, live, base):
    """Show the plan or back up and apply a separately approved transaction."""
    pending_path = args.state / "pending.json"
    approval = digest(canonical(plan))
    changed = sorted(name for name in source if live[name] != source[name])
    if args.operation == "plan" or args.dry_run:
        print(
            json.dumps(
                {
                    "approval_fingerprint": approval,
                    "paths": changed,
                    "source_revision": plan["revision"],
                    "manual_restart_review": any(
                        Path(n).parts[0] in RELOAD_REQUIRED for n in changed
                    ),
                },
                indent=2,
            )
        )
        return
    require(args.approval == approval, "Approval does not match the current plan")
    backup = args.state / (
        "backup-"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid4().hex[:8]
    )
    backup.mkdir(mode=0o700)
    snapshot(backup, live)
    transaction = {
        "id": approval,
        "plan": plan,
        "before": encode(live),
        "baseline": base,
    }
    write_json(backup / "transaction.json", transaction)
    write_json(pending_path, transaction)
    restore(args.live, source, plan["live"])
    print(
        "Copied approved bytes; validate, review active runs, reload and verify before finalize"
    )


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
        base = read_json(args.state / "baseline.json")
        receipt_path = args.state / "validation.json"
        pending = read_json(args.state / "pending.json")
        if args.operation in {"finalize", "rollback"}:
            finish_transaction(args, pending)
            return

        revision, source, extra = bundle(args.source, args.ref)
        if args.operation == "validate":
            require(
                not extra and all(value is not None for value in source.values()),
                "Unexpected or missing bundle files",
            )
            image = isolated(args, source)
            write_json(receipt_path, validation_record(revision, source, image))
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
            if args.operation == "export":
                export(args, live, source, base)
                return
            require(
                not pending or pending.get("finalized"),
                "Previous operation requires verification or rollback",
            )
            image = command(
                "docker", "inspect", "--format", "{{.Image}}", args.container
            )
            require(
                image.returncode == 0,
                "Cannot identify the installed Home Assistant image",
            )
            expected = validation_record(
                revision, source, image.stdout.decode().strip()
            )
            plan = prepared(expected, source, live, base, read_json(receipt_path))
            apply_plan(args, plan, source, live, base)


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
    parser.add_argument("--approval")
    parser.add_argument("--dry-run", action="store_true")
    os.umask(0o077)
    try:
        run(parser.parse_args())
    except ReconciliationError as error:
        print("Stopped: " + str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print("Stopped: " + type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
