"""Exercise fresh-volume collection and the real Alloy pipeline in isolated Docker."""

import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCOPE = "docker-" + "a" * 64 + ".scope"


def run(*arguments, check=True):
    """Use isolated fixture names and bounded Docker commands."""
    return subprocess.run(
        arguments, capture_output=True, check=check, text=True, timeout=180
    ).stdout.strip()


def query(endpoint, expression):
    """Read only the loopback-bound fixture Prometheus API."""
    query_string = urllib.parse.urlencode({"query": expression})
    with urllib.request.urlopen(
        f"http://{endpoint}/api/v1/query?{query_string}", timeout=5
    ) as response:
        result = json.load(response)
    assert result["status"] == "success"
    return result["data"]["result"]


def wait_for(predicate, description):
    """Allow the real scrape, remote-write and recording-rule pipeline to run."""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except (urllib.error.URLError, TimeoutError):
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
    production = json.loads(
        run(
            "docker",
            "compose",
            "-f",
            str(ROOT / "ygg-mon/compose.yaml"),
            "config",
            "--no-env-resolution",
            "--format",
            "json",
        )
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
                "ports": ["127.0.0.1::9090"],
                "volumes": [
                    f"{prometheus}:/etc/prometheus/prometheus.yml:ro",
                    f"{rules}:/etc/prometheus/rules_alerts.yml:ro",
                ],
            },
        },
        "volumes": {"cgroup-memory-metrics": {}},
    }


def check_pipeline(compose):
    """Verify fresh metrics, no legacy duplicates, inventory and real recreation."""
    endpoint = run(*compose, "port", "prometheus", "9090")
    metric = 'ygg_cgroup_memory_collected_timestamp_seconds{job="integrations/cgroup_memory"}'
    wait_for(lambda: len(query(endpoint, metric)) == 1, "collector ingestion")
    wait_for(
        lambda: len(query(endpoint, "ygg_optional_expected_targets")) == 1,
        "unchanged optional inventory",
    )
    wait_for(
        lambda: len(query(endpoint, "ygg:cgroup_memory_collector_fresh")) == 1,
        "new recording rule",
    )
    assert not query(
        endpoint,
        'ygg_cgroup_memory_collected_timestamp_seconds{job="integrations/node_exporter"}',
    )
    wait_for(
        lambda: not query(
            endpoint, 'ALERTS{alertname="YggCgroupMemoryTelemetryMissing"}'
        ),
        "missing-collector alert clearance",
    )
    values = query(endpoint, 'ygg_cgroup_memory_slab_bytes{kind="slab_unreclaimable"}')
    assert len(values) == 1 and float(values[0]["value"][1]) == 5678
    check = (
        "import os; from pathlib import Path; "
        "assert os.geteuid() == 65534; "
        "assert 'CapEff:\\t0000000000000000' in Path('/proc/self/status').read_text(); "
        "assert Path('/metrics/ygg_cgroup_memory.prom').is_file()"
    )
    run(*compose, "exec", "-T", "cgroup-memory", "python3", "-c", check)
    previous = float(query(endpoint, metric)[0]["value"][1])
    run(*compose, "up", "--detach", "--force-recreate", "cgroup-memory")
    wait_for(
        lambda: float(query(endpoint, metric)[0]["value"][1]) > previous,
        "collection after recreation",
    )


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
        try:
            run(*compose, "up", "--detach")
            check_pipeline(compose)
            print(
                "Fresh volume, non-root collection, Alloy ingestion and recreation passed."
            )
        finally:
            run(*compose, "down", "--volumes", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
