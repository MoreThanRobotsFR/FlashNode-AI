"""Aucun faux succès : pipeline, GPIO, API et MCP, avec de faux outils et un vrai pseudo-terminal."""

import asyncio
import json
import os
import stat
import threading
import time
import types

import pytest
from fastapi.testclient import TestClient

import api.v1.actions as actions_api
import api.v1.gpio as gpio_api
import api.v1.pipeline as pipeline_api
import core.gpio.sequences as sequences
import core.pipeline_engine as engine_module
import main
import mcp_server
from core.gpio.base import GPIOError
from core.gpio.factory import get_gpio_backend
from core.gpio.libgpiod_backend import LibgpiodBackend
from core.history_db import history_db
from core.pipeline_engine import PipelineEngine
from core.serial_monitor import wait_for_text
from security import SecurityError

DELAY = {"action": "delay", "duration_ms": 0}
MISSING = {"action": "verify_checksum", "firmware": "missing.bin"}
MONITOR = {"action": "monitor_serial", "port": "/dev/ttyUSB0", "expected_output": "READY", "timeout_ms": 300}
FLASH = {"action": "flash", "tool": "picotool", "firmware": "a.uf2"}


def run(*steps, events=None, cancel_check=None, **pipeline):
    async def record(*event):
        events.append(event)
    engine = PipelineEngine(record if events is not None else None)
    return asyncio.run(engine.run_pipeline({"id": "p", "steps": list(steps), **pipeline}, cancel_check))


def statuses(result):
    return [s.status for s in result.steps]


def last_history():
    return history_db.get_history(1)[0]


@pytest.fixture
def client(vault):
    with TestClient(main.app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def real_gpio(monkeypatch):
    """Le mode matériel, avec des broches qui répondent."""
    monkeypatch.setattr(type(get_gpio_backend()), "is_mock", False)


@pytest.fixture
def broken_gpio(monkeypatch, real_gpio):
    def fail(self, *args):
        raise GPIOError("line busy")
    for method in ("set", "get", "pulse"):
        monkeypatch.setattr(type(get_gpio_backend()), method, fail)


@pytest.fixture
def failing_tools(fake_tools):
    """Les mêmes faux outils, mais qui sortent en erreur."""
    for name in ("openocd", "esptool.py", "picotool"):
        path = os.path.join(os.environ["PATH"], name)
        with open(path, "a") as f:
            f.write("sys.exit(1)\n")
    return fake_tools


# ── Arrêt et résultat final ──────────────────────────────────────────────────

def test_success():
    events = []
    result = run(DELAY, DELAY, events=events)
    assert result.status == "completed" and statuses(result) == ["success", "success"]
    assert [e[3] for e in events] == ["running", "running", "completed"]
    assert last_history()["status"] == "SUCCESS"


@pytest.mark.parametrize("on_error", [{}, {"on_error": None}, {"on_error": "stop"}])
def test_the_first_error_stops_the_pipeline(vault, on_error):
    events = []
    result = run(DELAY, MISSING, DELAY, events=events, **on_error)
    assert result.status == "failed" and result.failed_step == 2 and statuses(result) == ["success", "failed"]
    assert events[-1][1:4] == (2, 3, "failed")
    assert last_history()["status"] == "FAILED" and "step 2" in last_history()["details"]


@pytest.mark.parametrize("pipeline, step", [({"on_error": "continue"}, {}), ({}, {"on_error": "continue"})])
def test_continuing_is_explicit_and_still_a_failure(vault, pipeline, step):
    events = []
    result = run({**MISSING, **step}, DELAY, events=events, **pipeline)
    assert result.status == "failed" and result.failed_step == 1 and statuses(result) == ["failed", "success"]
    assert [e[3] for e in events] == ["running", "running", "failed"]
    assert [r["status"] for r in events[-1][5]] == ["failed", "success"]
    assert last_history()["status"] == "FAILED"


def test_continue_also_covers_exceptions(monkeypatch, vault):
    monkeypatch.setattr(engine_module.vault_manager, "verify_firmware", lambda *a: 1 / 0)
    assert statuses(run(MISSING, DELAY, on_error="continue")) == ["failed", "success"]
    assert statuses(run(MISSING, DELAY)) == ["failed"]


def test_a_bad_pipeline_is_refused_before_the_first_step(fake_tools, vault):
    vault.save_firmware("RP2040", "a.uf2", b"x")
    result = run(FLASH, {"action": "falsh"})
    assert result.status == "failed" and "Step 2" in result.detail and fake_tools() == []


def test_cancelled():
    answers = iter([False, True])
    result = run(DELAY, DELAY, cancel_check=lambda: next(answers))
    assert result.status == "cancelled" and len(result.steps) == 1 and last_history()["status"] == "CANCELLED"


# ── Port série ───────────────────────────────────────────────────────────────

@pytest.fixture
def pty_port():
    """Un vrai port, ouvert par pySerial. `write` joue la carte."""
    master, slave = os.openpty()
    yield types.SimpleNamespace(name=os.ttyname(slave), write=lambda data: os.write(master, data))
    os.close(master)
    os.close(slave)


def test_text_received_in_two_parts(pty_port):
    def board():
        time.sleep(0.2)
        pty_port.write("démarrage\xff SYS".encode())
        time.sleep(0.2)
        pty_port.write(b"TEM READY\r\n")
    thread = threading.Thread(target=board)
    thread.start()
    assert wait_for_text(pty_port.name, "SYSTEM READY", 5) is True
    thread.join()


def test_timeout_is_respected(pty_port):
    pty_port.write(b"SYSTEM PANIC\n")
    start = time.monotonic()
    assert wait_for_text(pty_port.name, "SYSTEM READY", 0.5) is False
    assert 0.4 < time.monotonic() - start < 1.5


@pytest.mark.parametrize("port, text", [(None, "READY"), ("", "READY"), ("/dev/ttyUSB0", "")])
def test_monitor_needs_a_port_and_a_text(port, text):
    with pytest.raises(ValueError):
        wait_for_text(port, text, 1)


def test_monitor_without_port_or_unplugged_fails(monkeypatch):
    assert run({"action": "monitor_serial", "expected_output": "READY"}).status == "failed"
    monkeypatch.setattr(engine_module, "list_serial_ports", lambda: [])
    result = run(MONITOR)
    assert result.status == "failed" and "not connected" in result.steps[0].detail


def test_monitor_results(monkeypatch, pty_port):
    monkeypatch.setattr(engine_module, "list_serial_ports", lambda: ["/dev/ttyUSB0"])
    real = wait_for_text
    monkeypatch.setattr(engine_module, "wait_for_text", lambda port, *rest: real(pty_port.name, *rest))
    result = run(MONITOR, DELAY)
    assert statuses(result) == ["failed"] and "not received" in result.steps[0].detail
    assert statuses(run({**MONITOR, "on_timeout": "continue"}, DELAY)) == ["failed", "success"]
    # pySerial vide le tampon à l'ouverture : la carte doit parler après.
    threading.Timer(0.1, pty_port.write, [b"READY\n"]).start()
    assert run(MONITOR).status == "completed"
    monkeypatch.setattr(engine_module, "wait_for_text", lambda *a: (_ for _ in ()).throw(OSError("unplugged")))
    assert run(MONITOR).status == "failed"


# ── Empreintes ───────────────────────────────────────────────────────────────

def test_checksum_is_compared(vault):
    sums = vault.save_firmware("RP2040", "a.uf2", b"FIRMWARE")
    step = {"action": "verify_checksum", "firmware": "a.uf2"}
    assert run(step).status == "completed"
    assert run({**step, "sha256": sums["sha256"].upper(), "md5": sums["md5"]}).status == "completed"
    assert run({**step, "sha256": "0" * 64}).status == "failed"
    assert run({**step, "md5": "0" * 32}).status == "failed"

    path = vault.get_firmware_path("RP2040", "a.uf2")
    with open(path, "wb") as f:
        f.write(b"CORRUPTED")
    assert run(step).status == "failed"
    assert mcp_text("verify_firmware_integrity", firmware="a.uf2", target="RP2040").startswith("Error")


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
def test_checksum_without_reference_fails(vault, algorithm):
    vault.save_firmware("RP2040", "a.uf2", b"FIRMWARE")
    os.remove(vault.get_firmware_path("RP2040", "a.uf2") + "." + algorithm)
    assert run({"action": "verify_checksum", "firmware": "a.uf2"}).status == "failed"


# ── Flashage ─────────────────────────────────────────────────────────────────

def test_flash_results(fake_tools, vault, serial_port):
    vault.save_firmware("RP2040", "a.uf2", b"x")
    vault.save_firmware("ESP32", "b.bin", b"x")
    esp = {"action": "flash", "tool": "esptool", "firmware": "b.bin", "chip": "esp32s3", "flash_address": "0x10000"}
    assert run(FLASH, {**FLASH, "action": "flash_and_verify"}, esp, {"action": "erase"}).status == "completed"
    calls = [c["argv"] for c in fake_tools()]
    assert "-v" in calls[0] and "-v" in calls[1]
    # L'adresse et la puce du pipeline sont bien transmises, pas remplacées par les valeurs par défaut.
    assert calls[2][calls[2].index("--chip") + 1] == "esp32s3" and calls[2][-2] == "0x10000"
    assert calls[3][-1] == "erase_flash"


@pytest.mark.parametrize("step", [
    FLASH, {**FLASH, "tool": "openocd"}, {"action": "flash", "tool": "esptool", "firmware": "b.bin"}, {"action": "erase"},
])
def test_a_failing_tool_fails_the_pipeline(failing_tools, vault, serial_port, step):
    vault.save_firmware("RP2040", "a.uf2", b"x")
    vault.save_firmware("ESP32", "b.bin", b"x")
    assert statuses(run(step, DELAY)) == ["failed"]
    assert len(failing_tools()) == 1


def test_flash_without_tool_or_firmware_fails(vault, monkeypatch, tmp_path):
    assert run(FLASH).status == "failed"
    vault.save_firmware("RP2040", "a.uf2", b"x")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert run(FLASH).status == "failed"


# ── Mode simulé ──────────────────────────────────────────────────────────────

GPIO_STEPS = [
    {"action": "gpio_set", "pin": "RAIL_5V", "value": 1}, {"action": "gpio_pulse", "pin": "RP2040_RESET", "duration_ms": 1},
    {"action": "gpio_sequence", "sequence": "rp2040_reset"}, {"action": "reset", "target": "ESP32"},
    {"action": "gpio_sequence", "sequence": "power_cycle", "off_duration_ms": 1},
]


@pytest.mark.parametrize("step", GPIO_STEPS)
def test_simulated_gpio_is_never_a_success(step):
    result = run(DELAY, step)
    assert result.status == "simulated" and result.simulated_steps == [2]
    assert last_history()["status"] == "SIMULATED"


@pytest.mark.parametrize("step", GPIO_STEPS)
def test_gpio_on_hardware(real_gpio, step):
    assert run(step).status == "completed"


@pytest.mark.parametrize("step", GPIO_STEPS)
def test_a_pin_that_does_not_answer_is_a_failure(broken_gpio, step):
    result = run(step)
    assert result.status == "failed" and "line busy" in result.steps[0].detail


def test_simulated_steps_run_nothing(fake_tools, real_gpio, monkeypatch):
    step = {**FLASH, "simulate": True}
    assert run(step).status == "failed"  # refusé en mode matériel
    monkeypatch.undo()
    assert run(step).status == "simulated" and fake_tools() == []


# ── GPIO ─────────────────────────────────────────────────────────────────────

class FakeGpiod:
    """Le strict nécessaire de l'API libgpiod v2."""
    line = types.SimpleNamespace(Direction=types.SimpleNamespace(OUTPUT="out"),
                                 Value=types.SimpleNamespace(ACTIVE="active", INACTIVE="inactive"))

    def __init__(self, fail_request=False, fail_io=False):
        self.fail_request, self.fail_io, self.values = fail_request, fail_io, {}

    def LineSettings(self, **settings):
        return settings

    def request_lines(self, chip, consumer, config):
        if self.fail_request:
            raise OSError("busy")
        return self

    def set_value(self, offset, value):
        if self.fail_io:
            raise OSError("io")
        self.values[offset] = value

    def get_value(self, offset):
        if self.fail_io:
            raise OSError("io")
        return self.values.get(offset, "inactive")


def test_libgpiod_never_pretends():
    backend = LibgpiodBackend()
    for gpiod in (None, FakeGpiod(fail_request=True), FakeGpiod(fail_io=True)):
        backend.gpiod, backend._lines = gpiod, {}
        for call in (lambda: backend.set("RAIL_5V", 1), lambda: backend.get("RAIL_5V"), lambda: backend.pulse("RAIL_5V", 1)):
            with pytest.raises(GPIOError):
                call()


def test_libgpiod_values():
    backend = LibgpiodBackend()
    backend.gpiod = FakeGpiod()
    for pin, high in (("RAIL_5V", "active"), ("RP2040_RESET", "inactive")):  # actif haut, actif bas
        backend.set(pin, 1)
        assert backend.gpiod.values[int(backend.pins[pin]["offset"])] == high and backend.get(pin) == 1


@pytest.mark.parametrize("backend", [get_gpio_backend(), LibgpiodBackend()])
def test_unknown_pin_or_value(backend):
    for call in (lambda: backend.set("RAIL_12V", 1), lambda: backend.get("RAIL_12V"), lambda: backend.set("RAIL_5V", 2)):
        with pytest.raises(SecurityError):
            call()


def test_unknown_backend_is_refused(monkeypatch):
    import core.gpio.factory as factory
    monkeypatch.setattr(factory, "_backend_instance", None)
    monkeypatch.setenv("GPIO_BACKEND", "libgpoid")
    with pytest.raises(SecurityError):
        factory.get_gpio_backend()


def test_sequence_steps(monkeypatch, real_gpio):
    runner = sequences.SequenceRunner()
    wait = {"action": "wait_usb", "vid": "2e8a", "pid": "0003", "timeout_ms": 250}
    runner.sequences = {"usb": {"steps": [wait]}, "typo": {"steps": [{"pn": "RAIL_5V", "value": 1}]}, "empty": {"steps": []}}
    found = []
    monkeypatch.setattr(sequences.device_scanner, "scan_usb_devices", lambda: found)
    for name in ("usb", "typo", "empty", "unknown"):
        assert asyncio.run(runner.run_sequence(name))["success"] is False, name
    found.append({"vendor_id": "2e8a", "product_id": "0003"})
    assert asyncio.run(runner.run_sequence("usb"))["success"] is True


# ── API ──────────────────────────────────────────────────────────────────────

GPIO_CALLS = ["/api/v1/gpio/rail/5v/on", "/api/v1/gpio/sequence/rp2040_reset", "/api/v1/gpio/sequence/power_cycle"]


@pytest.mark.parametrize("path", GPIO_CALLS)
def test_api_says_simulated(client, path):
    assert client.post(path).json() == {"status": "simulated", "simulated": True}


@pytest.mark.parametrize("path", GPIO_CALLS)
def test_api_on_hardware(client, real_gpio, path):
    assert client.post(path).json() == {"status": "ok", "simulated": False}


@pytest.mark.parametrize("path", GPIO_CALLS)
def test_api_gpio_failure(client, broken_gpio, path):
    answer = client.post(path)
    assert answer.status_code == 503 and "busy" not in answer.text


def test_api_gpio_refusals(client):
    assert client.post("/api/v1/gpio/sequence/unknown").status_code == 404
    assert client.post("/api/v1/gpio/pin/RAIL_12V/set", json={"value": 1}).status_code == 400
    assert client.post("/api/v1/gpio/pin/RAIL_5V/set", json={"value": 3}).status_code == 422


def test_api_reset(client, monkeypatch):
    assert client.post("/api/v1/action/reset", json={"target": "RP2040"}).json()["status"] == "simulated"
    assert last_history()["status"] == "SIMULATED"
    monkeypatch.setitem(sequences.sequence_runner.sequences, "rp2040_reset", {"steps": []})
    assert client.post("/api/v1/action/reset", json={"target": "RP2040"}).json()["status"] == "failed"
    assert last_history()["status"] == "FAILED"


@pytest.fixture
def pipelines(monkeypatch, tmp_path):
    path = tmp_path / "pipelines.json"
    path.write_text(json.dumps({"pipelines": [
        {"id": "ok", "steps": [DELAY]}, {"id": "sim", "steps": [{**FLASH, "simulate": True}]},
        {"id": "ko", "steps": [MISSING, DELAY]}, {"id": "bad", "steps": [{"action": "falsh"}]},
    ]}))
    monkeypatch.setattr(pipeline_api, "PIPELINES_FILE", str(path))
    monkeypatch.setattr(mcp_server, "_pipelines_cache", json.loads(path.read_text())["pipelines"])
    return path


def test_api_pipeline_status(client, pipelines):
    for name, expected in (("ok", "success"), ("sim", "simulated"), ("ko", "failed")):
        with client.websocket_connect("/ws/pipeline/status", headers={"Host": "127.0.0.1:8000"}) as ws:
            assert client.post("/api/v1/pipeline/start", json={"pipeline_name": name}).status_code == 200
            assert ws.receive_json()["status"] == "running"
            final = ws.receive_json()
            assert final["status"] == {"success": "completed"}.get(expected, expected) and len(final["results"]) == 1
        status = client.get(f"/api/v1/pipeline/status/{name}").json()
        assert status["status"] == expected and len(status["results"]) == 1


def test_api_refuses_a_bad_pipeline(client, pipelines):
    before = pipelines.read_text()
    bad = {"id": "new", "name": "new", "steps": [{"action": "gpio_sequence", "sequence": "nope"}]}
    assert client.post("/api/v1/pipeline/create", json=bad).status_code == 400
    assert client.post("/api/v1/pipeline/create", json={**bad, "steps": [DELAY], "on_error": "x"}).status_code == 400
    assert client.post("/api/v1/pipeline/start", json={"pipeline_name": "bad"}).status_code == 400
    assert pipelines.read_text() == before
    assert client.post("/api/v1/pipeline/create", json={**bad, "steps": [DELAY]}).status_code == 200


# ── MCP ──────────────────────────────────────────────────────────────────────

def mcp_result(name, /, **arguments):
    return asyncio.run(mcp_server._on_call_tool(None, types.SimpleNamespace(name=name, arguments=arguments)))


def mcp_text(name, /, **arguments):
    return mcp_result(name, **arguments).content[0].text


def is_error(result):
    return result.model_dump()["is_error"] if "is_error" in result.model_dump() else result.isError


def test_mcp_pipeline(pipelines, vault):
    assert "Completed successfully" in mcp_text("run_pipeline", name="ok")
    simulated = mcp_text("run_pipeline", name="sim")
    assert "SIMULATED" in simulated and "success" not in simulated.replace("not a real success", "")
    assert json.loads(mcp_text("get_pipeline_status"))["status"] == "simulated"
    for name in ("ko", "bad"):
        assert is_error(mcp_result("run_pipeline", name=name))
        assert json.loads(mcp_text("get_pipeline_status"))["status"] == "failed"


MCP_GPIO = [("set_power_rail", {"rail": "5v", "state": "on"}), ("power_cycle", {"off_ms": 1}),
            ("set_bootsel_mode_rp2040", {}), ("set_download_mode_esp32", {})]


@pytest.mark.parametrize("name, arguments", MCP_GPIO)
def test_mcp_gpio(name, arguments, monkeypatch):
    assert "simulated" in mcp_text(name, **arguments).lower()
    monkeypatch.setattr(type(get_gpio_backend()), "is_mock", False)
    assert "simulated" not in mcp_text(name, **arguments).lower()


@pytest.mark.parametrize("name, arguments", MCP_GPIO)
def test_mcp_gpio_failure(name, arguments, broken_gpio):
    assert is_error(mcp_result(name, **arguments))


def test_mcp_hardware_list_survives_a_gpio_failure(broken_gpio):
    assert "error" in json.loads(mcp_text("get_connected_hardware"))["power_rails"]


def test_mcp_failed_flash_is_an_error(failing_tools, vault, serial_port):
    vault.save_firmware("RP2040", "a.uf2", b"x")
    vault.save_firmware("ESP32", "b.bin", b"x")
    assert is_error(mcp_result("flash_rp2040", firmware="a.uf2"))
    assert is_error(mcp_result("flash_esp32", firmware="b.bin", port=serial_port))
    assert is_error(mcp_result("set_power_rail", rail="5v", state="maybe"))
