"""Exercise fresh-volume collection and the real Alloy pipeline in isolated Docker."""

import json
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCOPE = "docker-" + "a" * 64 + ".scope"


def run(*arguments, check=True, timeout=180):
    """Use isolated fixture names and bounded Docker commands."""
    result = subprocess.run(
        arguments, capture_output=True, check=False, text=True, timeout=timeout
    )
    if check and result.returncode:
        print(result.stderr[-4000:], file=sys.stderr)
        result.check_returncode()
    return result.stdout.strip()


def query(compose, expression):
    """Read the fixture API from its internal network without publishing ports."""
    query_string = urllib.parse.urlencode({"query": expression})
    result = json.loads(
        run(
            *compose,
            "exec",
            "-T",
            "probe",
            "python3",
            "-c",
            "import sys, urllib.request; "
            "print(urllib.request.urlopen(sys.argv[1], timeout=5).read().decode())",
            f"http://prometheus:9090/api/v1/query?{query_string}",
            timeout=15,
        )
    )
    assert result["status"] == "success"
    return result["data"]["result"]


def wait_for(predicate, description):
    """Allow the real scrape, remote-write and recording-rule pipeline to run."""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        time.sleep(1)
    raise AssertionError(f"Timed out waiting for {description}")


def prepare_inputs(directory):
    """Use synthetic cgroups and a legacy file containing optional inventory."""
    cgroup = directory / "cgroup"
    scope = cgroup / "system.slice" / SCOPE
    scope.mkdir(parents=True)
    (cgroup / "cgroup.controllers").write_text("memory\n", encoding="utf-8")
    (scope / "memory.events").write_text("max 7\nsock_throttled 2\n", encoding="utf-8")
    (scope / "memory.stat").write_text(
        "slab_reclaimable 1234\nslab_unreclaimable 5678\n", encoding="utf-8"
    )
    (scope / "memory.pressure").write_text(
        "some avg10=0 total=1230000\nfull avg10=0 total=120000\n", encoding="utf-8"
    )
    legacy = directory / "legacy"
    legacy.mkdir()
    (legacy / "old.prom").write_text(
        "ygg_cgroup_memory_collected_timestamp_seconds 100\n"
        'ygg_optional_expected_targets{scrape_job="fixture"} 1\n',
        encoding="utf-8",
    )
    source = (ROOT / "_persistent/loki/config.alloy").read_text(encoding="utf-8")
    components = source[
        source.index('discovery.relabel "metrics_integrations_node"') : source.index(
            'prometheus.exporter.cadvisor "docker"'
        )
    ]
    # Exercise the production textfile/relabel/scrape components without reading
    # CI host metrics or contacting any production scrape target.
    components = (
        components.replace(
            'enable_collectors  = ["meminfo"]', 'set_collectors = ["textfile"]'
        )
        .replace('"30s"', '"1s"')
        .replace('"10s"', '"1s"')
    )
    alloy = directory / "config.alloy"
    alloy.write_text(
        source[: source.index('loki.write "local"')] + components, encoding="utf-8"
    )
    prometheus = directory / "prometheus.yml"
    prometheus.write_text(
        "global:\n  evaluation_interval: 1s\n"
        "rule_files:\n  - /etc/prometheus/rules_alerts.yml\n"
        "scrape_configs: []\n",
        encoding="utf-8",
    )
    return cgroup, legacy, alloy, prometheus


def fixture_model(directory):
    """Reuse actual collector security, init, image and healthcheck settings."""
    source_compose = ["docker", "compose", "-f", str(ROOT / "ygg-mon/compose.yaml")]
    production = json.loads(
        run(*source_compose, "config", "--no-env-resolution", "--format=json")
    )["services"]
    cgroup, legacy, alloy, prometheus = prepare_inputs(directory)
    rules = ROOT / "_persistent/prometheus/rules_alerts.yml"
    collector = production["cgroup-memory"]
    collector.pop("container_name", None)
    for mount in collector["volumes"]:
        if mount["target"] == "/host-cgroup":
            mount["source"] = str(cgroup)
    return {
        "networks": {"default": {"internal": True}},
        "services": {
            "cgroup-memory": collector,
            "cgroup-memory-init": production["cgroup-memory-init"],
            "alloy": {
                "command": ["run", "/etc/alloy/config.alloy"],
                "environment": {
                    "ALLOY_HOST": "pleiades",
                    "PROM_URL": "http://prometheus:9090/api/v1/write",
                    "YGG_CGROUP_TEXTFILE_DIR": "/metrics",
                    "YGG_OPTIONAL_TEXTFILE_DIR": "/legacy",
                },
                "image": production["alloy"]["image"],
                "volumes": [
                    f"{alloy}:/etc/alloy/config.alloy:ro",
                    f"{legacy}:/legacy:ro",
                    "cgroup-memory-metrics:/metrics:ro",
                ],
            },
            "prometheus": {
                "command": [
                    "--config.file=/etc/prometheus/prometheus.yml",
                    "--web.enable-remote-write-receiver",
                ],
                "image": production["prometheus"]["image"],
                "volumes": [
                    f"{prometheus}:/etc/prometheus/prometheus.yml:ro",
                    f"{rules}:/etc/prometheus/rules_alerts.yml:ro",
                ],
            },
            "probe": {
                "image": collector["image"],
                "command": ["python3", "-c", "import signal; signal.pause()"],
                "user": "65534:65534",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
            },
        },
        "volumes": {"cgroup-memory-metrics": {}},
    }


def check_pipeline(compose):
    """Verify fresh metrics, no legacy duplicates, inventory and real recreation."""
    metric = 'ygg_cgroup_memory_collected_timestamp_seconds{job="integrations/cgroup_memory"}'
    wait_for(lambda: len(query(compose, metric)) == 1, "collector ingestion")
    wait_for(
        lambda: len(query(compose, "ygg_optional_expected_targets")) == 1,
        "unchanged optional inventory",
    )
    wait_for(
        lambda: len(query(compose, "ygg:cgroup_memory_collector_fresh")) == 1,
        "new recording rule",
    )
    assert not query(
        compose,
        'ygg_cgroup_memory_collected_timestamp_seconds{job="integrations/node_exporter"}',
    )
    wait_for(
        lambda: not query(
            compose, 'ALERTS{alertname="YggCgroupMemoryTelemetryMissing"}'
        ),
        "missing-collector alert clearance",
    )
    values = query(compose, 'ygg_cgroup_memory_slab_bytes{kind="slab_unreclaimable"}')
    assert len(values) == 1 and float(values[0]["value"][1]) == 5678
    check = (
        "import os; from pathlib import Path; "
        "assert os.geteuid() == 65534; "
        "assert 'CapEff:\\t0000000000000000' in Path('/proc/self/status').read_text(); "
        "assert Path('/metrics/ygg_cgroup_memory.prom').is_file()"
    )
    run(*compose, "exec", "-T", "cgroup-memory", "python3", "-c", check)
    previous = float(query(compose, metric)[0]["value"][1])
    run(*compose, "up", "--detach", "--force-recreate", "cgroup-memory")
    wait_for(
        lambda: float(query(compose, metric)[0]["value"][1]) > previous,
        "collection after recreation",
    )


def diagnostics(compose):
    """Keep enough fixture state to diagnose a CI failure before cleanup."""
    for arguments in (("ps", "--all"), ("logs", "--no-color", "--tail=60")):
        try:
            print(run(*compose, *arguments, check=False, timeout=15))
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Fixture diagnostics unavailable: {error}", file=sys.stderr)


def main():
    """Create and always remove a unique disposable Docker project."""
    with tempfile.TemporaryDirectory(prefix="cgroup-memory-test-") as temporary:
        directory = Path(temporary)
        model = directory / "compose.json"
        model.write_text(json.dumps(fixture_model(directory)), encoding="utf-8")
        compose = [
            "docker",
            "compose",
            "-p",
            f"cgroup-memory-test-{uuid.uuid4().hex[:8]}",
            "-f",
            str(model),
        ]
        passed = False
        try:
            run(*compose, "up", "--detach")
            check_pipeline(compose)
            print(
                "Fresh volume, non-root collection, Alloy ingestion and recreation passed."
            )
            passed = True
        finally:
            if not passed:
                diagnostics(compose)
            run(*compose, "down", "--volumes", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
