"""Rehearse the hc install-only stages and capture restricted evidence."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from bootstrap import (
    HOST_INPUT_ERRORS,
    REPO,
    STAGES,
    Blocked,
    install_plan,
    installation_identity,
    load_target,
    materialize,
    read_json,
    report_blocker,
    require,
    revision_check,
    run,
    sha256,
)

UNITS = ("periphery.service", "ygg-recovery-komodo-core.service")


def inactive_units():
    """Check recovery units for activity and enablement without starting them."""
    summary = {}
    for unit in UNITS:
        try:
            values = run(
                "systemctl",
                "show",
                "--property=LoadState,ActiveState,UnitFileState",
                unit,
            )
        except subprocess.CalledProcessError as error:
            values = error.stdout or ""
            require(
                "LoadState=not-found" in values.splitlines(),
                "RECOVERY_UNIT_STATE_UNAVAILABLE",
            )
        state = dict(line.split("=", 1) for line in values.splitlines() if "=" in line)
        require(
            state.get("LoadState") == "not-found"
            or state.get("ActiveState") == "inactive",
            "RECOVERY_UNIT_ACTIVE",
        )
        require(
            state.get("UnitFileState", "") in {"", "disabled", "static", "not-found"},
            "RECOVERY_UNIT_ENABLED",
        )
        summary[unit] = state
    return summary


def fingerprints(files):
    """Fingerprint installed identities without reading their credential values."""
    identities = []
    for path, _, _, _, _ in files:
        info = path.lstat()
        identities.append(
            (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        )
    return identities


def stage(options, action, summary, *flags):
    """Execute one guarded bootstrap stage and save a bounded stage result."""
    start = time.monotonic()
    report = {"stage": action, "status": "blocked"}
    summary.append(report)
    try:
        try:
            result = run(
                sys.executable,
                str(REPO / "Scripts/recovery/bootstrap.py"),
                action,
                *options,
                *flags,
                timeout=300
            )
        except subprocess.CalledProcessError as error:
            failure = json.loads(error.stdout or "{}")
            report["blocker"] = failure.get("blocked", "BOOTSTRAP_STAGE_FAILED")
            raise Blocked("BOOTSTRAP_STAGE_FAILED") from error
        data = json.loads(result)
        require(isinstance(data, dict), "INVALID_STAGE_RESULT")
        if action == "install":
            require(data.get("completed") == list(STAGES[:-1]), "INVALID_STAGE_RESULT")
        if "--expect-installed" in flags:
            require(
                data.get("install_only_journal_verified") is True
                and data.get("pending_inputs") == 0,
                "INSTALL_ONLY_VERIFICATION_FAILED",
            )
        report.update(status="complete", result=data)
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - start, 3)


def run_install_only(args, files, evidence):
    """Preflight, install, verify, then repeat against the same target inputs."""
    options = [
        "--role",
        "hc",
        "--profile",
        str(args.profile),
        "--source-revision",
        args.source_revision,
        "--bundle",
        str(args.bundle),
        "--target",
        str(args.target),
    ]
    evidence["initial_units"] = inactive_units()
    stage(options, "preflight", evidence["stages"])
    stage(options, "install", evidence["stages"])
    stage(options, "preflight", evidence["stages"], "--expect-installed")
    first = fingerprints(files)
    stage(options, "install", evidence["stages"])
    stage(options, "preflight", evidence["stages"], "--expect-installed")
    require(fingerprints(files) == first, "REPEAT_INSTALL_CHANGED_FILE_IDENTITIES")
    evidence["final_units"] = inactive_units()
    evidence["install_only_verified"] = True


def rehearse(args):
    """Capture target identities and timing only after isolated-host validation."""
    revision_check(args.source_revision)
    require(
        re.fullmatch(r"[a-f0-9]{40}", args.private_revision), "INVALID_PRIVATE_REVISION"
    )
    require(args.manual_interventions >= 0, "INVALID_INTERVENTION_COUNT")
    target = load_target("hc", args.target)
    profile = read_json(args.profile)
    require(profile["version_schema"] == 1 and profile["role"] == "hc", "ROLE_MISMATCH")
    output = args.output
    require(
        output.is_absolute()
        and output.parent.resolve() == output.parent
        and not output.exists()
        and not output.is_symlink(),
        "NEW_PRIVATE_REPORT_REQUIRED",
    )
    parent = output.parent.stat()
    require(
        parent.st_uid == os.geteuid() and parent.st_mode & 0o777 == 0o700,
        "PRIVATE_REPORT_DIRECTORY_MODE",
    )
    files = install_plan(profile, args.bundle)
    evidence = {
        "schema_version": 1,
        "role": "hc",
        "target": target,
        "source_revision": args.source_revision,
        "private_revision_declared": args.private_revision,
        "profile_sha256": sha256(args.profile.read_bytes()),
        "install_identity": installation_identity(
            args.source_revision, profile, target, files
        ),
        "started_at": datetime.now(UTC).isoformat(),
        "manual_interventions_declared": args.manual_interventions,
        "install_only_verified": False,
        "recovery_verified": False,
        "stages": [],
    }
    start = time.monotonic()
    try:
        run_install_only(args, files, evidence)
    except Blocked as error:
        evidence["blocker"] = str(error)
        raise
    except HOST_INPUT_ERRORS as error:
        evidence["blocker"] = "REHEARSAL_STAGE_UNAVAILABLE"
        raise Blocked("REHEARSAL_STAGE_UNAVAILABLE") from error
    finally:
        evidence["elapsed_seconds"] = round(time.monotonic() - start, 3)
        data = (json.dumps(evidence, indent=2, sort_keys=True) + "\n").encode()
        materialize(output, data, 0o600, os.geteuid(), os.getegid())


def main(argv=None):
    """Run the install-only rehearsal on a separately identified disposable host."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--private-revision", required=True)
    parser.add_argument("--manual-interventions", required=True, type=int)
    try:
        rehearse(parser.parse_args(argv))
    except Blocked as error:
        return report_blocker(str(error))
    except HOST_INPUT_ERRORS:
        return report_blocker("REHEARSAL_INPUT_UNAVAILABLE")
    print(json.dumps({"install_only_verified": True, "recovery_verified": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
