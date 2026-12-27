"""Commandes exactes passées aux outils, et refus avant tout processus."""

import asyncio
import re

import pytest

from core.flasher import EspToolRunner, OpenOCDRunner, PicotoolRunner
from core.pipeline_engine import PipelineEngine
from security import SecurityError


@pytest.fixture
def firmware(vault):
    vault.save_firmware("RP2040", "app_v1.2.elf", b"ELF-CONTENT")
    return vault.get_firmware_path("RP2040", "app_v1.2.elf")


def run(coroutine):
    return asyncio.run(coroutine)


def test_openocd_flash_argv(fake_tools, firmware):
    assert run(OpenOCDRunner().flash(firmware)) is True
    [call] = fake_tools()
    assert call["argv"] == [
        "openocd", "-f", "interface/cmsis-dap.cfg", "-f", "target/rp2040.cfg",
        "-c", "adapter speed 5000", "-c", "program firmware.elf verify reset exit",
    ]
    assert not re.search(r"[;$\[\]{}|`\\\"\n]", " ".join(call["argv"]))
    assert call["cwd_files"] == {"firmware.elf": "ELF-CONTENT"}


def test_openocd_verify_argv(fake_tools, firmware):
    assert run(OpenOCDRunner().verify(firmware)) is True
    assert fake_tools()[0]["argv"][5:] == ["-c", "verify_image firmware.elf", "-c", "exit"]


@pytest.mark.parametrize("options", [
    {"interface_cfg": "/tmp/evil.cfg"}, {"target_cfg": "../evil.cfg"},
    {"adapter_speed": "5000; exec id"}, {"adapter_speed": -1},
])
def test_openocd_refused_before_spawn(fake_tools, firmware, options):
    with pytest.raises(SecurityError):
        run(OpenOCDRunner().flash(firmware, **options))
    assert fake_tools() == []


def test_malicious_file_already_on_disk_is_refused(fake_tools, tmp_path, serial_port):
    planted = tmp_path / "a; b c; .bin"
    planted.write_bytes(b"x")
    for attempt in (OpenOCDRunner().flash(str(planted)), OpenOCDRunner().verify(str(planted)),
                    PicotoolRunner().flash(str(planted)), EspToolRunner().flash(str(planted), serial_port)):
        with pytest.raises(SecurityError):
            run(attempt)
    assert fake_tools() == []


def test_picotool_argv(fake_tools, firmware):
    assert run(PicotoolRunner().flash(firmware)) is True
    assert fake_tools()[0]["argv"] == ["picotool", "load", "-v", "-x", firmware]


def test_esptool_argv(fake_tools, firmware, serial_port):
    runner = EspToolRunner()
    assert run(runner.flash(firmware, serial_port)) is True
    assert run(runner.erase(serial_port)) is True
    assert run(runner.erase()) is True
    assert run(runner.verify(firmware, serial_port, "0x10000")) is True
    assert [c["argv"] for c in fake_tools()] == [
        ["esptool.py", "--port", "/dev/ttyUSB0", "--chip", "esp32", "--baud", "921600",
         "--before", "default_reset", "--after", "hard_reset", "write_flash", "-z",
         "--flash_mode", "dio", "--flash_freq", "40m", "--flash_size", "detect", "0x1000", firmware],
        ["esptool.py", "--port", "/dev/ttyUSB0", "--chip", "auto", "erase_flash"],
        ["esptool.py", "--chip", "auto", "erase_flash"],
        ["esptool.py", "--port", "/dev/ttyUSB0", "--chip", "auto", "verify_flash", "0x10000", firmware],
    ]


@pytest.mark.parametrize("options", [
    {"port": "/etc/passwd"}, {"port": "/dev/ttyUSB1"}, {"port": "--help"}, {"port": None},
    {"baudrate": 1}, {"chip": "evil"}, {"flash_address": "0xffffffff"}, {"flash_address": "--erase-all"},
])
def test_esptool_refused_before_spawn(fake_tools, firmware, serial_port, options):
    with pytest.raises(SecurityError):
        run(EspToolRunner().flash(firmware, **{"port": serial_port, **options}))
    assert fake_tools() == []


@pytest.mark.parametrize("step", [
    {"action": "flash", "tool": "openocd", "firmware": "a; b; .bin"},
    {"action": "flash", "tool": "openocd", "firmware": "../../etc/hostname"},
    {"action": "flash", "tool": "picotool", "target": "../import", "firmware": "a.bin"},
    {"action": "erase", "port": "/etc/passwd"},
    {"action": "monitor_serial", "port": "/etc/passwd"},
    {"action": "verify_checksum", "firmware": "/etc/hostname"},
])
def test_pipeline_step_refused_before_spawn(fake_tools, vault, step):
    assert run(PipelineEngine().run_pipeline({"id": "p", "steps": [step]})).status == "failed"
    assert fake_tools() == []
