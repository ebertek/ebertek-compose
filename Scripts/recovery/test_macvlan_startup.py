"""Check startup network creation against the bootstrap identity validator."""

import ipaddress
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bootstrap

NETWORK = {
    "YGG_RECOVERY_NETWORK": "1",
    "YGG_DOCKER_NET": "recovery-test",
    "YGG_PARENT": "eth1",
    "YGG_HOST_IFACE": "recovery-host",
    "YGG_DOCKER_SUBNET4": "192.0.2.0/24",
    "YGG_DOCKER_GATEWAY4": "192.0.2.1",
    "YGG_DOCKER_RANGE4": "192.0.2.128/25",
    "YGG_HOST_ADDR4": "192.0.2.129/32",
    "YGG_DOCKER_SUBNET6": "2001:db8:1::/64",
    "YGG_DOCKER_GATEWAY6": "2001:db8:1::1",
    "YGG_DOCKER_RANGE6": "2001:db8:1:0:1::/80",
    "YGG_HOST_ADDR6": "2001:db8:1:0:1::1/128",
}
DOCKER_STUB = """
import json
import os
import sys
from pathlib import Path

arguments = sys.argv[1:]
if arguments == ["info"]:
    raise SystemExit(0)
if arguments[:2] == ["network", "inspect"]:
    raise SystemExit(0 if os.environ.get("TEST_NETWORK_EXISTS") == "1" else 1)
if arguments[:2] == ["network", "create"]:
    Path(os.environ["TEST_NETWORK_ARGUMENTS"]).write_text(json.dumps(arguments))
    raise SystemExit(0)
raise SystemExit(9)
"""


def startup_arguments(directory, existing=False):
    """Run the actual script with a stub that cannot contact a Docker daemon."""
    stub = directory / "docker"
    stub.write_text(f"#!{sys.executable}\n{DOCKER_STUB}", encoding="utf-8")
    stub.chmod(0o700)
    arguments = directory / "arguments.json"
    environment = {
        **os.environ,
        **NETWORK,
        "PATH": str(directory) + os.pathsep + os.environ["PATH"],
        "TEST_NETWORK_ARGUMENTS": str(arguments),
        "TEST_NETWORK_EXISTS": "1" if existing else "0",
    }
    subprocess.run(
        ["bash", str(bootstrap.REPO / "Scripts/startup/31-macvlan-docker.sh")],
        env=environment,
        capture_output=True,
        check=True,
        timeout=10,
    )
    return (
        json.loads(arguments.read_text(encoding="utf-8")) if arguments.exists() else []
    )


def ipam_from_arguments(arguments):
    """Model Docker CLI's shared aux-address map and per-subnet association."""
    auxiliary = {}
    for argument in arguments:
        if argument.startswith("--aux-address="):
            name, value = argument.removeprefix("--aux-address=").split("=", 1)
            auxiliary[name] = value
    result = []
    for family in (4, 6):
        subnet = NETWORK[f"YGG_DOCKER_SUBNET{family}"]
        result.append(
            {
                "Subnet": subnet,
                "Gateway": NETWORK[f"YGG_DOCKER_GATEWAY{family}"],
                "IPRange": NETWORK[f"YGG_DOCKER_RANGE{family}"],
                "AuxiliaryAddresses": {
                    name: value
                    for name, value in auxiliary.items()
                    if ipaddress.ip_address(value) in ipaddress.ip_network(subnet)
                },
            }
        )
    return result


class NetworkTests(unittest.TestCase):
    """Keep both address reservations and accept a network created on the first run."""

    def test_new_network_preserves_both_reservations_and_passes_resume(self):
        """Distinct CLI map keys survive creation and the next activation check."""
        with tempfile.TemporaryDirectory() as root:
            arguments = startup_arguments(Path(root))
        ipam = ipam_from_arguments(arguments)
        for row, family in zip(ipam, (4, 6)):
            self.assertEqual(
                row["AuxiliaryAddresses"],
                {f"host{family}": NETWORK[f"YGG_HOST_ADDR{family}"].split("/", 1)[0]},
            )
        output = "\t".join(json.dumps(value) for value in ("macvlan", "eth1", ipam))
        with patch.object(bootstrap, "run", side_effect=["recovery-test\n", output]):
            bootstrap.verify_existing_macvlan(NETWORK)

    def test_existing_network_is_not_recreated(self):
        """The startup script leaves an existing network in place."""
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(startup_arguments(Path(root), existing=True), [])

    def test_correct_legacy_reservations_are_accepted(self):
        """Existing API-created networks can reserve both families as host."""
        ipam = ipam_from_arguments([])
        for row, family in zip(ipam, (4, 6)):
            row["AuxiliaryAddresses"] = {
                "host": NETWORK[f"YGG_HOST_ADDR{family}"].split("/", 1)[0]
            }
        output = "\t".join(json.dumps(value) for value in ("macvlan", "eth1", ipam))
        with patch.object(bootstrap, "run", side_effect=["recovery-test\n", output]):
            bootstrap.verify_existing_macvlan(NETWORK)

    def test_missing_ipv4_reservation_is_rejected(self):
        """The legacy duplicate-key result must not pass the recovery identity gate."""
        ipam = ipam_from_arguments(
            [f"--aux-address=host6={NETWORK['YGG_HOST_ADDR6'].split('/', 1)[0]}"]
        )
        output = "\t".join(json.dumps(value) for value in ("macvlan", "eth1", ipam))
        with (
            patch.object(bootstrap, "run", side_effect=["recovery-test\n", output]),
            self.assertRaisesRegex(
                bootstrap.Blocked, "DOCKER_NETWORK_IDENTITY_MISMATCH"
            ),
        ):
            bootstrap.verify_existing_macvlan(NETWORK)


if __name__ == "__main__":
    unittest.main()
