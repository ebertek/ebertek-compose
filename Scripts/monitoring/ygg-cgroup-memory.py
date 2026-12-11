"""Publish Docker cgroup v2 memory diagnostics through node_exporter textfiles."""

# The hyphenated filename is part of the deployed collector interface.
# pylint: disable=invalid-name

import argparse
import math
import os
import re
import signal
import tempfile
import threading
import time
from pathlib import Path

SCOPE = re.compile(r"docker-[0-9a-f]{64}\.scope")
EVENTS = ("max", "high", "oom", "oom_kill", "oom_group_kill", "sock_throttled")
SLABS = ("slab_reclaimable", "slab_unreclaimable")
METRICS = (
    ("ygg_cgroup_memory_events_total", "counter", "Kernel cgroup memory events."),
    ("ygg_cgroup_memory_slab_bytes", "gauge", "Cgroup slab memory by kind."),
    (
        "ygg_cgroup_memory_pressure_seconds_total",
        "counter",
        "Cgroup memory PSI stall time.",
    ),
    (
        "ygg_cgroup_memory_collected_timestamp_seconds",
        "gauge",
        "Last successful collection time.",
    ),
)


def read_values(path):
    """Read a cgroup key/value file, including counters unknown to this collector."""
    return dict(line.split() for line in path.read_text(encoding="utf-8").splitlines())


def append_scope_samples(samples, scope_name, events, stats, pressure):
    """Append a complete Docker scope to its respective metric families."""
    identity = f'id="/system.slice/{scope_name}"'
    for event in EVENTS:
        if event in events:
            samples["ygg_cgroup_memory_events_total"].append(
                f'ygg_cgroup_memory_events_total{{{identity},event="{event}"}} '
                f"{int(events[event])}"
            )
    for kind in SLABS:
        samples["ygg_cgroup_memory_slab_bytes"].append(
            f'ygg_cgroup_memory_slab_bytes{{{identity},kind="{kind}"}} '
            f"{int(stats[kind])}"
        )
    for row in pressure.splitlines():
        kind, *fields = row.split()
        if kind not in ("some", "full"):
            continue
        values = dict(field.split("=") for field in fields)
        samples["ygg_cgroup_memory_pressure_seconds_total"].append(
            "ygg_cgroup_memory_pressure_seconds_total"
            f'{{{identity},scope="{kind}"}} '
            f'{int(values["total"]) / 1_000_000:.6f}'
        )


def sample(root, now):
    """Return a complete snapshot; omit unsupported optional counters."""
    samples = {metric: [] for metric, _, _ in METRICS}

    for scope in sorted((root / "system.slice").glob("docker-*.scope")):
        if not SCOPE.fullmatch(scope.name):
            continue
        try:
            events = read_values(scope / "memory.events")
            stats = read_values(scope / "memory.stat")
            pressure = (scope / "memory.pressure").read_text(encoding="utf-8")
        except FileNotFoundError:
            # A container can disappear between enumeration and reading.
            # Do not publish a fresh partial snapshot for a persistent scope.
            if not scope.exists():
                continue
            raise

        append_scope_samples(samples, scope.name, events, stats, pressure)

    samples["ygg_cgroup_memory_collected_timestamp_seconds"].append(
        f"ygg_cgroup_memory_collected_timestamp_seconds {int(now)}"
    )
    lines = []
    for metric, kind, help_text in METRICS:
        lines.extend((f"# HELP {metric} {help_text}", f"# TYPE {metric} {kind}"))
        lines.extend(samples[metric])
    return "\n".join(lines) + "\n"


def publish(output, data):
    """Atomically replace the textfile; failed runs leave the old timestamp."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=output.parent,
        prefix=".ygg-cgroup-memory-",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            handle.close()
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)


def check_fresh(output, max_age):
    """Check successful collection time without modifying the snapshot."""
    prefix = "ygg_cgroup_memory_collected_timestamp_seconds "
    timestamps = [
        float(line.removeprefix(prefix))
        for line in output.read_text(encoding="utf-8").splitlines()
        if line.startswith(prefix)
    ]
    if len(timestamps) != 1:
        raise ValueError("exactly one collection timestamp is required")
    age = time.time() - timestamps[0]
    if not math.isfinite(age) or age < -5 or age >= max_age:
        raise ValueError("collection timestamp is stale or invalid")


def collect(root, output, interval):
    """Publish immediately, then wait interruptibly between container runs."""
    stopped = threading.Event()

    def stop(_signum, _frame):
        stopped.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    while not stopped.is_set():
        # A failed run exits nonzero for Docker's restart policy. Never refresh
        # the previous success timestamp after a read or publication failure.
        publish(output, sample(root, time.time()))
        if interval == 0 or stopped.wait(interval):
            break


def main():
    """Collect once, run continuously, or check a container's saved snapshot."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-fresh", action="store_true")
    parser.add_argument("--interval", type=float, default=0)
    parser.add_argument("--max-age", type=float, default=180)
    parser.add_argument("--root", type=Path, default=Path("/sys/fs/cgroup"))
    parser.add_argument(
        "--output", type=Path, default=Path("/volume2/docker/ygg_cgroup_memory.prom")
    )
    args = parser.parse_args()
    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("interval must be finite and nonnegative")
    if not math.isfinite(args.max_age) or args.max_age <= 0:
        parser.error("max-age must be finite and positive")
    if args.check_fresh:
        try:
            check_fresh(args.output, args.max_age)
        except (OSError, ValueError) as error:
            parser.exit(1, f"Collector health check failed: {error}\n")
        return
    if not (args.root / "cgroup.controllers").is_file():
        parser.error("cgroup v2 is required")
    if not (args.root / "system.slice").is_dir():
        parser.error("systemd Docker cgroup layout is required")
    collect(args.root, args.output, args.interval)


if __name__ == "__main__":
    main()
