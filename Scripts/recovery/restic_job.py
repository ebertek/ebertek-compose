"""Run an adopted Restic systemd job with inputs from a private file."""

import argparse
import datetime
import json
import os
import stat
import subprocess
from pathlib import Path


def checked_file(value, protected=False):
    """Require an absolute path and an actual regular file."""
    path = Path(value)
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Invalid job file")
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or (
        protected and (metadata.st_uid != 0 or metadata.st_mode & 0o077)
    ):
        raise ValueError("Invalid job file")
    return path


def command_for(action, profile):
    """Build the existing owner's job without shell command expansion."""
    command = [str(checked_file(profile["binary"]))]
    if action == "backup":
        sources = profile["sources"]
        if not sources or not all(Path(source).is_absolute() for source in sources):
            raise ValueError("Backup scope missing")
        exclusions = str(checked_file(profile["exclude_file"]))
        return [*command, "backup", "--exclude-file", exclusions, "--", *sources]
    if action == "check":
        return [*command, "check"]
    if action != "prune":
        raise ValueError("Unknown job")
    retention = profile["retention"]
    if set(retention) != {"daily", "weekly", "monthly"} or not all(
        isinstance(count, int) and not isinstance(count, bool) and count > 0
        for count in retention.values()
    ):
        raise ValueError("Retention not approved")
    return [
        *command,
        "forget",
        "--keep-daily",
        str(retention["daily"]),
        "--keep-weekly",
        str(retention["weekly"]),
        "--keep-monthly",
        str(retention["monthly"]),
        "--prune",
    ]


def main(argv=None):
    """Read private references without sourcing a shell configuration."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "check", "prune"))
    parser.add_argument("--profile", required=True)
    args = parser.parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise ValueError("Root required")
        profile = json.loads(checked_file(args.profile, protected=True).read_bytes())
        repository = profile["repository"]
        if not repository.startswith("sftp:") or not repository.isprintable():
            raise ValueError("Repository identity required")
        environment = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "RESTIC_REPOSITORY": repository,
            "RESTIC_PASSWORD_FILE": str(
                checked_file(profile["password_file"], protected=True)
            ),
        }
        cache = os.environ.get("XDG_CACHE_HOME")
        if cache:
            if not Path(cache).is_absolute():
                raise ValueError("Invalid Restic cache path")
            environment["XDG_CACHE_HOME"] = cache
        command = command_for(args.action, profile)
        log_path = Path(profile["logs"][args.action])
        if not log_path.is_absolute() or log_path.parent.resolve() != log_path.parent:
            raise ValueError("Invalid log path")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(log_path, flags, 0o600), "a") as log:
            if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                raise ValueError("Invalid log target")
            log.write(
                f"{datetime.datetime.now(datetime.UTC).isoformat()} {args.action} start\n"
            )
            log.flush()
            result = subprocess.run(
                command,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            )
            finished = datetime.datetime.now(datetime.UTC).isoformat()
            log.write(f"{finished} {args.action} exit={result.returncode}\n")
        return result.returncode
    except (OSError, KeyError, TypeError, ValueError):
        print("Restic job configuration or execution failed")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
