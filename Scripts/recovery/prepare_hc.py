"""Install a reviewed, offline RPM closure on an isolated hc recovery target."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

from bootstrap import (
    HOST_INPUT_ERRORS,
    Blocked,
    checked_path,
    load_target,
    materialize,
    platform_check,
    read_json,
    read_private,
    report_blocker,
    require,
    revision_check,
    run,
    sha256,
    storage_check,
    unique_pairs,
)
from bundle import inside_checkout, protected_directory

RPM_FORMAT = r"%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}"
PACKAGE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+~:-]*")


def package_identity(row):
    """Validate the RPM identity pinned by the independent lock."""
    values = tuple(row[key] for key in ("name", "evr", "arch"))
    require(
        all(PACKAGE_TOKEN.fullmatch(value) for value in values), "RPM_IDENTITY_INVALID"
    )
    return values


def rpm_file(base, relative, digest=None):
    """Hash a private RPM without following a symbolic link."""
    path = checked_path(relative, False)
    require(
        path.parts[0] == "rpms" and len(path.parts) == 2 and path.suffix == ".rpm",
        "RPM_PATH_INVALID",
    )
    parent = base / path.parent
    protected_directory(parent)
    path = parent / path.name
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(metadata.st_mode)
            and metadata.st_uid == os.geteuid()
            and stat.S_IMODE(metadata.st_mode) == 0o600,
            "RPM_FILE_MODE",
        )
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
        require(digest is None or actual == digest, "RPM_HASH_MISMATCH")
        final = os.fstat(stream.fileno())
        require(
            (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
            )
            == (
                final.st_dev,
                final.st_ino,
                final.st_size,
                final.st_mtime_ns,
                final.st_ctime_ns,
            ),
            "RPM_CHANGED",
        )
    return path, actual


def signed_identity(path):
    """Use the host's approved RPM trust roots to verify the package header."""
    try:
        run("rpmkeys", "--define", "_pkgverify_level all", "--checksig", str(path))
    except subprocess.CalledProcessError as error:
        raise Blocked("RPM_SIGNATURE_UNTRUSTED") from error
    return tuple(run("rpm", "-qp", "--qf", RPM_FORMAT, str(path)).strip().split("\t"))


def catalog(profile, media, architecture):
    """Generate a deterministic lock from a separately prepared RPM closure."""
    protected_directory(media)
    require(not inside_checkout(media), "RPM_MEDIA_INSIDE_SOURCE_CHECKOUT")
    protected_directory(media / "rpms")
    require(
        isinstance(architecture, str) and PACKAGE_TOKEN.fullmatch(architecture),
        "RPM_ARCH_REQUIRED",
    )
    rows = []
    names = set()
    for candidate in sorted((media / "rpms").glob("*.rpm")):
        relative = str(candidate.relative_to(media))
        path, digest = rpm_file(media, relative)
        name, evr, arch = signed_identity(path)
        row = {
            "file": relative,
            "sha256": digest,
            "name": name,
            "evr": evr,
            "arch": arch,
        }
        package_identity(row)
        require(
            name not in names and arch in {architecture, "noarch"},
            "RPM_CATALOG_CONFLICT",
        )
        rows.append(row)
        names.add(name)
    require(set(profile["packages"]) <= names, "RPM_LOCK_INCOMPLETE")
    lock = {
        "version_schema": 1,
        "role": "hc",
        "os_version": profile["version"],
        "architecture": architecture,
        "packages": rows,
    }
    data = (json.dumps(lock, indent=2, sort_keys=True) + "\n").encode()
    materialize(media / "package-lock.json", data, 0o600, os.geteuid(), os.getegid())
    return {
        "role": "hc",
        "rpm_inputs": len(rows),
        "package_lock_sha256": sha256(data),
        "recovery_verified": False,
    }


def installed_rpm(name, expected):
    """Classify a missing RPM and reject a different installed identity."""
    try:
        actual = run("rpm", "-q", "--qf", RPM_FORMAT + "\n", "--", name).splitlines()
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    require(actual == ["\t".join(expected)], "INSTALLED_RPM_DIFFERS")
    return True


def pending_packages(profile, lock, media):
    """Verify local signatures, identity and profile coverage before DNF runs."""
    require(
        lock["version_schema"] == 1
        and lock["role"] == "hc"
        and lock["os_version"] == profile["version"]
        and lock["architecture"] == os.uname().machine,
        "RPM_LOCK_TARGET_MISMATCH",
    )
    packages = {}
    pending = []
    relative_paths = set()
    for row in lock["packages"]:
        identity = package_identity(row)
        name = identity[0]
        require(
            name not in packages and row["file"] not in relative_paths, "DUPLICATE_RPM"
        )
        require(identity[2] in {lock["architecture"], "noarch"}, "WRONG_RPM_ARCH")
        relative_paths.add(row["file"])
        require(re.fullmatch(r"[a-f0-9]{64}", row["sha256"]), "RPM_HASH_REQUIRED")
        path, _ = rpm_file(media, row["file"], row["sha256"])
        require(signed_identity(path) == identity, "RPM_IDENTITY_MISMATCH")
        packages[name] = identity
        if not installed_rpm(name, identity):
            pending.append(str(path))
    require(set(profile["packages"]) <= set(packages), "RPM_LOCK_INCOMPLETE")
    return packages, pending


def install_packages(pending):
    """Install verified local RPMs while leaving every network repo disabled."""
    if pending:
        run(
            "dnf",
            "--disablerepo=*",
            "--setopt=localpkg_gpgcheck=1",
            "--setopt=install_weak_deps=False",
            "--setopt=obsoletes=0",
            "--assumeyes",
            "install",
            *pending,
            timeout=600,
        )


def prepare(args):
    """Check isolated target identity and provision only the approved RPM closure."""
    revision_check(args.source_revision)
    profile = read_json(args.profile)
    require(profile["version_schema"] == 1 and profile["role"] == "hc", "ROLE_MISMATCH")
    if args.command == "catalog":
        return catalog(profile, args.media, args.architecture)
    require(args.target and args.lock_sha256, "TARGET_AND_RPM_LOCK_HASH_REQUIRED")
    target = load_target("hc", args.target)
    platform_check({**profile, "packages": []})
    storage_check(profile, target)
    data = read_private(args.media, "package-lock.json")
    require(sha256(data) == args.lock_sha256, "RPM_LOCK_HASH_MISMATCH")
    lock = json.loads(data, object_pairs_hook=unique_pairs)
    packages, pending = pending_packages(profile, lock, args.media)
    if args.command == "install":
        install_packages(pending)
        require(
            all(installed_rpm(name, identity) for name, identity in packages.items()),
            "RPM_PROVISION_INCOMPLETE",
        )
    return {
        "role": "hc",
        "rpm_inputs": len(packages),
        "pending_before": len(pending),
        "package_lock_sha256": args.lock_sha256,
        "recovery_verified": False,
    }


def main(argv=None):
    """Verify or install local recovery RPMs on the isolated rehearsal host."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("catalog", "plan", "install"))
    parser.add_argument("--target", type=Path)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--media", required=True, type=Path)
    parser.add_argument("--lock-sha256")
    parser.add_argument("--architecture")
    try:
        print(json.dumps(prepare(parser.parse_args(argv)), sort_keys=True))
    except Blocked as error:
        return report_blocker(str(error))
    except HOST_INPUT_ERRORS:
        return report_blocker("RPM_PREPARATION_FAILED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
