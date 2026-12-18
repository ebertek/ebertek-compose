"""Protect the receiver freeze and the scheduled workload during handoff."""

import hashlib
import unittest
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    raise SystemExit("Resource checks require Python 3.11 or later") from None

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "komodo/resources.toml").read_text(encoding="utf-8")
RESOURCES = tomllib.loads(SOURCE)
GLOBAL = "Global Auto Update"
RELEASED = {
    "ygg-birdnet",
    "ygg-gramps",
    "ygg-home",
    "ygg",
    "tntphoto",
    "ebertek",
    "ygg-other",
    "ygg-immich",
    "ygg-download",
    "ygg-arr",
}


class FrozenResources(unittest.TestCase):
    """Check the legacy source without connecting to a deployment host."""

    def test_receivers(self):
        """Keep linked stacks, repos and the non-deleting reader inert."""
        stacks = RESOURCES["stack"]
        names = {row["name"] for row in stacks}
        self.assertEqual(len(names), 14 - len(RELEASED))
        self.assertEqual(len(names), len(stacks))
        startup = ROOT / "Scripts/startup/32-ygg-compose.sh"
        script = startup.read_text(encoding="utf-8")
        self.assertFalse(names & RELEASED)
        routes = script.split("readonly -a STACKS=(\n", 1)[1].split("\n)", 1)[0]
        paths = [line.strip().strip('"') for line in routes.splitlines()]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(
            set(paths), names - {"ebertek", "tntphoto", "ygg", "ygg-komodo"}
        )
        for row in stacks:
            self.assertEqual(row["config"]["linked_repo"], "ygg-compose")
        (reader,) = RESOURCES["resource_sync"]
        for row in [reader, *stacks, *RESOURCES["repo"]]:
            self.assertIs(row["config"]["webhook_enabled"], False)
        for flag in (
            "managed",
            "delete",
            "pending_alert",
            "include_variables",
            "include_user_groups",
        ):
            self.assertIs(reader["config"][flag], False)

    def test_frozen_chain(self):
        """Manually invoking the retired chain must not release anything."""
        jobs = {row["name"]: row["config"] for row in RESOURCES["procedure"]}
        jobs.update({row["name"]: row["config"] for row in RESOURCES["action"]})
        for name in (GLOBAL, "ygg-compose-gitops", "Pull ygg-compose"):
            config = jobs[name]
            for flag in ("schedule_enabled", "webhook_enabled"):
                self.assertIs(config[flag], False)
            for stage in config.get("stage", []):
                self.assertIs(stage["enabled"], False)
                for command in stage["executions"]:
                    self.assertIs(command["enabled"], False)
        pull = jobs["Pull ygg-compose"]
        self.assertIs(pull["run_at_startup"], False)
        self.assertEqual(
            pull["file_contents"],
            'throw new Error("Legacy checkout updates are frozen");',
        )

    def test_schedules(self):
        """Pin the twelve complete operational blocks, including literal escapes."""
        blocks = []
        disabled = []
        for block in SOURCE.split("\n##\n"):
            resource = tomllib.loads(block)
            self.assertEqual(len(resource), 1)
            rows = next(iter(resource.values()))
            (row,) = rows
            config = row["config"]
            if config.get("schedule"):
                if config["schedule_enabled"]:
                    blocks.append(block.strip())
                else:
                    disabled.append(row["name"])
        self.assertEqual(disabled, [GLOBAL])
        self.assertEqual(len(blocks), 12)
        self.assertEqual(
            hashlib.sha256("\n".join(sorted(blocks)).encode()).hexdigest(),
            "673bf544265b829f0791afed26c7ad37cf8c6e59cb84d4bfbef7d955634701a1",
        )
