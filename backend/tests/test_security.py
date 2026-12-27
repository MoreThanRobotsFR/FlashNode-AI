import ast
import os
import sys
from pathlib import Path

import pytest

import security as s
from conftest import MALICIOUS_NAMES


def test_module_only_uses_the_standard_library():
    tree = ast.parse(Path(s.__file__).read_text())
    modules = {n.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for n in node.names}
    modules |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert modules <= sys.stdlib_module_names


# ── Noms et chemins ──

@pytest.mark.parametrize("name", MALICIOUS_NAMES + [None, 3, b"fw.bin"])
def test_firmware_name_refused(name):
    with pytest.raises(s.SecurityError):
        s.validate_firmware_name(name)


@pytest.mark.parametrize("name", ["main.uf2", "main_logic_v1.2.elf", "A", "a" * 128, "a..b.bin"])
def test_firmware_name_accepted(name):
    assert s.validate_firmware_name(name) == name


@pytest.mark.parametrize("path", ["../x", "..", ".", "", "/etc/hostname", "a/b", "a\\b", "a\0b", None, 1])
def test_resolve_inside_refuses_anything_but_a_name(tmp_path, path):
    with pytest.raises(s.SecurityError):
        s.resolve_inside(str(tmp_path), path)


def test_resolve_inside_accepts_missing_entry(tmp_path):
    assert s.resolve_inside(str(tmp_path), "new.bin") == str(tmp_path.resolve() / "new.bin")


@pytest.mark.parametrize("destination", ["/etc/hostname", "inside.bin", "missing"])
def test_resolve_inside_refuses_symlinks(tmp_path, destination):
    (tmp_path / "inside.bin").write_bytes(b"x")
    (tmp_path / "link.bin").symlink_to(destination)
    with pytest.raises(s.SecurityError):
        s.resolve_inside(str(tmp_path), "link.bin")


def test_resolve_inside_follows_a_symlinked_base(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "base").symlink_to("real")
    assert s.resolve_inside(str(tmp_path / "base"), "a.bin") == str(tmp_path.resolve() / "real" / "a.bin")


def test_read_regular_file(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"12345")
    (tmp_path / "link.bin").symlink_to("a.bin")
    os.mkfifo(tmp_path / "fifo.bin")
    assert s.read_regular_file(str(tmp_path / "a.bin"), 5) == b"12345"
    with pytest.raises(s.FirmwareTooLarge):
        s.read_regular_file(str(tmp_path / "a.bin"), 4)
    for refused in ("link.bin", "fifo.bin", "missing.bin", "."):
        with pytest.raises(s.SecurityError):
            s.read_regular_file(str(tmp_path / refused), 5)


def test_firmware_path(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"x")
    (tmp_path / "link.bin").symlink_to("a.bin")
    assert s.validate_firmware_path(str(tmp_path / "a.bin")) == str(tmp_path / "a.bin")
    for refused in ("a.bin", str(tmp_path / "link.bin"), str(tmp_path / "missing.bin"), str(tmp_path), None):
        with pytest.raises(s.SecurityError):
            s.validate_firmware_path(refused)


# ── Énumérations et bornes ──

@pytest.mark.parametrize("check, good, bad", [
    (s.validate_target, ["RP2040", "esp32"], ["", "../RP2040", "STM32", None, 1]),
    (s.validate_tool, ["picotool", "esptool", "openocd"], ["sh", "/bin/sh", "Picotool", "", None]),
    (s.validate_chip, ["esp32", "esp32s3", "auto"], ["esp32;id", "--help", "", None]),
    (s.validate_flash_address, ["0x0", "0x1000", "0x1FFFFFF"], ["0x2000000", "4096", "-1", "0x", "0x1000 ", "0x10\n", "", None, 4096]),
    (s.validate_baudrate, [300, 921600, 4_000_000], [0, -1, 299, 4_000_001, "921600", 9600.0, True, None]),
    (s.validate_adapter_speed, [1, 5000, 50_000], [0, -5, 50_001, "5000; exec id", True, None]),
    (s.validate_openocd_interface, ["interface/cmsis-dap.cfg"], ["/tmp/evil.cfg", "../evil.cfg", "interface/../x.cfg", "", None]),
    (s.validate_openocd_target, ["target/rp2040.cfg"], ["/tmp/evil.cfg", "target/evil.cfg", None]),
    (s.validate_port, ["/dev/ttyUSB0", "/dev/ttyACM12", "/dev/serial/by-id/usb-Silicon_Labs_CP2102-if00-port0"],
     ["/dev/sda", "/etc/passwd", "/dev/ttyS0", "/dev/ttyUSB0\n", "/dev/ttyUSB0 --help", "/dev/serial/by-id/../../sda",
      "/dev/serial/by-id/..", "/dev/ttyUSB", "socket://10.0.0.1:1", "COM5", "", None]),
])
def test_allowlists(check, good, bad):
    for value in good:
        check(value)
    for value in bad:
        with pytest.raises(s.SecurityError):
            check(value)


def test_port_must_be_connected():
    assert s.validate_port("/dev/ttyUSB0", ["/dev/ttyUSB0"]) == "/dev/ttyUSB0"
    with pytest.raises(s.SecurityError):
        s.validate_port("/dev/ttyUSB1", ["/dev/ttyUSB0"])


# ── OpenOCD ──

OPENOCD = ["openocd", "-f", "interface/cmsis-dap.cfg", "-f", "target/rp2040.cfg"]


def test_openocd_argv_accepted():
    argv = OPENOCD + ["-c", "adapter speed 5000", "-c", "program firmware.elf verify reset exit"]
    assert s.validate_openocd_argv(argv) == argv


@pytest.mark.parametrize("extra", [
    ["-c", "program firmware.elf verify reset exit; exec id"],
    ["-c", "program /vault/RP2040/a.elf verify reset exit"],
    ["-c", "program [exec id].elf verify reset exit"],
    ["-c", "adapter speed 5000\nexec id"], ["-c", "exec id"], ["-c", "exit\n"], ["-c", 3], ["-c"],
    ["-f", "/tmp/evil.cfg"], ["-s", "/tmp"], ["-l", "/tmp/log"],
])
def test_openocd_argv_refused(extra):
    with pytest.raises(s.SecurityError):
        s.validate_openocd_argv(OPENOCD + extra)


def test_openocd_argv_refuses_another_binary():
    for argv in ([], ["openocd"], ["sh", "-c", "exit"]):
        with pytest.raises(s.SecurityError):
            s.validate_openocd_argv(argv)


# ── SSRF ──

BLOCKED = [
    "127.0.0.1", "127.8.8.8", "0.0.0.0", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
    "100.64.0.1", "192.0.2.1", "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
    "::", "::1", "fe80::1", "fc00::1", "fd00:ec2::254", "fec0::1", "ff02::1", "2001:db8::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::", "2001:0:1::1",
    "not-an-ip", "", "fe80::1%eth0",
]


@pytest.mark.parametrize("ip", BLOCKED)
def test_blocked_addresses(ip):
    assert s.is_blocked_ip(ip)


@pytest.mark.parametrize("ip", ["140.82.121.4", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses(ip):
    assert not s.is_blocked_ip(ip)


def test_host_is_blocked_if_a_single_address_is():
    assert not s.is_blocked_host("ok.test", lambda h: ["1.1.1.1"])
    assert s.is_blocked_host("mixed.test", lambda h: ["1.1.1.1", "10.0.0.1"])
    assert s.is_blocked_host("empty.test", lambda h: [])
    assert s.is_blocked_host("", lambda h: ["1.1.1.1"])

    def failing(host):
        raise OSError("no such host")
    assert s.is_blocked_host("missing.test", failing)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "0x7f000001", "2130706433", "127.1"])
def test_local_names_are_blocked_with_the_real_resolver(host):
    assert s.is_blocked_host(host)


# ── Secret et exposition ──

def test_compare_secret():
    assert s.compare_secret("clé-é", "clé-é")
    for provided, expected in (("a", "b"), ("", ""), ("a", ""), (None, None), (None, "a"), ("a", None), (b"a", "a")):
        assert not s.compare_secret(provided, expected)


KEY = "k" * 32


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "[::1]", "localhost"])
def test_loopback_starts_without_key(host):
    s.require_auth_config(host, None, auth_enforced=False)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.42", "flashnode.local", "", None])
@pytest.mark.parametrize("key, enforced", [(None, True), ("", True), ("short", True), (None, False), (KEY, False)])
def test_network_bind_refused(host, key, enforced):
    with pytest.raises(s.SecurityError):
        s.require_auth_config(host, key, auth_enforced=enforced)


def test_network_bind_accepted_only_with_an_enforced_key():
    s.require_auth_config("0.0.0.0", KEY, auth_enforced=True)
    s.require_auth_config("0.0.0.0", None, auth_enforced=False, published_on_loopback=True)
