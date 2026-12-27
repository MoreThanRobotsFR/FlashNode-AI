"""Règles pures des pipelines : refus avant exécution et résultat final."""

import json

import pytest

from conftest import BACKEND
from core.pipeline_rules import StepResult, continues_after_error, final_status, validate_pipeline
from security import SecurityError

OK, SIM, KO = StepResult("success"), StepResult("simulated"), StepResult("failed")
CONFIG = BACKEND.parent / "config"
SEQUENCES = json.loads((CONFIG / "gpio_sequences.json").read_text())
PINS = [p["id"] for p in json.loads((CONFIG / "gpio_mapping.json").read_text())["pins"]]


def check(*steps, simulated_mode=True, **pipeline):
    validate_pipeline({"steps": list(steps), **pipeline}, sequences=SEQUENCES, pins=PINS, simulated_mode=simulated_mode)


@pytest.mark.parametrize("steps, total, cancelled, expected", [
    ([OK, OK], 2, False, "completed"),
    ([OK, SIM], 2, False, "simulated"),
    ([OK, KO, OK], 3, False, "failed"),
    ([SIM, KO], 2, False, "failed"),
    ([KO], 2, True, "failed"),
    ([OK], 2, True, "cancelled"),
    ([OK], 2, False, "failed"),          # une étape n'a pas été exécutée
    ([], 0, False, "failed"),
    ([StepResult("ok?")], 1, False, "failed"),
])
def test_final_status(steps, total, cancelled, expected):
    assert final_status(steps, total, cancelled) == expected


@pytest.mark.parametrize("pipeline, step, expected", [
    ({}, {}, False), ({"on_error": None}, {}, False), ({"on_error": "stop"}, {}, False),
    ({"on_error": "continue"}, {}, True), ({"on_error": "continue"}, {"on_error": "stop"}, False),
    ({}, {"on_error": "continue"}, True), ({}, {"on_timeout": "continue"}, True), ({}, {"on_timeout": "fail"}, False),
])
def test_stop_is_the_default(pipeline, step, expected):
    assert continues_after_error(pipeline, step) is expected


FLASH = {"action": "flash", "tool": "picotool", "firmware": "a.uf2"}
MONITOR = {"action": "monitor_serial", "port": "/dev/ttyUSB0", "expected_output": "READY"}


@pytest.mark.parametrize("step", [
    FLASH, {**FLASH, "action": "flash_and_verify", "tool": "openocd", "target": "rp2040"},
    {"action": "flash", "tool": "esptool", "firmware": "a.bin", "chip": "esp32s3", "flash_address": "0x10000"},
    MONITOR, {"action": "monitor_serial", "expected_output": "READY", "simulate": True},
    {"action": "erase"}, {"action": "reset", "target": "ESP32"}, {"action": "delay", "duration_ms": 0},
    {"action": "gpio_set", "pin": "RAIL_5V", "value": 1}, {"action": "gpio_pulse", "pin": "RP2040_RESET"},
    {"action": "gpio_sequence", "sequence": "power_cycle", "off_duration_ms": 1000},
    {"action": "verify_checksum", "firmware": "a.uf2", "sha256": "A" * 64},
])
def test_valid_steps(step):
    check(step)


@pytest.mark.parametrize("step", [
    None, "flash", {}, {"action": "falsh"}, {"action": ["flash"]},
    {**FLASH, "tool": None}, {**FLASH, "firmware": None}, {**FLASH, "firmware": "../a.uf2"},
    {**FLASH, "target": "ESP32"}, {**FLASH, "tool": "esptool", "target": "RP2040"},
    {**FLASH, "tool": "esptool", "flash_address": "10000"}, {**FLASH, "on_error": "ignore"},
    {k: v for k, v in MONITOR.items() if k != "port"}, {**MONITOR, "port": ""}, {**MONITOR, "expected_output": ""},
    {**MONITOR, "expected_output": " "}, {**MONITOR, "timeout_ms": 0}, {**MONITOR, "on_timeout": "success"},
    {"action": "erase", "tool": "openocd"}, {"action": "reset", "target": "STM32"},
    {"action": "delay"}, {"action": "delay", "duration_ms": -1}, {"action": "delay", "duration_ms": 10**9},
    {"action": "gpio_set", "pin": "GPIO1_B3", "value": 1}, {"action": "gpio_set", "pin": "RAIL_5V"},
    {"action": "gpio_set", "pin": "RAIL_5V", "value": True}, {"action": "gpio_set", "pin": "RAIL_5V", "value": 2},
    {"action": "gpio_sequence", "sequence": "rp2040_bootsell"}, {"action": "gpio_sequence"},
    {"action": "verify_checksum", "firmware": "a.uf2", "sha256": "abc"},
    {"action": "verify_checksum", "firmware": "a.uf2", "md5": None},
    {**FLASH, "simulate": "yes"}, {"action": "gpio_set", "pin": "RAIL_5V", "value": 1, "simulate": True},
])
def test_refused_steps(step):
    with pytest.raises(SecurityError, match="^Step 2: "):
        check({"action": "delay", "duration_ms": 0}, step)


def test_refused_pipelines():
    for steps in ([], None, {}, [{"action": "delay", "duration_ms": 0}] * 101):
        with pytest.raises(SecurityError):
            validate_pipeline({"steps": steps}, sequences=SEQUENCES, pins=PINS, simulated_mode=True)
    with pytest.raises(SecurityError):
        check(FLASH, on_error="ignore")


def test_simulation_is_refused_on_hardware():
    with pytest.raises(SecurityError, match="simulated"):
        check({**FLASH, "simulate": True}, simulated_mode=False)


def test_shipped_pipelines_are_valid():
    for pipeline in json.loads((CONFIG / "pipelines.json").read_text())["pipelines"]:
        assert pipeline["on_error"] == "stop"
        check(*pipeline["steps"])


def test_readme_example_is_valid():
    readme = (BACKEND.parent / "README.md").read_text(encoding="utf-8")
    example = json.loads(readme.split("### Schéma JSON Complet")[1].split("```json")[1].split("```")[0])
    assert example["on_error"] == "stop"
    check(*example["steps"], simulated_mode=False)
