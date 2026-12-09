"""Exercise the tntphoto Nginx config against disposable Docker services."""

import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parents[1]
OLD_IP = "172.31.246.10"
NEW_IP = "172.31.246.11"
PING_PATH = "/_fpm_ping"
POOL_PATH = "/usr/local/etc/php-fpm.d/zz-healthcheck.conf"
HTTP_ERROR_LOG = "/run/nginx-private/http-error.log"
ERROR_QUERY = "private-upstream-marker"
WATCHDOG_ID = "00000000-0000-4000-8000-000000000001"
HTTP_SITES = {
    "tnt.photo": "tnt",
    "ebertek.com": "ebertek",
    "linda-ebert.com": "linda",
}
TLS_SITES = {
    **HTTP_SITES,
    **{f"www.{host}": content for host, content in HTTP_SITES.items()},
    "luxy.ebertek.com": "luxy",
}


def run(*args, check=True, stderr=None):
    """Run a command and capture its standard output."""
    return subprocess.run(
        args, check=check, stdout=subprocess.PIPE, stderr=stderr, text=True, timeout=180
    ).stdout.strip()


def expect(actual, expected):
    """Fail with the actual and expected test results."""
    if actual != expected:
        raise AssertionError(f"Expected {expected!r}, got {actual!r}")


def wait_for(operation, expected, description):
    """Wait for a bounded Docker or HTTP state transition."""
    end = time.monotonic() + 60
    while time.monotonic() < end:
        actual = operation()
        if actual == expected:
            return
        time.sleep(1)
    raise AssertionError(f"{description}: expected {expected!r}, got {actual!r}")


def write(root, relative, content):
    """Write a disposable fixture file."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def make_fixtures(root):
    """Create test certificates and shared files with no application secrets."""
    shutil.copytree(STACK / "nginx", root / "nginx")
    (root / "php-ini").mkdir()
    write(root, "logging.conf", "[www]\n")
    for domain in ("tnt.photo", "ebertek.com", "linda-ebert.com", "ebi.nu_ecc"):
        archive = root / "ssl" / "archive" / domain
        archive.mkdir(parents=True)
        key = str(archive / f"{domain.removesuffix('_ecc')}.key")
        run("openssl", "genrsa", "-out", key, "2048")
        run(
            "openssl",
            "req",
            "-x509",
            "-days",
            "1",
            "-subj",
            f"/CN={domain}",
            "-key",
            key,
            "-out",
            str(archive / "fullchain.cer"),
        )
    write(root, "html/index.php", '<?php echo "tnt";')
    write(root, "html/.fixture", "private-file")
    for host, content in TLS_SITES.items():
        if host not in ("tnt.photo", "www.tnt.photo") and not host.startswith("www."):
            write(root, f"ebertek/{host}/index.php", f'<?php echo "{content}";')
    write(
        root,
        "ebertek/YOURLS/yourls-loader.php",
        '<?php header("Location: https://example.invalid/fixture", true, 302);',
    )
    write(root, "acme/.well-known/acme-challenge/fixture", "acme-token")
    write(
        root,
        "watchdog.php",
        '<?php echo $_SERVER["REQUEST_METHOD"], "|", '
        'strlen(file_get_contents("php://input")), "|", $_SERVER["HTTP_HOST"];',
    )


def configure(root):
    """Use production mounts and probes with temporary data and a unique project."""
    model = json.loads(
        run(
            "docker",
            "compose",
            "-f",
            str(STACK / "compose.yaml"),
            "config",
            "--no-env-resolution",
            "--format",
            "json",
        )
    )
    nginx = model["services"]["nginx"]
    wordpress = model["services"]["wordpress"]
    model["services"] = {
        "nginx": nginx,
        "wordpress": wordpress,
        "healthchecks-watchdog": {
            "image": wordpress["image"],
            "entrypoint": ["php", "-S", "0.0.0.0:8000", "/watchdog.php"],
            "healthcheck": {"disable": True},
            "networks": ["watchdog_net"],
            "volumes": [f"{root / 'watchdog.php'}:/watchdog.php:ro"],
        },
    }
    model.pop("volumes", None)
    model["networks"] = {
        "wp_net": {"ipam": {"config": [{"subnet": "172.31.246.0/24"}]}},
        "watchdog_net": {},
    }
    wordpress.pop("depends_on")
    wordpress["entrypoint"] = ["php-fpm", "-F"]
    wordpress["command"] = []
    wordpress["networks"]["wp_net"] = {"ipv4_address": OLD_IP}
    nginx["ports"] = ["127.0.0.1::80", "127.0.0.1::443"]
    # Preserve the real probe command and retry count, and shorten test waits.
    nginx["healthcheck"].update(interval="2s", start_period="0s")
    fixture_mounts = {
        "/var/www/html": "html",
        "/etc/nginx/ssl": "ssl",
        "/var/www/certbot": "acme",
        "/var/www/ebertek": "ebertek",
        "/usr/local/etc/php/conf.d": "php-ini",
        "/usr/local/etc/php-fpm.d/zzz-logging.conf": "logging.conf",
    }
    for service in (nginx, wordpress):
        service.pop("container_name")
        service.pop("env_file", None)
        for volume in service["volumes"]:
            if volume["type"] != "bind":
                continue
            source = Path(volume["source"])
            if source.is_relative_to(STACK):
                volume["source"] = str(root / source.relative_to(STACK))
            elif source.is_relative_to("/mnt/data"):
                volume["source"] = str(root / fixture_mounts[volume["target"]])
    return model


def request(port, host, path="/", *, tls=False, extra=()):
    """Request a fixture virtual host over the loopback-published test port."""
    scheme = "https" if tls else "http"
    result = run(
        "curl",
        "--noproxy",
        "*",
        "-ksS",
        "--max-time",
        "8",
        "--resolve",
        f"{host}:{port}:127.0.0.1",
        "-H",
        f"Host: {host}",
        "-w",
        "\n%{http_code}",
        *extra,
        f"{scheme}://{host}:{port}{path}",
    )
    body, _, code = result.rpartition("\n")
    return int(code), body


def verify_mounts(compose, nginx_id, root):
    """Check the complete include set and visibility after a Git-style replace."""
    dump = run(*compose, "exec", "-T", "nginx", "nginx", "-T")
    loaded = set(
        re.findall(r"^# configuration file /etc/nginx/(.+):$", dump, re.MULTILINE)
    )
    expect(
        loaded,
        {
            "nginx.conf",
            "mime.types",
            "fastcgi_params",
            "conf.d/default.conf",
            "conf.d/fpm-healthcheck.conf",
            "conf.d/ygg-watchdog.conf",
            "snippets/dotfile.conf",
            "snippets/php-fpm.conf",
        },
    )
    mounts = json.loads(run("docker", "inspect", "-f", "{{json .Mounts}}", nginx_id))
    destinations = {entry["Destination"]: entry["RW"] for entry in mounts}
    expect(
        {
            name: rw
            for name, rw in destinations.items()
            if name.startswith("/etc/nginx")
        },
        {
            "/etc/nginx/nginx.conf": False,
            "/etc/nginx/mime.types": False,
            "/etc/nginx/fastcgi_params": False,
            "/etc/nginx/conf.d": False,
            "/etc/nginx/snippets": False,
            "/etc/nginx/ssl": False,
        },
    )
    expect(
        run(
            *compose,
            "exec",
            "-T",
            "nginx",
            "stat",
            "-c",
            "%a:%U:%G",
            "/run/nginx-private",
        ),
        "710:root:nginx",
    )
    source = root / "nginx/conf.d/default.conf"
    marker = "# atomically replaced fixture"
    replacement = source.with_suffix(".tmp")
    replacement.write_text(
        source.read_text(encoding="utf-8") + marker + "\n", encoding="utf-8"
    )
    replacement.replace(source)
    expect(
        run(
            *compose,
            "exec",
            "-T",
            "nginx",
            "tail",
            "-n",
            "1",
            "/etc/nginx/conf.d/default.conf",
        ),
        marker,
    )


def verify_routes(compose, http, https):
    """Exercise all configured site routes and the private probe boundary."""
    for host, content in TLS_SITES.items():
        expect(request(https, host, tls=True), (200, content))
        expect(request(https, host, PING_PATH, tls=True)[0], 404)
    for host, content in HTTP_SITES.items():
        expect(request(http, host), (200, content))
        expect(request(http, f"www.{host}"), (200, content))
    for host in (*HTTP_SITES, "x.tnt.photo"):
        expect(
            request(http, host, "/.well-known/acme-challenge/fixture"),
            (200, "acme-token"),
        )
    for port, tls in ((http, False), (https, True)):
        expect(
            request(port, "x.tnt.photo", "/fixture", tls=tls, extra=("-D", "-"))[1]
            .lower()
            .find("location: https://example.invalid/fixture")
            >= 0,
            True,
        )
        expect(request(port, "x.tnt.photo", "/fixture", tls=tls)[0], 302)
        expect(request(port, "x.tnt.photo", PING_PATH, tls=tls)[0], 404)
    expect(request(https, "tnt.photo", "/.fixture", tls=True)[0], 403)
    expect(
        run(
            *compose,
            "exec",
            "-T",
            "wordpress",
            "php",
            "-r",
            '$s = @stream_socket_client("tcp://nginx:18081", $e, $m, 2); '
            'echo $s === false ? "private" : "reachable";',
        ),
        "private",
    )

    watchdog = "watchdog.ebi.nu"
    ping = f"/ping/{WATCHDOG_ID}"
    expect(request(https, watchdog, "/", tls=True)[0], 404)
    expect(request(https, watchdog, PING_PATH, tls=True)[0], 404)
    expect(request(https, watchdog, ping, tls=True)[0], 403)
    expect(
        request(https, watchdog, "/ping/malformed", tls=True, extra=("-X", "POST"))[0],
        404,
    )
    expect(
        request(https, watchdog, ping, tls=True, extra=("--data", "discarded")),
        (200, "POST|0|127.0.0.1:18000"),
    )
    expect(
        request(https, watchdog, ping, tls=True, extra=("--data", "x" * 16385))[0],
        413,
    )
    expect(
        request(
            https,
            "tnt.photo",
            "/?private-query",
            tls=True,
            extra=("-H", "Authorization: Bearer private-token"),
        ),
        (200, "tnt"),
    )


def address(container):
    """Report the fixture container's sole network address."""
    return run(
        "docker",
        "inspect",
        "-f",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
        container,
    )


def health(container):
    """Report the container's Docker health status."""
    return run("docker", "inspect", "-f", "{{.State.Health.Status}}", container)


def nginx_pids(container):
    """Report only Nginx processes, including its master and workers."""
    rows = run("docker", "top", container, "-eo", "pid,comm").splitlines()[1:]
    return {
        int(pid) for pid, command in (row.split() for row in rows) if command == "nginx"
    }


def verify_logs(nginx_id):
    """Verify structured outcomes without exposing private fixture data."""
    logs = run("docker", "logs", nginx_id, stderr=subprocess.STDOUT)
    for secret in (
        WATCHDOG_ID,
        "private-query",
        "private-token",
        PING_PATH,
        ERROR_QUERY,
    ):
        expect(secret in logs, False)
    local_errors = run("docker", "exec", nginx_id, "cat", HTTP_ERROR_LOG)
    expect(ERROR_QUERY in local_errors, True)
    expect("upstream" in local_errors, True)
    expect(WATCHDOG_ID in local_errors, False)
    entries = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
    expect(
        any(
            entry.get("status") == 502 and entry["server_name"] == "tnt.photo"
            for entry in entries
        ),
        True,
    )
    expect(
        any(
            entry.get("upstream_addr") == f"{NEW_IP}:9000" and entry["status"] == 200
            for entry in entries
        ),
        True,
    )


def has_private_marker(container, filename, marker):
    """Check a marker without writing any private log content to test output."""
    return (
        run(
            "docker",
            "exec",
            container,
            "sh",
            "-c",
            'grep -Fq -- "$1" "$2" && printf present',
            "sh",
            marker,
            filename,
            check=False,
            stderr=subprocess.DEVNULL,
        )
        == "present"
    )


def stalled_reopen_reported(container, marker):
    """Check that pressure telemetry reports a pending log after master reopen."""
    logs = run("docker", "logs", container, stderr=subprocess.STDOUT)
    expect(marker in logs, False)
    return any(
        entry.get("event") == "nginx_private_log_usage"
        and entry.get("reopen_pending") == 1
        and entry.get("sampled_percent", 0) >= 75
        for entry in (
            json.loads(line) for line in logs.splitlines() if line.startswith("{")
        )
    )


def verify_stalled_worker(container, https):
    """Keep the old inode named when a stopped worker cannot reopen it."""
    prefix = ("docker", "exec", container)
    rows = run(*prefix, "ps", "-o", "pid,ppid,comm").splitlines()[1:]
    worker = next(
        pid
        for pid, parent, command in (row.split() for row in rows)
        if parent == "1" and command == "nginx"
    )
    marker = "private-stalled-worker-fixture"
    expect(request(https, "tnt.photo", f"/.fixture?{marker}", tls=True)[0], 403)
    run(*prefix, "kill", "-STOP", worker)
    try:
        run(
            *prefix,
            "sh",
            "-c",
            "dd if=/dev/zero bs=1M count=11 status=none of=/run/nginx-private/fixture-fill && "
            'dd if=/dev/zero bs=1M count=2 status=none >> "$1"',
            "sh",
            HTTP_ERROR_LOG,
        )
        wait_for(
            lambda: stalled_reopen_reported(container, marker),
            True,
            "An unresponsive worker's reopen stays pending under pressure",
        )
        run(*prefix, "test", "-f", HTTP_ERROR_LOG)
        expect(has_private_marker(container, f"{HTTP_ERROR_LOG}.pending", marker), True)
        expect(has_private_marker(container, f"{HTTP_ERROR_LOG}.1", marker), False)
    finally:
        run(*prefix, "rm", "-f", "/run/nginx-private/fixture-fill", check=False)
        run(*prefix, "kill", "-CONT", worker)
    wait_for(
        lambda: has_private_marker(container, f"{HTTP_ERROR_LOG}.1", marker),
        True,
        "Resume and reopen the worker before archiving its old log",
    )


def verify_log_rotation(container, https):
    """Rotate real worker logs, then force archive eviction under pressure."""
    prefix = ("docker", "exec", container)
    markers = tuple(f"private-rotation-fixture-{index}" for index in range(4))
    for marker in markers[:3]:
        expect(request(https, "tnt.photo", f"/.fixture?{marker}", tls=True)[0], 403)
        wait_for(
            lambda marker=marker: has_private_marker(container, HTTP_ERROR_LOG, marker),
            True,
            "Nginx workers write to the current log",
        )
        run(
            *prefix,
            "sh",
            "-c",
            'dd if=/dev/zero bs=1M count=2 status=none >> "$1"',
            "sh",
            HTTP_ERROR_LOG,
        )
        wait_for(
            lambda marker=marker: has_private_marker(
                container, f"{HTTP_ERROR_LOG}.1", marker
            ),
            True,
            "Nginx reopened the log and rotated the archive",
        )
    expect(has_private_marker(container, f"{HTTP_ERROR_LOG}.2", markers[1]), True)
    expect(
        run(*prefix, "ls", "-1", "/run/nginx-private").splitlines(),
        ["http-error.log", "http-error.log.1", "http-error.log.2"],
    )
    expect(
        run(*prefix, "stat", "-c", "%a:%U:%G", f"{HTTP_ERROR_LOG}.1"), "600:root:root"
    )
    expect(
        subprocess.run(
            (
                "docker",
                "exec",
                "--user",
                "nobody",
                container,
                "test",
                "-r",
                HTTP_ERROR_LOG,
            ),
            check=False,
            timeout=30,
        ).returncode,
        1,
    )

    expect(request(https, "tnt.photo", f"/.fixture?{markers[3]}", tls=True)[0], 403)
    expect(has_private_marker(container, HTTP_ERROR_LOG, markers[3]), True)
    run(
        *prefix,
        "sh",
        "-c",
        'dd if=/dev/zero bs=1M count=10 status=none >> "$1"',
        "sh",
        HTTP_ERROR_LOG,
    )

    def pressure_warning():
        logs = run("docker", "logs", container, stderr=subprocess.STDOUT)
        for marker in markers:
            expect(marker in logs, False)
        entries = [
            json.loads(line) for line in logs.splitlines() if line.startswith("{")
        ]
        return any(
            entry.get("event") == "nginx_private_log_usage"
            and entry["level"] == "warn"
            and entry["capacity_bytes"] == 16 * 1024 * 1024
            and entry["sampled_percent"] >= 75
            and entry["archives_evicted"] > 0
            for entry in entries
        )

    wait_for(
        pressure_warning, True, "Log utilization and archive eviction are reported"
    )
    wait_for(
        lambda: has_private_marker(container, f"{HTTP_ERROR_LOG}.1", markers[3]),
        True,
        "Newest diagnostics survive pressure eviction",
    )
    expect(request(https, "tnt.photo", "/", tls=True), (200, "tnt"))
    print(
        "Private log rotation, worker reopening, pressure eviction and telemetry passed"
    )


def verify_wordpress(compose, container, expected_image):
    """Check that the pinned published image supplies its probe and pool."""
    expect(re.fullmatch(r".+@sha256:[a-f0-9]{64}", expected_image) is not None, True)
    image = run("docker", "inspect", "-f", "{{.Config.Image}}", container)
    expect(image, expected_image)
    mounts = json.loads(run("docker", "inspect", "-f", "{{json .Mounts}}", container))
    expect(any(mount["Destination"] == POOL_PATH for mount in mounts), False)
    expect(health(container), "healthy")
    run(*compose, "exec", "-T", "wordpress", "/usr/local/bin/wordpress-healthcheck")
    print(f"Verified the published WordPress probe without a pool bind using {image}")


def exercise(root):
    """Remove PHP-FPM, then recover with a new IP and the same Nginx workers."""
    model = configure(root)
    config = root / "compose.json"

    def save():
        config.write_text(json.dumps(model), encoding="utf-8")

    save()
    # Resolve Compose against an isolated, unique project, never the source stack.
    compose = ("docker", "compose", "-f", str(config), "-p", root.name)
    try:
        run(*compose, "up", "-d", "--wait", "--wait-timeout", "90")
        nginx_id = run(*compose, "ps", "-q", "nginx")
        old_wordpress_id = run(*compose, "ps", "-q", "wordpress")
        verify_wordpress(
            compose, old_wordpress_id, model["services"]["wordpress"]["image"]
        )
        workers = nginx_pids(nginx_id)
        expect(len(workers) > 1, True)
        http, https = (
            run(*compose, "port", "nginx", str(port)).rsplit(":", 1)[1]
            for port in (80, 443)
        )
        verify_mounts(compose, nginx_id, root)
        wait_for(
            lambda: request(
                https,
                "watchdog.ebi.nu",
                f"/ping/{WATCHDOG_ID}",
                tls=True,
                extra=("--data", "discarded"),
            )[0],
            200,
            "watchdog fixture ready",
        )
        verify_routes(compose, http, https)

        def public_php():
            return request(https, "tnt.photo", tls=True)

        expect(address(old_wordpress_id), OLD_IP)
        run(*compose, "stop", "-t", "5", "wordpress")
        run(*compose, "rm", "-f", "-v", "wordpress")
        # Give the old address to a live container that cannot serve FastCGI.
        model["services"]["address-reuse"] = {
            "image": model["services"]["wordpress"]["image"],
            "entrypoint": ["sleep", "180"],
            "healthcheck": {"disable": True},
            "networks": {"wp_net": {"ipv4_address": OLD_IP}},
        }
        save()
        run(*compose, "up", "-d", "--no-deps", "address-reuse")
        expect(address(run(*compose, "ps", "-q", "address-reuse")), OLD_IP)
        wait_for(
            lambda: request(https, "tnt.photo", f"/?{ERROR_QUERY}", tls=True)[0],
            502,
            "PHP request fails with backend stopped",
        )
        wait_for(
            lambda: health(nginx_id), "unhealthy", "Nginx detects the FastCGI failure"
        )
        model["services"]["wordpress"]["networks"]["wp_net"]["ipv4_address"] = NEW_IP
        save()
        run(
            *compose,
            "up",
            "-d",
            "--no-deps",
            "--wait",
            "--wait-timeout",
            "65",
            "wordpress",
        )
        new_wordpress_id = run(*compose, "ps", "-q", "wordpress")
        expect(address(new_wordpress_id), NEW_IP)
        expect(new_wordpress_id != old_wordpress_id, True)
        verify_wordpress(
            compose, new_wordpress_id, model["services"]["wordpress"]["image"]
        )
        wait_for(public_php, (200, "tnt"), "PHP recovers at the new Docker IP")
        wait_for(lambda: health(nginx_id), "healthy", "Nginx health recovers")
        verify_logs(nginx_id)
        verify_stalled_worker(nginx_id, https)
        verify_log_rotation(nginx_id, https)
        expect(run(*compose, "ps", "-q", "nginx"), nginx_id)
        expect(nginx_pids(nginx_id), workers)
        expect(run("docker", "inspect", "-f", "{{.RestartCount}}", nginx_id), "0")

    finally:
        run(*compose, "down", "-t", "5", "-v", "--remove-orphans", check=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="tntphoto-test-") as directory:
        fixture = Path(directory)
        make_fixtures(fixture)
        exercise(fixture)
    print("tntphoto mount, routing, watchdog and FastCGI recovery checks passed")
