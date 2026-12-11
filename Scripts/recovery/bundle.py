"""Assemble the exact private inputs for an isolated recovery installation."""

import argparse
import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from bootstrap import (
    PLATFORMS,
    Blocked,
    checked_path,
    install_plan,
    materialize,
    read_private,
    require,
    run,
    sha256,
    unique_pairs,
    verify_backup_owner,
)

KIT_FAMILIES = {"binaries", "credentials", "network"}


def protected_directory(path):
    """Require a private directory owned by the operator running assembly."""
    require(path.is_absolute() and path.resolve() == path, "INPUT_SYMLINK")
    metadata = path.stat()
    require(
        stat.S_ISDIR(metadata.st_mode)
        and metadata.st_uid == os.geteuid()
        and stat.S_IMODE(metadata.st_mode) == 0o700,
        "INPUT_DIRECTORY_MODE",
    )


def load_profile(repo, revision, role):
    """Read the selected profile from the reviewed private source revision."""
    protected_directory(repo)
    require(re.fullmatch(r"[a-f0-9]{40}", revision), "INVALID_PRIVATE_REVISION")
    git = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo))
    require(
        run(*git, "rev-parse", "--show-toplevel").strip() == str(repo)
        and run(*git, "rev-parse", "HEAD").strip() == revision,
        "PRIVATE_REVISION_MISMATCH",
    )
    require(
        not run(
            *git,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            "recovery/bootstrap",
            "recovery/host-evidence",
        ).strip(),
        "PRIVATE_INPUTS_DIRTY",
    )
    relative = f"recovery/bootstrap/{role}.json"
    try:
        run(*git, "cat-file", "-e", f"{revision}:{relative}")
    except subprocess.CalledProcessError as error:
        raise Blocked("PRIVATE_PROFILE_UNTRACKED") from error
    payload = read_private(repo, relative)
    profile = json.loads(payload, object_pairs_hook=unique_pairs)
    require(
        profile["version_schema"] == 1 and profile["role"] == role,
        "ROLE_MISMATCH",
    )
    verify_backup_owner(profile)
    return profile


def input_origins(profile):
    """Resolve bundle names using the existing private repository layout."""
    origins = {}
    for item in profile["files"]:
        if "source" in item:
            require("input" not in item, "AMBIGUOUS_BUNDLE_SOURCE")
            continue
        path = checked_path(item["input"], False)
        family = path.parts[0]
        if len(path.parts) > 1 and family == "files":
            origin = "captured"
        elif path == Path("restic.json") and profile["role"] == "pleiades":
            origin = "restic"
        elif len(path.parts) > 1 and family in KIT_FAMILIES:
            origin = family
        else:
            raise Blocked("BUNDLE_INPUT_ORIGIN_UNKNOWN")
        digest = item.get("sha256")
        if origin in {"captured", "restic", "binaries"} or digest is not None:
            require(
                isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest),
                "BUNDLE_INPUT_HASH_REQUIRED",
            )
        require(
            path not in origins or origins[path] == (origin, digest),
            "AMBIGUOUS_BUNDLE_SOURCE",
        )
        origins[path] = (origin, digest)
    return origins


def input_location(repo, kit, role, origin, path):
    """Locate a reviewed captured input or one independent kit input."""
    if origin == "captured":
        return repo / "recovery" / "host-evidence" / role, str(path)
    if origin == "restic":
        return repo / "recovery" / "bootstrap", "pleiades-restic.json"
    return kit, str(path)


def collect(profile, repo, kit):
    """Check all declared inputs and return only aggregate missing diagnostics."""
    if kit is not None:
        protected_directory(kit)
        require(not inside_checkout(kit), "KIT_INSIDE_SOURCE_CHECKOUT")
    payloads = {}
    required, available, blockers = Counter(), Counter(), Counter()
    for path, (origin, digest) in input_origins(profile).items():
        required[origin] += 1
        root, relative = input_location(repo, kit, profile["role"], origin, path)
        try:
            require(root is not None, "INDEPENDENT_KIT_INPUT_MISSING")
            data = read_private(root, relative)
            require(
                data and (digest is None or sha256(data) == digest),
                "CAPTURE_HASH_MISMATCH",
            )
        except FileNotFoundError:
            blockers["REQUIRED_INPUT_MISSING"] += 1
            continue
        except Blocked as error:
            blockers[str(error)] += 1
            continue
        payloads[path] = data
        available[origin] += 1
    return payloads, {
        "role": profile["role"],
        "required": dict(required),
        "available": dict(available),
        "blockers": dict(blockers),
        "recovery_verified": False,
    }


def inside_checkout(path):
    """Recognize Git roots, including linked worktrees and generated checkouts."""
    for parent in (path, *path.parents):
        marker = parent / ".git"
        if marker.is_file() or marker.is_symlink() or (marker / "HEAD").is_file():
            return True
    return "ygg-compose" in path.parts


def publish(profile, output, payloads):
    """Validate a staged bundle and publish it without replacing an earlier one."""
    require(output.is_absolute() and output.resolve() == output, "OUTPUT_PATH_INVALID")
    protected_directory(output.parent)
    require(not inside_checkout(output), "OUTPUT_INSIDE_SOURCE_CHECKOUT")
    require(set(payloads) == set(input_origins(profile)), "BUNDLE_INPUTS_INCOMPLETE")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(output.parent, flags)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not output.exists(), "BUNDLE_ALREADY_EXISTS")
        with tempfile.TemporaryDirectory(
            prefix=".assemble-", dir=output.parent
        ) as temp:
            bundle = Path(temp) / "bundle"
            bundle.mkdir(mode=0o700)
            for relative, data in payloads.items():
                target = bundle
                for directory in relative.parts[:-1]:
                    target /= directory
                    target.mkdir(mode=0o700, exist_ok=True)
                materialize(
                    target / relative.name, data, 0o600, os.geteuid(), os.getegid()
                )
            install_plan(profile, bundle)
            os.rename(bundle, output)
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main(argv=None):
    """Plan or assemble a restricted bundle without executing host operations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "assemble"))
    parser.add_argument("--private-repo", required=True, type=Path)
    parser.add_argument("--private-revision", required=True)
    parser.add_argument("--role", required=True, choices=PLATFORMS)
    parser.add_argument("--kit", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.private_repo, args.private_revision, args.role)
        payloads, summary = collect(profile, args.private_repo, args.kit)
        if args.command == "assemble" and not summary["blockers"]:
            require(args.output is not None, "BUNDLE_OUTPUT_REQUIRED")
            publish(profile, args.output, payloads)
            summary["assembled"] = True
    except Blocked as error:
        print(json.dumps({"blocked": str(error), "recovery_verified": False}))
        return 2
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        print(
            json.dumps(
                {"blocked": "BUNDLE_OPERATION_FAILED", "recovery_verified": False}
            )
        )
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 2 if summary["blockers"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
