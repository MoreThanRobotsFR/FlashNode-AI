"""Chaîne HTTP complète : un refus répond 400, n'écrit rien hors du coffre et ne lance aucun outil."""

import pytest
from fastapi.testclient import TestClient

import main
from conftest import MALICIOUS_NAMES


@pytest.fixture
def client(vault):
    with TestClient(main.app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False) as client:
        yield client


def raw_upload(client, filename, target="RP2040"):
    """Multipart écrit à la main : un client HTTP échapperait lui-même certains noms."""
    escaped = filename.replace('"', "%22").replace("\n", "%0A")
    body = (
        f'--B\r\nContent-Disposition: form-data; name="target"\r\n\r\n{target}\r\n'
        f'--B\r\nContent-Disposition: form-data; name="file"; filename="{escaped}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\nCONTENT\r\n--B--\r\n"
    )
    return client.post("/api/v1/firmware/upload", content=body.encode(),
                       headers={"Content-Type": "multipart/form-data; boundary=B"})


@pytest.mark.parametrize("name", [n for n in MALICIOUS_NAMES if n])
def test_upload_traversal(client, snapshot, name):
    before = snapshot()
    assert raw_upload(client, name).status_code == 400
    assert snapshot() == before


def test_upload_limits(client, vault, monkeypatch, snapshot):
    before = snapshot()
    assert raw_upload(client, "fw.bin", target="../import").status_code == 400
    assert raw_upload(client, "fw.sh").status_code == 400
    monkeypatch.setattr(vault, "max_bytes", 4)
    assert raw_upload(client, "fw.bin").status_code == 413
    assert snapshot() == before


def test_upload_then_flash(client, fake_tools):
    assert raw_upload(client, "app.elf").json()["filename"] == "app.elf"
    assert client.get("/api/v1/firmware/RP2040/app.elf/checksum").status_code == 200
    answer = client.post("/api/v1/action/flash", json={"tool": "openocd", "target": "RP2040", "firmware": "app.elf"})
    assert answer.json()["status"] == "success"
    assert fake_tools()[0]["argv"][-1] == "program firmware.elf verify reset exit"
    assert client.delete("/api/v1/firmware/RP2040/app.elf").status_code == 200


@pytest.mark.parametrize("path", [
    "RP2040/..%2F..%2Fvictim.txt", "RP2040/%2E%2E", "..%2Fimport/victim.txt", "RP2040/..%5Cvictim.txt", "STM32/a.bin",
])
def test_delete_and_checksum_traversal(client, root, path):
    victim = root / "victim.txt"
    victim.write_text("keep")
    assert client.delete(f"/api/v1/firmware/{path}").status_code in (400, 404, 405)
    assert client.get(f"/api/v1/firmware/{path}/checksum").status_code in (400, 404)
    assert victim.read_text() == "keep"
    victim.unlink()


@pytest.mark.parametrize("route", ["flash", "verify"])
@pytest.mark.parametrize("name", MALICIOUS_NAMES)
def test_flash_with_a_malicious_name(client, fake_tools, serial_port, route, name):
    for tool in ("openocd", "esptool"):
        body = {"tool": tool, "target": "RP2040", "firmware": name}
        assert client.post(f"/api/v1/action/{route}", json=body).status_code == 400
    assert fake_tools() == []


@pytest.mark.parametrize("route, change", [
    ("flash", {"tool": "sh"}), ("flash", {"target": "../import"}),
    ("flash", {"interface_cfg": "/tmp/evil.cfg"}), ("flash", {"target_cfg": "/tmp/evil.cfg"}),
    ("flash", {"adapter_speed": 0}), ("flash", {"tool": "esptool", "port": "/etc/passwd"}),
    ("flash", {"tool": "esptool", "port": "/dev/ttyUSB7"}), ("flash", {"tool": "esptool", "baudrate": 0}),
    ("erase", {"tool": "esptool", "port": "/etc/passwd"}), ("erase", {"tool": "sh"}),
    ("verify", {"tool": "esptool", "port": "/etc/passwd"}),
    ("verify", {"tool": "esptool", "flash_address": "0xffffffff"}),
])
def test_refused_parameters_never_spawn(client, vault, fake_tools, serial_port, route, change):
    vault.save_firmware("RP2040", "app.elf", b"x")
    body = {"tool": "openocd", "target": "RP2040", "firmware": "app.elf", **change}
    assert client.post(f"/api/v1/action/{route}", json=body).status_code == 400
    assert fake_tools() == []


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9999/secret.bin", "https://127.0.0.1/secret.bin", "https://169.254.169.254/latest.bin",
    "https://localhost/secret.bin", "file:///etc/hostname", "https://[::1", "",
])
@pytest.mark.parametrize("allowed", ["", "firmware.example"])
def test_fetch_url_ssrf(client, snapshot, monkeypatch, url, allowed):
    monkeypatch.setenv("FIRMWARE_FETCH_ALLOWED_HOSTS", allowed)
    before = snapshot()
    body = {"url": url, "target": "RP2040", "filename": "fw.bin"}
    assert client.post("/api/v1/firmware/fetch-url", json=body).status_code == 400
    assert snapshot() == before


def test_fetch_url_checks_the_name_before_the_network(client, monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("no download expected")
    monkeypatch.setattr("api.v1.firmware.fetch_firmware", unexpected, raising=False)
    for name in ("../../x.bin", "a; b.bin"):
        body = {"url": "https://firmware.example/a.bin", "target": "RP2040", "filename": name}
        assert client.post("/api/v1/firmware/fetch-url", json=body).status_code == 400


def test_healthz(client, monkeypatch):
    assert client.get("/healthz").json() == {"status": "ok", "mcp": "disabled"}
