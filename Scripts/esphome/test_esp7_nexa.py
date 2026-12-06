"""Compile and run the ESP-7 Nexa actions on ESPHome host with an inert RMT stand-in."""

import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml

BUTTONS = {
    "Nexa Nere OFF": "test_nere_off",
    "Nexa Nere ON": "test_nere_on",
    "Nexa Uppe OFF": "test_uppe_off",
    "Nexa Uppe ON": "test_uppe_on",
}


def make_host_config(source_path):
    """Keep the real scripts, switches, preferences, and transmitter callbacks."""
    # Treat explicit tags as plain scalars and never resolve production secrets.
    loader = yaml.SafeLoader(source_path.read_text(encoding="utf-8"))
    loader.yaml_constructors = {
        **loader.yaml_constructors,
        "!lambda": yaml.SafeLoader.construct_scalar,
        "!secret": yaml.SafeLoader.construct_scalar,
    }
    try:
        source = loader.get_single_data()
    finally:
        loader.dispose()
    boot = source["esphome"]["on_boot"]
    rf = next(item for item in source["remote_transmitter"] if item["id"] == "rf_tx")
    assert rf["eot_level"] is False and rf["non_blocking"] and rf["pin"] == "GPIO7"
    buttons = [
        {**entry, "id": BUTTONS[entry["name"]]}
        for entry in source["button"]
        if entry["name"] in BUTTONS
    ]
    assert len(buttons) == len(BUTTONS)
    scripts = source["script"]
    send = next(script for script in scripts if script["id"] == "nexa_send")
    assert send["mode"] == "queued" and 4 <= send["max_runs"] <= 16
    steps = send["then"]
    rf_actions = [
        action for action in steps if "remote_transmitter.transmit_nexa" in action
    ]
    (rf_action,) = rf_actions
    frame = rf_action["remote_transmitter.transmit_nexa"]
    assert {k: frame[k] for k in ("device", "group", "level", "repeat")} == {
        "device": 0xA2366,
        "group": 0,
        "level": 0,
        "repeat": {"times": 10, "wait_time": "10ms"},
    }
    assert frame["transmitter_id"] == "rf_tx"
    # Use the actual frame expressions and the actual start/completion actions.
    steps[steps.index(rf_action)] = {
        "lambda": (
            f'const auto channel_value = [&]() {{ {frame["channel"]} }}();\n'
            f'const auto state_value = [&]() {{ {frame["state"]} }}();\n'
            "id(test_wire).execute(channel_value, state_value);"
        )
    }
    scripts.append(
        {
            "id": "test_wire",
            "parameters": {"channel": "int", "state": "int"},
            "then": [
                {
                    "lambda": (
                        "assert(!id(rf_tx_in_progress));\n"
                        'ESP_LOGI("scenario", "wire start %d %d", channel, state);'
                    )
                },
                *rf["on_transmit"],
                {"delay": "20ms"},
                *rf["on_complete"],
                {
                    "lambda": (
                        "id(test_frames_completed)++;\n"
                        'ESP_LOGI("scenario", "wire complete %d %d", channel, state);'
                    )
                },
            ],
        }
    )
    test_boot = {
        "priority": -200,
        "then": [
            {"delay": "60ms"},
            {"lambda": """
                  if (std::getenv("NEXA_MEMORY_TEST") != nullptr) {
                    assert(id(nexa_nere).has_state() && !id(nexa_nere).state);
                    assert(id(nexa_uppe).has_state() && id(nexa_uppe).state);
                    assert(static_cast<switch_::Switch *>(id(nexa_nere))->assumed_state());
                    assert(static_cast<switch_::Switch *>(id(nexa_uppe))->assumed_state());
                    std::exit(0);
                  }
                  assert(!id(nexa_nere).has_state() && !id(nexa_uppe).has_state());
                  id(nexa_nere).add_on_state_callback([](bool state) {
                    ESP_LOGI("scenario", "published %d %d", 0, static_cast<int>(state));
                  });
                  id(nexa_uppe).add_on_state_callback([](bool state) {
                    ESP_LOGI("scenario", "published %d %d", 1, static_cast<int>(state));
                  });
                  // A raw proxy frame already owns the transmitter.
                  id(test_wire).execute(-1, -1);
                """},
            {"button.press": "test_nere_on"},
            {"switch.turn_on": "nexa_uppe"},
            {"button.press": "test_nere_on"},
            {"switch.turn_off": "nexa_nere"},
            {
                "wait_until": {
                    "condition": {"lambda": "return id(test_frames_completed) == 5;"},
                    "timeout": "3s",
                }
            },
            {"lambda": """
                  assert(id(test_frames_completed) == 5);
                  assert(id(nexa_nere).has_state() && !id(nexa_nere).state);
                  assert(id(nexa_uppe).has_state() && id(nexa_uppe).state);
                """},
            {"delay": "1100ms"},
            {"lambda": "assert(global_preferences->sync()); std::exit(0);"},
        ],
    }
    return {
        "esphome": {"name": "esp7-nexa-fixture", "on_boot": [boot, test_boot]},
        "host": {},
        "logger": {},
        "globals": [
            *source["globals"],
            {"id": "test_frames_completed", "type": "int", "initial_value": "0"},
        ],
        "button": buttons,
        "script": scripts,
        "switch": source["switch"],
    }


def main():
    """Run two real native boots using temporary host preference storage."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Path to the public esp-7.yaml")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work_path:
        work = Path(work_path)
        fixture = work / "esp7-nexa-fixture.yaml"
        fixture.write_text(
            yaml.safe_dump(make_host_config(args.source)), encoding="utf-8"
        )
        subprocess.run(["esphome", "compile", str(fixture)], check=True)
        (program,) = (work / ".esphome" / "build").glob("**/program")
        env = {**os.environ, "ESPHOME_PREFDIR": str(work / "prefs")}
        env.pop("NEXA_MEMORY_TEST", None)
        fresh = subprocess.run(
            [str(program)],
            capture_output=True,
            check=False,
            env=env,
            text=True,
            timeout=10,
        )
        assert fresh.returncode == 0, fresh.stdout + fresh.stderr
        expected_frames = [(-1, -1), (0, 1), (1, 1), (0, 1), (0, 0)]
        assert re.findall(r"wire (start|complete) (-?\d+) (-?\d+)", fresh.stdout) == [
            (event, str(channel), str(state))
            for channel, state in expected_frames
            for event in ("start", "complete")
        ], fresh.stdout
        assert re.findall(r"published (\d) (\d)", fresh.stdout) == [
            ("0", "1"),
            ("1", "1"),
            ("0", "0"),
        ], fresh.stdout
        remembered = subprocess.run(
            [str(program)],
            capture_output=True,
            check=False,
            env={**env, "NEXA_MEMORY_TEST": "1"},
            text=True,
            timeout=10,
        )
        assert remembered.returncode == 0, remembered.stdout + remembered.stderr
        assert "wire start" not in remembered.stdout, remembered.stdout
    print(
        "Fresh and remembered boot, button/switch state, repeat and RF FIFO checks passed"
    )


if __name__ == "__main__":
    main()
