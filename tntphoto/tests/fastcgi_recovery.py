"""Exercise the tntphoto Nginx config against disposable Docker services."""

import argparse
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
    if (STACK / "php-fpm").is_dir():
        shutil.copytree(STACK / "php-fpm", root / "php-fpm")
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
        run(*compose, "exec", "-T", "nginx", "stat", "-c", "%a", "/run/nginx-private"),
        "700",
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
            entry["status"] == 502 and entry["server_name"] == "tnt.photo"
            for entry in entries
        ),
        True,
    )
    expect(
        any(
            entry["upstream_addr"] == f"{NEW_IP}:9000" and entry["status"] == 200
            for entry in entries
        ),
        True,
    )


def verify_image_adoption(compose, model, config, image, https):
    """Adopt the baked probe, then restore the prior image and pool bind."""
    services = model["services"]
    original = services["wordpress"]
    adopted = {
        **original,
        "image": image,
        "pull_policy": "never",
        "volumes": [
            mount for mount in original["volumes"] if mount["target"] != POOL_PATH
        ],
    }
    for service, has_pool_bind in ((adopted, False), (original, True)):
        services["wordpress"] = service
        config.write_text(json.dumps(model), encoding="utf-8")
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
        container = run(*compose, "ps", "-q", "wordpress")
        expect(
            run("docker", "inspect", "-f", "{{.Config.Image}}", container),
            service["image"],
        )
        mounts = json.loads(
            run("docker", "inspect", "-f", "{{json .Mounts}}", container)
        )
        expect(
            any(mount["Destination"] == POOL_PATH for mount in mounts), has_pool_bind
        )
        expect(health(container), "healthy")
        if not has_pool_bind:
            run(
                *compose,
                "exec",
                "-T",
                "wordpress",
                "/usr/local/bin/wordpress-healthcheck",
            )
        wait_for(
            lambda: request(https, "tnt.photo", tls=True),
            (200, "tnt"),
            "Nginx serves PHP after the image change",
        )
    print("WordPress image adoption without the compatibility bind and rollback passed")


def exercise(root, candidate_image):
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
        workers = run("docker", "top", nginx_id, "-eo", "pid,comm")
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
        run(*compose, "up", "-d", "--no-deps", "wordpress")
        new_wordpress_id = run(*compose, "ps", "-q", "wordpress")
        expect(address(new_wordpress_id), NEW_IP)
        expect(new_wordpress_id != old_wordpress_id, True)
        wait_for(public_php, (200, "tnt"), "PHP recovers at the new Docker IP")
        wait_for(lambda: health(nginx_id), "healthy", "Nginx health recovers")
        verify_logs(nginx_id)
        if candidate_image:
            verify_image_adoption(compose, model, config, candidate_image, https)
            wait_for(
                lambda: health(nginx_id), "healthy", "Nginx healthy after rollback"
            )
        expect(run(*compose, "ps", "-q", "nginx"), nginx_id)
        expect(run("docker", "top", nginx_id, "-eo", "pid,comm"), workers)
        expect(run("docker", "inspect", "-f", "{{.RestartCount}}", nginx_id), "0")

    finally:
        run(*compose, "down", "-t", "5", "-v", "--remove-orphans", check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wordpress-image", help="locally built candidate image to test"
    )
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tntphoto-test-") as directory:
        fixture = Path(directory)
        make_fixtures(fixture)
        exercise(fixture, arguments.wordpress_image)
    print("tntphoto mount, routing, watchdog and FastCGI recovery checks passed")
