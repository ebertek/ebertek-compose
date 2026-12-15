#!/usr/bin/env python3
"""On-demand maintenance checks. No Home Assistant writes, reloads or service calls."""

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import runpy
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

from components import BASE as CUSTOM_COMPONENTS
from components import compare_components

PROJECT = Path("/volume2/docker/hass/modernization")
HERE = PROJECT / "maintenance"
SOURCE_ROOT = Path(__file__).resolve().parents[3]
CONFIG = Path("/volume2/docker/hass/config")
CONTAINER = "hass"
COMPONENT_INVENTORY = "components/inventory.json"
YAML_CONFIG = (
    "configuration.yaml",
    "automations.yaml",
    "scripts.yaml",
    "scripts-secret.yaml",
    "scenes.yaml",
    "operations-dashboard.yaml",
    "known_devices.yaml",
)
CONTAINER_FILE_HASH = """\
import hashlib
from pathlib import Path
import stat
import sys

root = Path("/config")
path = root / sys.argv[1]
try:
    if stat.S_ISREG(path.lstat().st_mode) and path.resolve(strict=True).is_relative_to(root):
        with path.open("rb") as file:
            print(hashlib.file_digest(file, "sha256").hexdigest())
except (FileNotFoundError, NotADirectoryError):
    pass
"""
RECONCILIATION_READER = """\
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys

state = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    directory = os.fstat(state)
    if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
        raise ValueError("Reconciliation state is not private")
    record = os.open("baseline.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
    with os.fdopen(record) as baseline_file:
        info = os.fstat(baseline_file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Reconciliation baseline is not private")
        baseline = json.load(baseline_file)
finally:
    os.close(state)

live = Path(sys.argv[2]).resolve(strict=True)
info = live.stat()
if baseline["live"] != {"path": str(live), "device": info.st_dev, "inode": info.st_ino}:
    raise ValueError("Reconciliation baseline belongs to a different live directory")
revision = baseline["revision"]
if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision) or not baseline["files"]:
    raise ValueError("Reconciliation baseline is incomplete")

fingerprints = {}
for name, data in baseline["files"].items():
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or path.as_posix() != name or any(
        part.startswith(".") or part.casefold() == "secrets.yaml" for part in path.parts
    ):
        raise ValueError("Unsupported reconciliation path")
    fingerprints[name] = hashlib.sha256(base64.b64decode(data, validate=True)).hexdigest()
print(json.dumps({"revision": revision, "sha256": fingerprints}))
"""
LOG_PATTERNS = {
    "editor_yaml_exception": (
        r"Secrets not supported in this YAML file|/api/config/(?:automation|script)/config.*\b500\b"
    ),
    "execution_error": (
        r"Error executing script|Error while executing automation|Error running script"
    ),
    "queue_or_run_limit": r"Maximum number of runs exceeded|Already running",
    "template_error": r"TemplateError|Error rendering template",
    "rest_error": r"components\.rest_command.*(?:failed|error|timeout)",
    "auth_api_root": r"Invalid authentication.*Requested URL:? '/api/'",
    "deprecation": r"deprecat(?:ed|ion)|will stop working in",
}


def run(*args, data=None, timeout=30):
    """Capture a command's diagnostics for private inspection."""
    return subprocess.run(
        args, input=data, capture_output=True, timeout=timeout, check=False
    )


def save(path, value):
    """Replace a private JSON report or baseline atomically."""
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        json.dump(value, file, indent=2, sort_keys=True)
        file.write("\n")
        tmp = Path(file.name)
    tmp.replace(path)


def hashes(managed=(), *, check_components=True):
    """Collect hashes for reconciliation-managed files and the broader maintenance scope."""
    paths = [CONFIG / file for file in (*YAML_CONFIG, "AGENTS.md", *managed)]
    for directory in (
        "blueprints",
        *(("custom_components",) if check_components else ()),
        "custom_templates",
        "packages",
        "esphome",
    ):
        top = CONFIG / directory
        if not top.is_dir():
            continue
        for base, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
            for name in files:
                if name.startswith(".") or name.lower() == "secrets.yaml":
                    continue
                path = Path(base) / name
                if path.suffix in (
                    ".yaml",
                    ".yml",
                    ".py",
                    ".json",
                    ".js",
                    ".css",
                    ".jinja",
                ):
                    paths.append(path)
    return {
        str(path.relative_to(CONFIG)): digest
        for path in sorted(set(paths))
        if (digest := file_fingerprint(path))
    }


def file_fingerprint(path):
    """Read managed files with the container fallback for restrictive modes."""
    try:
        if stat.S_ISREG(path.lstat().st_mode) and path.resolve(
            strict=True
        ).is_relative_to(CONFIG):
            with path.open("rb") as file:
                return hashlib.file_digest(file, "sha256").hexdigest()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except PermissionError as error:
        digest = run(
            "docker",
            "exec",
            CONTAINER,
            "python",
            "-c",
            CONTAINER_FILE_HASH,
            str(path.relative_to(CONFIG)),
        )
        fingerprint = digest.stdout.strip()
        if digest.returncode or (
            fingerprint and not re.fullmatch(rb"[a-f0-9]{64}", fingerprint)
        ):
            raise RuntimeError("Cannot fingerprint an in-scope file") from error
        return fingerprint.decode("ascii") or None
    return None


def reconciliation_baseline():
    """Read only fingerprints from the root-owned reconciliation state."""
    reader = (
        "/usr/bin/python3",
        "-I",
        "-B",
        "-c",
        RECONCILIATION_READER,
        str(PROJECT / "reconciliation-state"),
        str(CONFIG),
    )
    command = reader if os.geteuid() == 0 else ("sudo", "-n", *reader)
    completed = run(*command)
    if completed.returncode:
        raise RuntimeError("Cannot read the authoritative reconciliation baseline")
    return json.loads(completed.stdout)


def committed_component_inventory(source):
    """Load only the published inventory from the selected generated checkout."""
    listing = run(
        "git", "-C", str(source), "ls-tree", "HEAD", "--", COMPONENT_INVENTORY
    )
    if listing.returncode:
        raise RuntimeError("Cannot check the generated component inventory")
    if not listing.stdout:
        return None
    if not listing.stdout.startswith(b"100644 blob "):
        raise ValueError("Component inventory is not an ordinary committed file")
    item = run("git", "-C", str(source), "show", f"HEAD:./{COMPONENT_INVENTORY}")
    if item.returncode:
        raise RuntimeError("Cannot read the committed component inventory")
    return json.loads(item.stdout)


def live_components():
    """Run the read-only scanner inside the live container's mount namespace."""
    scan = run(
        "docker",
        "exec",
        "-i",
        CONTAINER,
        "python",
        "-B",
        "-",
        "/config",
        data=Path(__file__).resolve().with_name("components.py").read_bytes(),
    )
    if scan.returncode:
        raise RuntimeError("Cannot inspect installed custom components")
    return json.loads(scan.stdout)


def configuration_drift(after, broader, managed):
    """Keep broad coverage while using the reconciliation reference for managed files."""
    previous = broader.get("sha256", {}) | managed
    current = (
        after
        if broader
        else {name: after[name] for name in managed.keys() & after.keys()}
    )
    return {
        "modified": sorted(
            k for k in current.keys() & previous.keys() if current[k] != previous[k]
        ),
        "added": sorted(current.keys() - previous.keys()),
        "removed": sorted(previous.keys() - current.keys()),
    }


def dry_command(args, data=None, timeout=90):
    """Return decoded output for a Home Assistant validation command."""
    completed = run(*args, data=data, timeout=timeout)
    lines = completed.stdout.decode(errors="replace").splitlines()
    stderr = completed.stderr.decode(errors="replace").splitlines()
    return completed.returncode, lines, stderr


def monitoring_snapshot():
    """Read the existing local Prometheus health and backup metrics."""
    queries = {
        "ha_authenticated_scrape_up": 'min(up{job="hass"})',
        "operations_issue_count": (
            'max(hass_sensor_state{job="hass",entity="sensor.home_operations_issue_count"})'
        ),
        "automatic_backup_age_days": (
            '(time() - max(hass_sensor_timestamp_seconds{job="hass",'
            'entity="sensor.backup_last_successful_automatic_backup"})) / 86400'
        ),
        "ha_scrape_success_percent_7d": '100 * avg(avg_over_time(up{job="hass"}[7d]))',
    }
    result = {}
    for key, query in queries.items():
        url = "http://127.0.0.1:9090/api/v1/query?" + urlencode({"query": query})
        try:
            response = run(
                "docker", "exec", "prometheus", "wget", "-qO-", url, timeout=6
            )
            data = (
                json.loads(response.stdout)["data"]["result"]
                if response.returncode == 0
                else []
            )
            sample = float(data[0]["value"][1]) if len(data) == 1 else math.nan
            result[key] = sample if math.isfinite(sample) else None
        except (ValueError, KeyError, subprocess.TimeoutExpired):
            result[key] = None
    return result


def main():
    """Run one maintenance check with exclusive access to its report state."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log-since", default="24h", help="Docker log lookback window or timestamp"
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=SOURCE_ROOT / "ygg-hass" / "ha-config",
        help="generated Git bundle containing the adopted reconciliation revision",
    )
    parser.add_argument(
        "--api-token-file",
        type=Path,
        help="optional existing mode-0600 HA token, sent only over container stdin",
    )
    parser.add_argument(
        "--record-approved-baseline",
        metavar="CHANGE_REFERENCE",
        help="record approved hashes for files outside reconciliation management",
    )
    args = parser.parse_args()
    reports = HERE / "reports"
    reports.mkdir(mode=0o700, exist_ok=True)
    with (HERE / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return check(args, reports)


def config_check():
    """Run check_config and retain only counts from its diagnostics."""
    args = ("-m", "homeassistant", "--script", "check_config", "--config", "/config")
    cli = ("docker", "exec", CONTAINER, "python", *args)
    config_rc, config_out, config_err = dry_command(cli, timeout=150)
    findings = {
        name: sum(
            bool(re.search(pattern, line, re.IGNORECASE))
            for line in config_out + config_err
        )
        for name, pattern in {
            "error_lines": r"failed config|invalid config|\berror\b",
            "warning_lines": r"\bWARNING\b",
            "deprecation_lines": LOG_PATTERNS["deprecation"],
        }.items()
    }
    return config_rc, findings


def validation_checks(api_token_file, assets):
    """Run the configuration, editor, regression, and reference checks."""
    token = b""
    if api_token_file:
        mode = api_token_file.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & 0o077:
            raise ValueError(
                "The token file must be a regular file accessible only by its owner"
            )
        token = api_token_file.read_bytes().strip() + b"\n"

    config_rc, config_findings = config_check()
    editor_cmd = ("docker", "exec", "-i", CONTAINER, "python", "-")
    editor_rc, editor_out, _ = dry_command(editor_cmd, assets["editor"])
    patch_rc, patch_out, _ = dry_command(editor_cmd, assets["regression"])
    mode = ("--live",) if token else ()
    inspection = (
        "docker",
        "exec",
        "-i",
        CONTAINER,
        "python",
        "-c",
        (HERE / "inspect-config.py").read_text(),
        *mode,
    )
    static_rc, static_out, _ = dry_command(inspection, token)
    observed = json.loads("\n".join(static_out)) if static_rc == 0 else {}
    return {
        "configuration_exit": config_rc,
        "configuration_diagnostic_counts": config_findings,
        "editor_exit": editor_rc,
        "editor_checks": editor_out if editor_rc == 0 else [],
        "local_patch_test_exit": patch_rc,
        "local_patch_tests": patch_out,
        "static_inspection_exit": static_rc,
    }, observed


def validation_failed(validation):
    """Identify failures that block maintenance approval."""
    return (
        any(value for name, value in validation.items() if name.endswith("_exit"))
        or validation["configuration_diagnostic_counts"]["error_lines"] > 0
        or not validation["configuration_stable_during_run"]
        or not validation.get("component_inventory_stable_during_run", True)
        or not validation["image_stable_during_run"]
    )


def compare_baselines(after, managed, change_reference, validation, component_report):
    """Report drift and optionally update only the broader baseline."""
    baseline_path = HERE / "approved-baseline.json"
    baseline = json.loads(baseline_path.read_text()) if baseline_path.is_file() else {}
    if component_report is not None and baseline:
        baseline["sha256"] = {
            name: value
            for name, value in baseline["sha256"].items()
            if not name.startswith(f"{CUSTOM_COMPONENTS}/")
        }
    drift = configuration_drift(after, baseline, managed)
    if change_reference:
        if component_report is not None and component_report["unexpected"]:
            raise RuntimeError(
                "Broader baseline was not changed because component drift is unexplained"
            )
        managed_drift = any(managed.keys() & names for names in drift.values())
        if validation_failed(validation) or managed_drift:
            raise RuntimeError(
                "Broader baseline was not changed because checks failed or managed files drifted"
            )
        save(
            baseline_path,
            {
                "recorded_at": dt.datetime.now(dt.UTC).isoformat(),
                "reference": change_reference,
                "sha256": {
                    name: digest
                    for name, digest in after.items()
                    if name not in managed
                },
            },
        )
    return drift


def log_matches(since):
    """Count matching runtime log lines without retaining the lines."""
    log = run("docker", "logs", "--since", since, CONTAINER)
    if log.returncode:
        return None
    log_lines = (log.stdout + log.stderr).decode(errors="replace").splitlines()
    log_counts = Counter(
        {
            key: sum(
                bool(re.search(pattern, line, re.IGNORECASE)) for line in log_lines
            )
            for key, pattern in LOG_PATTERNS.items()
        }
    )
    return dict(log_counts)


def resource_snapshot(reports):
    """Sample Docker resources and compare Recorder size to the prior report."""
    stats = run(
        "docker",
        "stats",
        "--no-stream",
        "--format",
        "{{.CPUPerc}} {{.MemUsage}}",
        CONTAINER,
    )
    db_files = {}
    for suffix in ("", "-wal", "-shm"):
        file = CONFIG / ("home-assistant_v2.db" + suffix)
        try:
            db_files[file.name] = file.stat().st_size
        except FileNotFoundError:
            db_files[file.name] = None
    earlier = sorted(reports.glob("20*.json"))
    db_change = None
    try:
        prev = json.loads(earlier[-1].read_text()) if earlier else None
    except (FileNotFoundError, PermissionError):
        prev = None
    if prev is not None:
        previous_size = prev["resources"]["recorder_bytes"].get("home-assistant_v2.db")
        current_size = db_files["home-assistant_v2.db"]
        if previous_size is not None and current_size is not None:
            db_change = {
                "previous_at": prev["observed_at"],
                "main_bytes_change": current_size - previous_size,
            }

    return {
        "recorder_bytes": db_files,
        "recorder_change": db_change,
        "docker_cpu_and_memory": (
            stats.stdout.decode().strip() if stats.returncode == 0 else None
        ),
    }


def adopted_checks(source, revision):
    """Use the reconciler's immutable bundle reader for the maintenance checks."""
    tool_directory = Path(__file__).resolve().parents[1]
    # run_path on a file does not add its directory to the import path.
    sys.path.insert(0, str(tool_directory))
    try:
        reconciler = runpy.run_path(str(tool_directory / "ha_config.py"))
    finally:
        sys.path.pop(0)
    try:
        return reconciler["validation_assets"](source, revision)
    except reconciler["ReconciliationError"] as error:
        print(
            "Cannot load the adopted revision's validation files from --source.",
            file=sys.stderr,
        )
        raise RuntimeError("Adopted validation files unavailable") from error


def validate_observations(args, reconciliation):
    """Bracket the checks with read-only snapshots and reject concurrent changes."""
    image = run("docker", "inspect", "--format", "{{.Image}}", CONTAINER)
    if image.returncode:
        raise RuntimeError("Cannot inspect the production Home Assistant container")
    managed = reconciliation["sha256"]
    inventory = committed_component_inventory(args.source)
    components_before = live_components() if inventory is not None else None
    before = hashes(managed, check_components=inventory is None)
    validation, observed = validation_checks(
        args.api_token_file, adopted_checks(args.source, reconciliation["revision"])
    )
    after = hashes(managed, check_components=inventory is None)
    component_report = None
    if inventory is not None:
        components_after = live_components()
        component_report = compare_components(inventory, components_after, managed)
        validation["component_inventory_stable_during_run"] = (
            components_before == components_after
        )
    final_image = run("docker", "inspect", "--format", "{{.Image}}", CONTAINER)
    validation["configuration_stable_during_run"] = before == after
    validation["image_stable_during_run"] = (
        final_image.returncode == 0 and final_image.stdout == image.stdout
    )
    return validation, observed, component_report, after, image.stdout.decode().strip()


def check(args, reports):
    """Check the installed configuration and save a private maintenance report."""
    now = dt.datetime.now(dt.UTC)
    reconciliation = reconciliation_baseline()
    validation, observed, component_report, after, image = validate_observations(
        args, reconciliation
    )
    managed = reconciliation["sha256"]
    drift = compare_baselines(
        after, managed, args.record_approved_baseline, validation, component_report
    )
    report = {
        "observed_at": now.isoformat(),
        "production_image": image,
        "validation": validation,
        "drift_since_approved_baseline": drift,
        "custom_components": component_report,
        "reconciliation_baseline_revision": reconciliation["revision"],
        "reconciliation_managed_paths": len(managed),
        "baseline_recorded": bool(args.record_approved_baseline),
        "monitoring": monitoring_snapshot(),
        "log_since": args.log_since,
        "log_matches": log_matches(args.log_since),
        "resources": resource_snapshot(reports),
        **observed,
    }
    filename = reports / (now.strftime("%Y%m%dT%H%M%SZ") + ".json")
    save(filename, report)
    print(filename)
    return int(
        validation_failed(validation)
        or (component_report is not None and bool(component_report["unexpected"]))
        or (any(drift.values()) and not args.record_approved_baseline)
    )


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        # Keep unexpected paths and validation input out of terminal output.
        print("Maintenance failed (" + type(error).__name__ + ")", file=sys.stderr)
        sys.exit(1)
