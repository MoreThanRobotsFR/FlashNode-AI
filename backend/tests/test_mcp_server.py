"""Serveur MCP réel, avec le SDK épinglé : transport stdio et SSE."""

import asyncio
import json
import os
import socket
import sys

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client

import mcp_server
from conftest import BACKEND, MALICIOUS_NAMES
from core.mcp_supervisor import McpSupervisor


def tool(name, **arguments):
    return asyncio.run(mcp_server.call_tool(name, arguments))[0].text


@pytest.fixture
def import_dir(root):
    directory = root / "import"
    for entry in directory.iterdir():
        entry.unlink()
    return directory


def test_upload_only_reads_the_import_directory(vault, import_dir, snapshot):
    (import_dir / "ok.bin").write_bytes(b"FW")
    assert tool("upload_firmware", path="ok.bin", target="RP2040").startswith("Uploaded ok.bin")
    (import_dir / "link.bin").symlink_to("/etc/hostname")
    before = snapshot()
    for path in ["/etc/hostname", str(import_dir / "ok.bin"), "../history.db", "link.bin", "missing.bin", "ok.sh"]:
        assert tool("upload_firmware", path=path, target="RP2040").startswith("Error"), path
    assert tool("upload_firmware", path="ok.bin", target="../import").startswith("Error")
    assert snapshot() == before


@pytest.mark.parametrize("name", MALICIOUS_NAMES)
def test_malicious_names(vault, fake_tools, snapshot, name):
    before = snapshot()
    for tool_name, arguments in [
        ("delete_firmware", {"target": "RP2040"}), ("verify_firmware_integrity", {"target": "RP2040"}),
        ("flash_rp2040", {"tool": "openocd"}), ("flash_rp2040", {}), ("flash_esp32", {"port": "/dev/ttyUSB0"}),
    ]:
        assert tool(tool_name, firmware=name, **arguments).startswith("Error")
    assert fake_tools() == []
    assert snapshot() == before


def test_refused_parameters(vault, fake_tools, serial_port):
    vault.save_firmware("ESP32", "a.bin", b"x")
    vault.save_firmware("RP2040", "a.bin", b"x")
    for tool_name, arguments in [
        ("delete_firmware", {"firmware": "a.bin", "target": ".."}),
        ("flash_rp2040", {"firmware": "a.bin", "tool": "esptool"}),
        ("flash_esp32", {"firmware": "a.bin", "port": "/etc/passwd"}),
        ("flash_esp32", {"firmware": "a.bin", "port": serial_port, "chip": "x"}),
        ("flash_esp32", {"firmware": "a.bin", "port": serial_port, "flash_address": "-1"}),
        ("stream_serial_logs", {"port": "/etc/passwd"}),
    ]:
        assert tool(tool_name, **arguments).startswith("Error"), arguments
    assert fake_tools() == []


async def exercise(read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        assert len((await session.list_tools()).tools) == 17
        assert len((await session.list_resources()).resources) == 4
        resource = await session.read_resource("flashnode://vault/firmwares")
        assert set(json.loads(resource.contents[0].text)) == {"RP2040", "ESP32"}
        good = await session.call_tool("list_firmwares", {})
        assert not good.is_error
        bad = await session.call_tool("delete_firmware", {"firmware": "../../x", "target": "RP2040"})
        assert bad.is_error


def test_stdio_transport():
    async def scenario():
        server = StdioServerParameters(command=sys.executable, args=[str(BACKEND / "mcp_server.py")], env=dict(os.environ))
        async with stdio_client(server) as (read, write):
            await exercise(read, write)
    asyncio.run(asyncio.wait_for(scenario(), 60))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def until(condition, timeout=40):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.1)


def test_supervised_sse_server(monkeypatch):
    """Démarrage réel, session MCP, refus d'une origine web, puis relance après un arrêt brutal."""
    port = free_port()
    monkeypatch.setenv("MCP_PORT", str(port))
    base = f"http://127.0.0.1:{port}"

    async def scenario():
        supervisor = McpSupervisor([sys.executable, str(BACKEND / "mcp_server.py"), "--sse"], f"{base}/healthz",
                                   probe_interval_s=0.3, min_backoff_s=0.1)
        supervisor.start()
        try:
            await until(lambda: supervisor.healthy)
            async with sse_client(f"{base}/sse") as (read, write):
                await exercise(read, write)
            async with httpx.AsyncClient(trust_env=False) as client:
                evil = await client.get(f"{base}/sse", headers={"Origin": "https://evil.example"})
                rebound = await client.get(f"{base}/sse", headers={"Host": "evil.example"})
            assert evil.status_code == 403
            assert rebound.status_code == 421

            first = supervisor._process
            first.kill()
            await until(lambda: supervisor.restarts == 1)
            assert not supervisor.healthy
            await until(lambda: supervisor.healthy)
            assert supervisor._process.pid != first.pid
        finally:
            await supervisor.stop()
        assert supervisor._process.returncode is not None
    asyncio.run(scenario())


def test_supervisor_restarts_a_hung_server():
    async def scenario():
        supervisor = McpSupervisor([sys.executable, "-c", "import time; time.sleep(60)"], "http://127.0.0.1:1/healthz",
                                   probe_interval_s=0.01, min_backoff_s=0.01)
        supervisor.start()
        await until(lambda: supervisor.restarts >= 1)
        await supervisor.stop()
        assert not supervisor.healthy
    asyncio.run(scenario())


@pytest.mark.parametrize("key", [None, "m" * 40])
def test_sse_authentication(monkeypatch, key):
    """Même règle que l'API : sans la clé, ni /sse ni /messages/ ne répondent."""
    port = free_port()
    monkeypatch.setenv("MCP_PORT", str(port))
    if key:
        monkeypatch.setenv("MCP_HOST", "0.0.0.0")
        monkeypatch.setenv("FLASHNODE_API_KEY", key)
    base = f"http://127.0.0.1:{port}"
    good = {"Authorization": f"Bearer {key}"} if key else {}

    async def scenario():
        supervisor = McpSupervisor([sys.executable, str(BACKEND / "mcp_server.py"), "--sse"], f"{base}/healthz",
                                   probe_interval_s=0.3)
        supervisor.start()
        try:
            await until(lambda: supervisor.healthy)
            async with httpx.AsyncClient(trust_env=False, base_url=base) as client:
                for headers in ({}, {"Authorization": "Bearer nope"}):
                    if key:
                        assert (await client.get("/sse", headers=headers)).status_code == 401
                        assert (await client.post("/messages/?session_id=0", json={}, headers=headers)).status_code == 401
                evil = {**good, "Origin": "https://evil.example"}
                assert (await client.get("/sse", headers=evil)).status_code == 403
                assert (await client.post("/messages/?session_id=0", json={}, headers=evil)).status_code == 403
            async with sse_client(f"{base}/sse", headers=good) as (read, write):
                await exercise(read, write)
        finally:
            await supervisor.stop()
    asyncio.run(asyncio.wait_for(scenario(), 90))
