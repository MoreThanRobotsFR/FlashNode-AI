"""Authentification sur les vraies applications : toutes les routes, les WebSockets, CORS, puis de vrais serveurs."""

import asyncio
import os
import subprocess
import sys

import httpx
import pytest
import websockets
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

import main
from access_policy import AccessPolicy
from auth_middleware import AuthMiddleware
from conftest import BACKEND
from core.gpio.factory import get_gpio_backend
from test_mcp_server import free_port

KEY = "test-key_" + "k" * 32
AUTH = {"Authorization": f"Bearer {KEY}"}
WS_KEY = ["flashnode", f"flashnode.key.{KEY}"]
BASE = "http://127.0.0.1:8000"

PUBLIC = {"/healthz", "/", "/{full_path}", "/{full_path:path}"}


def leaf_routes():
    """(chemin, route). FastAPI garde les routeurs inclus sous forme d'objets imbriqués."""
    for route in main.app.routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from ((route.include_context.prefix + r.path, r) for r in included.routes)
        elif not isinstance(route, Mount):
            yield route.path, route


def endpoints():
    """Toutes les opérations HTTP et tous les WebSockets de l'application."""
    http, ws = [], []
    schema = main.app.openapi()["paths"]
    for path, operations in schema.items():
        if path not in PUBLIC:
            http += [(method.upper(), path) for method in operations]
    for path, route in leaf_routes():
        if isinstance(route, WebSocketRoute):
            ws.append(path)
        elif isinstance(route, Route) and path not in PUBLIC:
            http += [(method, path) for method in route.methods]
    return sorted(set(http)), sorted(set(ws))


HTTP, WS = endpoints()
WS_PATHS = ["/ws/flash/progress", "/ws/flash/output", "/ws/serial/ttyUSB0", "/ws/devices", "/ws/gpio",
            "/ws/system", "/ws/system/logs", "/ws/pipeline/status"]


def client_for(policy):
    """L'application réelle, avec une autre politique que celle de l'environnement de test."""
    main.app.middleware_stack = None
    for middleware in main.app.user_middleware:
        if middleware.cls is AuthMiddleware:
            middleware.kwargs["policy"] = policy
    return TestClient(main.app, base_url=BASE, raise_server_exceptions=False)


@pytest.fixture
def keyed():
    yield client_for(AccessPolicy(KEY))
    client_for(main.settings.access_policy())


@pytest.fixture
def keyless():
    yield client_for(AccessPolicy(None))
    client_for(main.settings.access_policy())


def concrete(path):
    return path.replace("{", "").replace("}", "").replace(":path", "")


def test_the_route_list_is_complete():
    assert len(HTTP) >= 35 and ("POST", "/api/v1/action/flash") in HTTP and ("GET", "/openapi.json") in HTTP
    assert WS == sorted(p.replace("ttyUSB0", "{port_name}") for p in WS_PATHS)


@pytest.mark.parametrize("method, path", HTTP)
def test_every_route_needs_the_key(keyed, method, path):
    for headers in ({}, {"Authorization": "Bearer " + "x" * 40}, {"Authorization": f"Basic {KEY}"}, {"X-API-Key": KEY}):
        answer = keyed.request(method, concrete(path), headers=headers)
        assert answer.status_code == 401
        if method != "HEAD":
            assert answer.json() == {"detail": "Authentication required"}
        assert answer.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("path", ["/api/v1/system/version", "/api/v1/gpio/status", "/openapi.json"])
def test_the_right_key_opens(keyed, path):
    assert keyed.get(path, headers=AUTH).status_code == 200


def test_the_key_is_refused_in_the_url(keyed):
    assert keyed.get(f"/api/v1/system/version?key={KEY}&api_key={KEY}&token={KEY}").status_code == 401


def test_an_unknown_api_path_is_not_a_success(keyed):
    assert keyed.get("/api/v1/unknown", headers=AUTH).status_code == 404


def test_what_is_public(keyed):
    assert keyed.get("/healthz").status_code == 200
    assert keyed.get("/").status_code == 200
    assert keyed.post("/healthz").status_code == 401


def test_a_refused_request_has_no_effect(keyed):
    gpio = get_gpio_backend()
    gpio.set("RAIL_5V", 1)
    keyed.post("/api/v1/gpio/rail/5v/off")
    assert gpio.get("RAIL_5V") == 1
    keyed.post("/api/v1/gpio/rail/5v/off", headers=AUTH)
    assert gpio.get("RAIL_5V") == 0


@pytest.mark.parametrize("path", WS_PATHS)
def test_websockets(keyed, path):
    for protocols, headers in (([], {}), (["flashnode"], {}), (["flashnode", "flashnode.key." + "x" * 40], {}),
                               ([], {"Authorization": "Bearer nope"})):
        with pytest.raises(WebSocketDisconnect) as refused:
            with keyed.websocket_connect(path, subprotocols=protocols, headers=headers):
                pass
        assert refused.value.code == 4401
    with keyed.websocket_connect(path, subprotocols=WS_KEY) as ws:
        assert ws.accepted_subprotocol == "flashnode"
    with keyed.websocket_connect(path, headers=AUTH) as ws:
        assert ws.accepted_subprotocol is None


def test_too_many_wrong_keys(keyed):
    codes = [keyed.get("/api/v1/system/version", headers={"Authorization": "Bearer bad"}).status_code for _ in range(21)]
    assert codes == [401] * 20 + [429]
    blocked = keyed.get("/api/v1/system/version", headers=AUTH)
    assert blocked.status_code == 429 and 1 <= int(blocked.headers["retry-after"]) <= 60
    with pytest.raises(WebSocketDisconnect) as refused:
        with keyed.websocket_connect("/ws/system", subprotocols=WS_KEY):
            pass
    assert refused.value.code == 4429


def test_another_website_cannot_act(keyless):
    """Sans clé, un site ouvert dans le navigateur de l'opérateur reste bloqué, même sans contrôle préalable."""
    evil = {"Origin": "https://evil.example"}
    gpio = get_gpio_backend()
    gpio.set("RAIL_5V", 1)
    assert keyless.post("/api/v1/gpio/rail/5v/off", headers=evil).status_code == 403
    assert keyless.post("/api/v1/gpio/rail/5v/off", headers={"Host": "evil.example"}).status_code == 421
    assert gpio.get("RAIL_5V") == 1
    for headers in (evil, {"Host": "evil.example"}):
        with pytest.raises(WebSocketDisconnect) as refused:
            with keyless.websocket_connect("/ws/system/logs", headers=headers):
                pass
        assert refused.value.code == 4403
    assert keyless.post("/api/v1/gpio/rail/5v/off", headers={"Origin": BASE}).status_code == 200


def test_cors(keyless):
    preflight = {"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"}
    answer = keyless.options("/api/v1/action/flash", headers=preflight)
    assert answer.status_code == 400
    assert not [h for h in answer.headers if h in ("access-control-allow-origin", "access-control-allow-credentials")]


def test_security_headers(keyless):
    api, page = keyless.get("/api/v1/system/version"), keyless.get("/")
    for answer in (api, page):
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["x-frame-options"] == "DENY"
        assert answer.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in answer.headers["content-security-policy"]


def test_history_is_capped(keyless):
    assert keyless.get("/api/v1/system/history?limit=501").status_code == 422
    assert keyless.get("/api/v1/system/history?limit=-1").status_code == 422


async def wait_for(url):
    async with httpx.AsyncClient(trust_env=False) as client:
        for _ in range(300):
            try:
                return await client.get(url)
            except httpx.HTTPError:
                await asyncio.sleep(0.1)
    raise AssertionError("server did not start")


def test_real_network_server(tmp_path):
    """Vrai processus à l'écoute sur le réseau, vraie poignée de main WebSocket, clé absente des journaux."""
    port, log = free_port(), tmp_path / "log.txt"
    env = dict(os.environ, FLASHNODE_BIND="0.0.0.0", FLASHNODE_PORT=str(port), FLASHNODE_API_KEY=KEY,
               FLASHNODE_ALLOWED_ORIGINS="https://ui.example")

    async def scenario():
        url, ws_url = f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}/ws/system"
        assert (await wait_for(f"{url}/healthz")).status_code == 200
        async with httpx.AsyncClient(trust_env=False, base_url=url) as client:
            assert (await client.get("/api/v1/system/version")).status_code == 401
            assert (await client.get("/api/v1/system/version", headers=AUTH)).status_code == 200
            preflight = {"Origin": "https://ui.example", "Access-Control-Request-Method": "POST",
                         "Access-Control-Request-Headers": "authorization"}
            allowed = await client.options("/api/v1/action/flash", headers=preflight)
            assert allowed.headers["access-control-allow-origin"] == "https://ui.example"
            assert "Origin" in allowed.headers["vary"]
            # Changer d'adresse apparente ne remet pas le compteur à zéro.
            for i in range(20):
                await client.get("/api/v1/system/version", headers={"Authorization": "Bearer bad", "X-Forwarded-For": f"10.0.0.{i}"})
            assert (await client.get("/api/v1/system/version", headers={**AUTH, "X-Forwarded-For": "10.9.9.9"})).status_code == 429
        with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
            await websockets.connect(ws_url, proxy=None)
        assert refused.value.response.status_code == 403

    async def websocket_scenario():
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/system", subprotocols=WS_KEY, proxy=None) as ws:
            assert ws.subprotocol == "flashnode"
            assert "cpu" in await asyncio.wait_for(ws.recv(), 10)

    for check in (websocket_scenario, scenario):
        with open(log, "a") as output:
            process = subprocess.Popen([sys.executable, str(BACKEND / "main.py")], env=env, cwd=tmp_path,
                                       stdout=output, stderr=subprocess.STDOUT)
        try:
            asyncio.run(wait_for(f"http://127.0.0.1:{port}/healthz"))
            asyncio.run(asyncio.wait_for(check(), 60))
        finally:
            process.terminate()
            process.wait(timeout=10)
    assert KEY not in log.read_text()
