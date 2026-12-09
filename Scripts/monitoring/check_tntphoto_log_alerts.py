"""Exercise the provisioned tntphoto rules against isolated Grafana, Loki and Alertmanager."""

import base64
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
ALERTS = ROOT / "ygg-mon/grafana/alerting/tntphoto-private-log.yaml"
RECEIVER = "tntphoto infrastructure Alertmanager"
HEARTBEAT = "YggTntphotoNginxPrivateLogHeartbeatMissing"
SYMPTOMS = {
    "YggTntphotoNginxPrivateLogPressure",
    "YggTntphotoNginxPrivateLogMaintenanceErrors",
    "YggTntphotoNginxPrivateLogReopenPending",
}
STREAM = {
    "job": "integrations/docker",
    "namespace": "tntphoto",
    "service_name": "nginx",
}


def run(*args, check=True):
    """Run fixture Docker commands with bounded time."""
    return subprocess.run(
        args, check=check, stdout=subprocess.PIPE, text=True, timeout=180
    ).stdout.strip()


def http(url, payload=None, authenticated=False):
    """Request a loopback-only fixture API."""
    headers = {"Content-Type": "application/json"}
    if authenticated:
        headers["Authorization"] = "Basic " + base64.b64encode(b"admin:admin").decode()
    data = None if payload is None else json.dumps(payload).encode()
    with urlopen(Request(url, data=data, headers=headers), timeout=5) as response:
        body = response.read()
        return json.loads(body) if body.startswith((b"{", b"[")) else body


def wait_for(predicate, description):
    """Allow images, evaluation groups and notification queues to start."""
    end = time.monotonic() + 120
    last_error = ""
    while time.monotonic() < end:
        try:
            if predicate():
                return
        except (URLError, TimeoutError) as error:
            last_error = str(error)
        time.sleep(2)
    raise AssertionError(f"Timed out waiting for {description}. {last_error}")


def fixture_model(root):
    """Reuse the production image references and Grafana datasource entrypoint."""
    rendered = json.loads(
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
    datasource = ROOT / "ygg-mon/grafana/tntphoto-loki.yaml"
    alert_rules = root / ALERTS.name
    rules = ALERTS.read_text(encoding="utf-8").replace("interval: 1m", "interval: 10s")
    rules = re.sub(r"(?m)^        for: [1-5]m$", "        for: 0s", rules)
    alert_rules.write_text(rules, encoding="utf-8")
    config = root / "alertmanager.yml"
    config.write_text(
        "route:\n  receiver: discard\nreceivers:\n  - name: discard\n",
        encoding="utf-8",
    )
    return {
        "services": {
            "alertmanager": {
                "image": rendered["alertmanager"]["image"],
                "command": [
                    "--config.file=/etc/alertmanager/alertmanager.yml",
                    "--cluster.listen-address=",
                ],
                "volumes": [f"{config}:/etc/alertmanager/alertmanager.yml:ro"],
                "ports": ["127.0.0.1::9093"],
            },
            "grafana": {
                "image": rendered["grafana"]["image"],
                "entrypoint": rendered["grafana"]["entrypoint"],
                "environment": {"GF_ANALYTICS_REPORTING_ENABLED": "false"},
                "volumes": [
                    f"{alert_rules}:/etc/grafana/provisioning/alerting/{ALERTS.name}:ro",
                    f"{datasource}:/etc/grafana/provisioning/datasources/{datasource.name}:ro",
                ],
                "ports": ["127.0.0.1::3000"],
            },
            "loki": {
                "image": rendered["loki"]["image"],
                "command": ["-config.file=/etc/loki/config.yaml"],
                "volumes": [
                    f"{ROOT / '_persistent/loki/config.yaml'}:/etc/loki/config.yaml:ro"
                ],
                "ports": ["127.0.0.1::3100"],
            },
        },
    }


def values(loki, expressions):
    """Get scalar results from the exact provisioned LogQL expressions."""
    return {
        name: tuple(
            float(item["value"][1])
            for item in http(
                f"{loki}/loki/api/v1/query?{urlencode({'query': expression})}"
            )["data"]["result"]
        )
        for name, expression in expressions.items()
    }


def push(loki, samples):
    """Ingest synthetic utilization records only."""
    base = time.time_ns()
    lines = [
        (
            str(base - seconds * 1_000_000_000),
            json.dumps(
                {
                    "event": "nginx_private_log_usage",
                    "state": state,
                    "used_percent": percent,
                    "reopen_pending": pending,
                },
                separators=(",", ":"),
            ),
        )
        for seconds, state, percent, pending in samples
    ]
    http(f"{loki}/loki/api/v1/push", {"streams": [{"stream": STREAM, "values": lines}]})


def check_alerts(endpoints):
    """Evaluate every condition and verify the single targeted forwarding path."""
    grafana, loki, alertmanager = (
        endpoints[name] for name in ("grafana", "loki", "alertmanager")
    )
    wait_for(lambda: http(f"{loki}/ready") == b"ready\n", "Loki readiness")
    rules_api = f"{grafana}/api/v1/provisioning/alert-rules"
    wait_for(
        lambda: isinstance(http(rules_api, authenticated=True), list),
        "Grafana provisioning",
    )
    rules = http(rules_api, authenticated=True)
    expressions = {rule["title"]: rule["data"][0]["model"]["expr"] for rule in rules}
    assert set(expressions) == {HEARTBEAT, *SYMPTOMS}
    assert all(rule["notification_settings"]["receiver"] == RECEIVER for rule in rules)

    def alerts():
        return [
            alert["labels"]["alertname"]
            for alert in http(f"{alertmanager}/api/v2/alerts")
        ]

    wait_for(
        lambda: values(loki, expressions)
        == dict.fromkeys(SYMPTOMS, (0.0,)) | {HEARTBEAT: (1.0,)},
        "the missing heartbeat expression",
    )
    wait_for(
        lambda: alerts().count(HEARTBEAT) == 1,
        "one heartbeat notification at Alertmanager",
    )

    push(loki, [(180, "ready", 10, 0)])
    wait_for(
        lambda: values(loki, expressions) == dict.fromkeys(expressions, (0.0,)),
        "healthy telemetry suppresses all conditions",
    )
    push(
        loki,
        [
            (3, "eviction_error", 80, 1),
            (2, "rotation_error", 82, 1),
            (1, "rotation_error", 83, 1),
        ],
    )
    wait_for(
        lambda: values(loki, expressions)
        == dict.fromkeys(SYMPTOMS, (1.0,)) | {HEARTBEAT: (0.0,)},
        "pressure, repeated errors and pending reopen expressions",
    )
    wait_for(
        lambda: all(alerts().count(name) == 1 for name in SYMPTOMS),
        "one forwarded alert per graded symptom",
    )


def test_alerts(root):
    """Run against disposable services with a non-notifying Alertmanager receiver."""
    config = root / "compose.json"
    config.write_text(json.dumps(fixture_model(root)), encoding="utf-8")
    compose = ("docker", "compose", "-f", str(config), "-p", root.name)
    try:
        run(*compose, "up", "-d")
        endpoints = {
            service: f"http://{run(*compose, 'port', service, port)}"
            for service, port in (
                ("grafana", "3000"),
                ("loki", "3100"),
                ("alertmanager", "9093"),
            )
        }
        check_alerts(endpoints)
    except Exception:
        print(run(*compose, "logs", "--tail", "60", check=False))
        raise
    finally:
        run(*compose, "down", "-v", "-t", "5", check=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="tntphoto-alerts-") as directory:
        test_alerts(Path(directory))
    print("Grafana/Loki conditions and single Alertmanager delivery passed")
