import hashlib
import os

import pytest

from conftest import MALICIOUS_NAMES
from core.vault_manager import VaultManager
from security import FirmwareTooLarge, SecurityError


@pytest.mark.parametrize("name", MALICIOUS_NAMES)
@pytest.mark.parametrize("operation", ["save", "path", "checksums", "delete"])
def test_malicious_name_never_touches_the_disk(vault, snapshot, name, operation):
    before = snapshot()
    calls = {
        "save": lambda: vault.save_firmware("RP2040", name, b"x"),
        "path": lambda: vault.get_firmware_path("RP2040", name),
        "checksums": lambda: vault.get_checksums("RP2040", name),
        "delete": lambda: vault.delete_firmware("RP2040", name),
    }
    with pytest.raises(SecurityError):
        calls[operation]()
    assert snapshot() == before


@pytest.mark.parametrize("target", ["", ".", "..", "../import", "/etc", "STM32"])
def test_unknown_target_is_refused(vault, target):
    with pytest.raises(SecurityError):
        vault.save_firmware(target, "fw.bin", b"x")


def test_save_read_delete(vault, root):
    sums = vault.save_firmware("rp2040", "fw.bin", b"data")
    assert sums == {"md5": hashlib.md5(b"data").hexdigest(), "sha256": hashlib.sha256(b"data").hexdigest()}
    assert vault.get_checksums("RP2040", "fw.bin") == sums
    assert [f["filename"] for f in vault.list_firmwares()["RP2040"]] == ["fw.bin"]
    vault.save_firmware("RP2040", "fw.bin", b"new")
    assert open(vault.get_firmware_path("RP2040", "fw.bin"), "rb").read() == b"new"
    assert vault.delete_firmware("RP2040", "fw.bin") is True
    assert list((root / "vault" / "RP2040").iterdir()) == []
    assert vault.delete_firmware("RP2040", "fw.bin") is False


def test_symlinks_are_neither_read_nor_followed(vault, root):
    victim = root / "victim.txt"
    victim.write_text("secret")
    (root / "vault" / "ESP32" / "link.bin").symlink_to(victim)
    for call in (vault.get_firmware_path, vault.delete_firmware, vault.get_checksums):
        with pytest.raises(SecurityError):
            call("ESP32", "link.bin")
    with pytest.raises(SecurityError):
        vault.save_firmware("ESP32", "link.bin", b"overwrite")
    assert vault.list_firmwares()["ESP32"] == []
    assert victim.read_text() == "secret"
    victim.unlink()


def test_link_planted_after_the_check_is_replaced_not_followed(vault, root):
    victim = root / "victim.txt"
    victim.write_text("secret")
    directory = root / "vault" / "ESP32"
    (directory / "race.bin").symlink_to(victim)
    vault._write_atomic(str(directory), "race.bin", b"firmware")
    assert victim.read_text() == "secret"
    assert not (directory / "race.bin").is_symlink()
    victim.unlink()


def test_failed_write_leaves_the_previous_firmware(vault, root, monkeypatch):
    vault.save_firmware("RP2040", "fw.bin", b"old")

    def broken(src, dst):
        raise OSError("disk")
    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError):
        vault.save_firmware("RP2040", "fw.bin", b"new")
    assert (root / "vault" / "RP2040" / "fw.bin").read_bytes() == b"old"
    assert not [p for p in (root / "vault" / "RP2040").iterdir() if p.name.startswith(".")]


def test_target_directory_replaced_by_a_link_is_refused(tmp_path):
    vault = VaultManager(str(tmp_path / "v"))
    (tmp_path / "v" / "ESP32").rmdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "v" / "ESP32").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(SecurityError):
        vault.save_firmware("ESP32", "fw.bin", b"x")
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_size_limit_and_extension(tmp_path):
    vault = VaultManager(str(tmp_path / "v"), max_bytes=4)
    vault.save_firmware("ESP32", "fw.bin", b"1234")
    with pytest.raises(FirmwareTooLarge):
        vault.save_firmware("ESP32", "big.bin", b"12345")
    with pytest.raises(SecurityError):
        vault.save_firmware("ESP32", "script.sh", b"1")
