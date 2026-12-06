"""Install missing Yggflare Compose bind inputs from the approved checkout."""

import fcntl
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

CORE_SOURCES = {
    "metrics_bearer_token": "metrics_bearer_token.txt",
    "metrics_tls_cert": "metrics_tls_cert.pem",
    "metrics_tls_key": "metrics_tls_key.pem",
    "web_origin_tls_cert": "web_origin_cert.pem",
    "web_origin_tls_key": "web_origin_key.pem",
    "web_password_hash": "web_password_hash.txt",
    "web_proxy_client_cert": "web_proxy_client_cert.pem",
    "web_proxy_client_key": "web_proxy_client_key.pem",
}
SCRAPER_FILES = ("metrics_bearer_token", "metrics_tls_cert")


def approved_inputs(checkout):
    """Read the fixed tracked inputs at one revision without logging values."""
    try:
        revision = (
            subprocess.check_output(
                ["git", "-C", checkout, "rev-parse", "HEAD"], stderr=subprocess.DEVNULL
            )
            .decode("ascii")
            .strip()
        )
        files = {
            name: subprocess.check_output(
                [
                    "git",
                    "-C",
                    checkout,
                    "show",
                    f"{revision}:ygg-core/yggflare_{source}",
                ],
                stderr=subprocess.DEVNULL,
            )
            for name, source in CORE_SOURCES.items()
        }
    except (OSError, UnicodeError, subprocess.CalledProcessError) as error:
        raise ValueError("Approved Yggflare credential files are missing") from error
    if not all(0 < len(value) <= 16384 for value in files.values()):
        raise ValueError("Invalid Yggflare credential file size")
    token = files["metrics_bearer_token"].removesuffix(b"\n")
    if not re.fullmatch(rb"[A-Za-z0-9._~-]{32,256}", token):
        raise ValueError("Invalid Yggflare metrics bearer token format")
    return files


def secure_directory(path, uid, gid, mode):
    """Keep deployment directories owned by the staging user."""
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    else:
        os.chown(path, uid, gid)
        path.chmod(mode)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        info.st_uid,
        info.st_gid,
        stat.S_IMODE(info.st_mode),
    ) != (uid, gid, mode):
        raise ValueError(f"Unexpected ownership or permissions for {path.name}")


def needs_file(path, content, uid, gid, mode):
    """Refuse implicit credential rotation or replacement of unsafe paths."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, mode)
        or path.read_bytes() != content
    ):
        raise ValueError(
            f"Existing Yggflare credential differs or is unsafe: {path.name}"
        )
    return False


def install_file(path, content, uid, gid, mode):
    """Make a complete file visible once with its final ownership and mode."""
    descriptor, temporary = tempfile.mkstemp(prefix=".stage-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as target:
            os.fchown(target.fileno(), uid, gid)
            os.fchmod(target.fileno(), mode)
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        os.link(temporary, path, follow_symlinks=False)
    finally:
        os.unlink(temporary)


def stage(checkout, base, *, scraper_uid=1028, scraper_gid=100):
    """Preflight all inputs and destinations before installing missing files."""
    files = approved_inputs(checkout)
    owner_uid, owner_gid = os.geteuid(), os.getegid()
    secure_directory(base, owner_uid, owner_gid, 0o755)
    core = base / "credentials"
    scrape = base / "prometheus"
    with os.fdopen(
        os.open(
            base / ".stage.lock",
            os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT | os.O_WRONLY,
            0o600,
        ),
        "wb",
    ) as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("Invalid Yggflare credential staging lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        secure_directory(core, owner_uid, owner_gid, 0o700)
        secure_directory(scrape, owner_uid, scraper_gid, 0o710)
        desired = [
            (core / name, source, owner_uid, owner_gid, 0o600)
            for name, source in files.items()
        ]
        desired += [
            (scrape / name, files[name], scraper_uid, scraper_gid, 0o400)
            for name in SCRAPER_FILES
        ]
        missing = [entry for entry in desired if needs_file(*entry)]
        for entry in missing:
            install_file(*entry)
        for directory in (core, scrape):
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return len(missing)


def main():
    """Stage private files as root in the host's fixed runtime directory."""
    if os.geteuid() != 0:
        raise SystemExit("Yggflare credential staging must run as root")
    try:
        root = Path(__file__).resolve().parents[2]
        count = stage(root, Path("/etc/yggflare"))
    except (OSError, ValueError) as error:
        # Never log subprocess output or configuration contents.
        raise SystemExit(f"Yggflare credential staging failed ({error})") from None
    print(f"Yggflare credential preflight passed. Installed {count} missing files.")


if __name__ == "__main__":
    main()
