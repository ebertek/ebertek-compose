"""Plan or explicitly retire the known host timer after Compose acceptance."""

import argparse
import hashlib
import json
import math
import os
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

EXPECTED_OWNER = 0
LEGACY_FILES = {
    "etc/systemd/system/ygg-cgroup-memory.service": (
        "34a8a16bc041103c638ca77b1a1ffda5e988c8c15b330321d023fac9fd63e3fd"
    ),
    "etc/systemd/system/ygg-cgroup-memory.timer": (
        "73553c2f0a9b156e557fec7cd77a61013fe5e45d4f757717d5460f54c8eee047"
    ),
    "usr/local/libexec/ygg-cgroup-memory.py": (
        "3b1987318f3e28207c4364d6f3302f9f837a355fc0a4e0d7e242ba72acd2780a"
    ),
}
LEGACY_OUTPUT = "volume2/docker/ygg_cgroup_memory.prom"
UNITS = ("ygg-cgroup-memory.service", "ygg-cgroup-memory.timer")
METRICS = {
    "ygg_cgroup_memory_collected_timestamp_seconds",
    "ygg_cgroup_memory_events_total",
    "ygg_cgroup_memory_pressure_seconds_total",
    "ygg_cgroup_memory_slab_bytes",
}
SELECTOR = 'job="integrations/cgroup_memory",namespace="pleiades"'


class RetirementBlocked(ValueError):
    """An expected refusal whose explanation is safe to show an operator."""


def owned_file(path):
    """Reject symlinks, foreign ownership and writable privileged files."""
    metadata = path.lstat()
    if path.resolve(strict=True) != path or not stat.S_ISREG(metadata.st_mode):
        raise RetirementBlocked(f"refusing a nonregular or symlinked file: {path.name}")
    if metadata.st_uid != EXPECTED_OWNER or metadata.st_mode & 0o022:
        raise RetirementBlocked(f"unexpected ownership or permissions: {path.name}")
    if metadata.st_size > 16 * 1024 * 1024:
        raise RetirementBlocked(f"unexpected file size: {path.name}")
    return path.read_bytes()


def validate_output(path):
    """Only the legacy collector's own metric families may be removed."""
    if not path.exists() and not path.is_symlink():
        return
    timestamps = 0
    for line in owned_file(path).decode("utf-8").splitlines():
        fields = line.split()
        if not fields:
            continue
        if fields[0] == "#":
            if len(fields) < 3 or fields[1] not in {"HELP", "TYPE"}:
                raise RetirementBlocked("unrecognized legacy textfile comment")
            name = fields[2]
        else:
            name = fields[0].split("{", 1)[0]
            if name == "ygg_cgroup_memory_collected_timestamp_seconds":
                if len(fields) != 2 or not math.isfinite(float(fields[1])):
                    raise RetirementBlocked("invalid legacy collection timestamp")
                timestamps += 1
        if name not in METRICS:
            raise RetirementBlocked("legacy output contains foreign metrics")
    if timestamps != 1:
        raise RetirementBlocked("legacy output has no unique collector timestamp")


def inspect_legacy(root):
    """Accept only the complete, unchanged installation from the old rollout."""
    paths = [root / relative for relative in LEGACY_FILES]
    present = [path.exists() or path.is_symlink() for path in paths]
    output = root / LEGACY_OUTPUT
    if not any(present) and not output.exists() and not output.is_symlink():
        return False
    if not all(present):
        raise RetirementBlocked(
            "legacy installation is incomplete; manual review required"
        )
    for relative, expected in LEGACY_FILES.items():
        digest = hashlib.sha256(owned_file(root / relative)).hexdigest()
        if digest != expected:
            raise RetirementBlocked(
                f"legacy file differs from the known version: {relative}"
            )
    validate_output(output)
    return True


def command(arguments):
    """Run bounded systemctl operations without disclosing command output."""
    result = subprocess.run(
        arguments, capture_output=True, check=False, text=True, timeout=30
    )
    if result.returncode:
        raise RetirementBlocked(f"{arguments[0]} returned status {result.returncode}")
    return result.stdout


def verify_units():
    """Do not stop units redirected or extended by unrelated host policy."""
    for unit in UNITS:
        output = command(
            ["systemctl", "show", "--property=FragmentPath,DropInPaths", unit]
        )
        properties = dict(line.split("=", 1) for line in output.splitlines())
        if properties.get("FragmentPath") != f"/etc/systemd/system/{unit}":
            raise RetirementBlocked("legacy unit is not loaded from the expected path")
        if properties.get("DropInPaths"):
            raise RetirementBlocked("legacy unit has unreviewed systemd drop-ins")


def query_vector(base_url, expression):
    """Read the private Prometheus API without printing its payload."""
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any((parsed.username, parsed.password, parsed.query, parsed.fragment))
    ):
        raise RetirementBlocked(
            "use a plain HTTP(S) Prometheus base URL without credentials"
        )
    query = urllib.parse.urlencode({"query": expression})
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/v1/query?{query}",
        headers={"Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise RetirementBlocked("unexpected Prometheus response size")
    result = json.loads(data)
    if result.get("status") != "success":
        raise RetirementBlocked("Prometheus did not return a successful query")
    payload = result.get("data", {})
    if payload.get("resultType") != "vector" or not isinstance(
        payload.get("result"), list
    ):
        raise RetirementBlocked("Prometheus did not return an instant vector")
    return payload["result"]


def verify_telemetry(base_url):
    """Require fresh new-job metrics, active rules and full cAdvisor coverage."""
    result = query_vector(
        base_url,
        f"time() - ygg_cgroup_memory_collected_timestamp_seconds{{{SELECTOR}}}",
    )
    if len(result) != 1:
        raise RetirementBlocked("exactly one new collector timestamp is required")
    age = float(result[0]["value"][1])
    if not math.isfinite(age) or age < -5 or age >= 180:
        raise RetirementBlocked("new collector metrics are stale")
    if (
        len(query_vector(base_url, f"ygg:cgroup_memory_collector_fresh{{{SELECTOR}}}"))
        != 1
    ):
        raise RetirementBlocked("the new collector recording rule is not fresh")
    identities = 'ygg:container_memory_identity{instance="pleiades:38080"}'
    if not query_vector(base_url, identities):
        raise RetirementBlocked("cAdvisor container identities are unavailable")
    missing = query_vector(
        base_url,
        f"{identities} unless on (instance, id) "
        f"ygg_cgroup_memory_slab_bytes{{{SELECTOR}}}",
    )
    if missing:
        raise RetirementBlocked("some cAdvisor containers lack new collector telemetry")


def retire(root, base_url, apply=False):
    """Plan by default; retain disabled unit/script files for rollback."""
    if not inspect_legacy(root):
        print("No legacy cgroup collector installation; nothing to retire.")
        return
    verify_units()
    verify_telemetry(base_url)
    if not apply:
        print(
            "PLAN: new telemetry verified; disable the legacy timer, stop its service,"
        )
        print("and remove its recognized textfile. Installed unit/script files remain.")
        print("No changes made. Run again with --apply for this one-time migration.")
        return
    if os.geteuid() != 0:
        raise RetirementBlocked("--apply requires root")
    # Recheck ownership after network reads and before privileged operations.
    inspect_legacy(root)
    verify_units()
    command(["systemctl", "disable", "--now", "ygg-cgroup-memory.timer"])
    command(["systemctl", "stop", "ygg-cgroup-memory.service"])
    output = root / LEGACY_OUTPUT
    validate_output(output)
    output.unlink(missing_ok=True)
    print(
        "Legacy timer disabled; its recognized textfile removed. Compose owns collection."
    )


def main():
    """Expose the same guarded command to operators and Komodo actions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--prometheus-url", default="http://prometheus.ygg.nu:9090")
    args = parser.parse_args()
    try:
        retire(Path("/"), args.prometheus_url, args.apply)
    except RetirementBlocked as error:
        parser.exit(1, f"Retirement blocked: {error}\n")
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        subprocess.TimeoutExpired,
        urllib.error.URLError,
    ):
        # A failed remote response or subprocess must not leak its payload.
        parser.exit(
            1, "Retirement blocked: inspect legacy ownership and new telemetry.\n"
        )


if __name__ == "__main__":
    main()
