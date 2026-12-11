"""Read back an encrypted Healthchecks SQLite snapshot on an isolated host."""

import argparse
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import subprocess
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from bootstrap import (
    HOST_INPUT_ERRORS,
    Blocked,
    materialize,
    read_json,
    report_blocker,
    require,
    revision_check,
    verify_target,
)
from bundle import protected_directory

MAX_PLAINTEXT = 128 * 1024 * 1024
KEY_STATUS = re.compile(
    rb"^\[GNUPG:\] DECRYPTION_KEY ([0-9a-fA-F]{40,64})\b", re.MULTILINE
)


@contextmanager
def protected_file(path):
    """Open one private input without following a symbolic link."""
    require(path.is_absolute() and path.resolve() == path, "PRIVATE_INPUT_PATH_INVALID")
    protected_directory(path.parent)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600,
            "PRIVATE_INPUT_FILE_MODE",
        )
        yield stream
        final = os.fstat(stream.fileno())
        require(
            (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            == (final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns),
            "PRIVATE_INPUT_CHANGED",
        )


def check_gpg(binary, expected):
    """Pin the native GnuPG executable before decrypting."""
    require(
        binary.is_absolute()
        and binary.resolve() == binary
        and binary.is_file()
        and os.access(binary, os.X_OK),
        "GPG_BINARY_UNAVAILABLE",
    )
    with binary.open("rb") as stream:
        require(
            hashlib.file_digest(stream, "sha256").hexdigest() == expected,
            "GPG_HASH_MISMATCH",
        )


def decrypt(args, encrypted, passphrase=None):
    """Decrypt through the pinned binary without creating a plaintext file."""
    command = [
        str(args.gpg),
        "--no-options",
        "--homedir",
        str(args.keyring),
        "--batch",
        "--no-tty",
        "--no-symkey-cache",
        "--status-fd",
        "2",
        "--max-output",
        str(MAX_PLAINTEXT),
        "--output",
        "-",
    ]
    descriptors = ()
    if passphrase is not None:
        descriptors = (passphrase.fileno(),)
        command.extend(
            ("--pinentry-mode", "loopback", "--passphrase-fd", str(descriptors[0]))
        )
    result = subprocess.run(
        [*command, "--decrypt"],
        stdin=encrypted,
        capture_output=True,
        pass_fds=descriptors,
        timeout=120,
        check=False,
    )
    fingerprint = KEY_STATUS.search(result.stderr)
    require(
        result.returncode == 0
        and b"[GNUPG:] DECRYPTION_OKAY" in result.stderr
        and fingerprint is not None,
        "DECRYPTION_FAILED",
    )
    require(
        0 < len(result.stdout) <= MAX_PLAINTEXT
        and result.stdout.startswith(b"SQLite format 3\x00"),
        "SNAPSHOT_FORMAT_INVALID",
    )
    return result.stdout, fingerprint[1].decode("ascii").upper()


def check_snapshot(data, expected_checks):
    """Validate SQLite integrity and read aggregate Healthchecks data in memory."""
    header = data[18:20]
    require(
        len(data) >= 100 and header in {b"\x01\x01", b"\x02\x02"},
        "SNAPSHOT_FORMAT_INVALID",
    )
    # SQLite's deserialize API cannot open a WAL-format header. The producer
    # supplies a self-contained online backup, so normalize the in-memory copy.
    wal_header = header == b"\x02\x02"
    if wal_header:
        data = data[:18] + b"\x01\x01" + data[20:]
    deadline = time.monotonic() + 30
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.deserialize(data)
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        require(
            connection.execute("PRAGMA integrity_check").fetchmany(2) == [("ok",)],
            "SQLITE_INTEGRITY_FAILED",
        )
        tables = {
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            )
        }
        require(
            {"api_check", "django_migrations"} <= tables, "HEALTHCHECKS_SCHEMA_MISSING"
        )
        checks = connection.execute("SELECT COUNT(*) FROM api_check").fetchone()[0]
        migrations = connection.execute(
            "SELECT COUNT(*) FROM django_migrations"
        ).fetchone()[0]
        require(migrations > 0, "HEALTHCHECKS_SCHEMA_MISSING")
        require(
            expected_checks is None or checks == expected_checks, "CHECK_COUNT_MISMATCH"
        )
        return {
            "sqlite_integrity": "ok",
            "sqlite_wal_header_normalized": wal_header,
            "tables": len(tables),
            "checks": checks,
            "migration_records": migrations,
        }


def readback(args):
    """Verify one escrowed recovery point on the independently identified VM."""
    revision_check(args.source_revision)
    target = read_json(args.target)
    machine_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    verify_target("hc", target, socket.gethostname(), machine_id)
    protected_directory(args.keyring)
    protected_directory(args.output.parent)
    require(
        not args.output.exists() and not args.output.is_symlink(),
        "NEW_PRIVATE_REPORT_REQUIRED",
    )
    check_gpg(args.gpg, args.gpg_sha256)
    started = time.monotonic()
    with protected_file(args.artifact) as encrypted:
        require(
            hashlib.file_digest(encrypted, "sha256").hexdigest()
            == args.artifact_sha256,
            "ARTIFACT_HASH_MISMATCH",
        )
        encrypted.seek(0)
        if args.passphrase_file:
            with protected_file(args.passphrase_file) as secret:
                plaintext, key = decrypt(args, encrypted, secret)
        else:
            plaintext, key = decrypt(args, encrypted)
    result = check_snapshot(plaintext, args.expect_check_count)
    report = {
        "schema_version": 1,
        "report_type": "isolated_healthchecks_readback",
        "source_revision": args.source_revision,
        "target": target,
        "captured_at": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "artifact_sha256": args.artifact_sha256,
        "gpg_sha256": args.gpg_sha256,
        "decryption_subkey": key,
        "readback": result,
        "application_started": False,
        "recovery_verified": False,
    }
    encoded = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
    materialize(args.output, encoded, 0o600, os.geteuid(), os.getegid())


def main(argv=None):
    """Run offline SQLite readback and emit only a bounded terminal status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--artifact", required=True, type=Path)
    parser.add_argument("--artifact-sha256", required=True)
    parser.add_argument("--gpg", required=True, type=Path)
    parser.add_argument("--gpg-sha256", required=True)
    parser.add_argument("--keyring", required=True, type=Path)
    parser.add_argument("--passphrase-file", type=Path)
    parser.add_argument("--expect-check-count", type=int)
    parser.add_argument("--output", required=True, type=Path)
    try:
        readback(parser.parse_args(argv))
    except Blocked as error:
        return report_blocker(str(error))
    except (*HOST_INPUT_ERRORS, sqlite3.Error):
        return report_blocker("READBACK_INPUT_OR_DATABASE_UNAVAILABLE")
    print(json.dumps({"healthchecks_readback": "verified", "recovery_verified": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
