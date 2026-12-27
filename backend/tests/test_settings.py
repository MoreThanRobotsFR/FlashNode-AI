import os
import subprocess
import sys

import pytest

from conftest import BACKEND
from healthcheck import local_url
from security import SecurityError
from settings import load_settings


def test_defaults_are_loopback_and_no_download():
    settings = load_settings({})
    assert (settings.bind, settings.port) == ("127.0.0.1", 8000)
    assert (settings.mcp_host, settings.mcp_port) == ("127.0.0.1", 8001)
    assert settings.fetch_allowed_hosts == ()
    assert settings.api_key is None


@pytest.mark.parametrize("env", [
    {"MCP_ENABLED": "maybe"}, {"FLASHNODE_PORT": "abc"}, {"MCP_PORT": "70000"}, {"MAX_FIRMWARE_MB": "0"},
    {"FLASHNODE_API_KEY": "short"}, {"FLASHNODE_API_KEY": "k" * 31}, {"FLASHNODE_API_KEY": "clé " * 10},
    {"FLASHNODE_API_KEY": "k" * 257},
    {"FLASHNODE_ALLOWED_ORIGINS": "*"}, {"FLASHNODE_ALLOWED_ORIGINS": "null"},
    {"FLASHNODE_ALLOWED_ORIGINS": "https://a.example/path"}, {"FLASHNODE_ALLOWED_ORIGINS": "https://*.example"},
])
def test_unreadable_value_stops_startup(env):
    with pytest.raises(SecurityError):
        load_settings(env)


def test_the_key_is_never_printed():
    settings = load_settings({"FLASHNODE_API_KEY": "k" * 40})
    assert "kkkk" not in repr(settings) + repr(settings.access_policy())
    with pytest.raises(SecurityError) as error:
        load_settings({"FLASHNODE_API_KEY": "secret"})
    assert "secret" not in str(error.value)


def test_health_url():
    assert local_url("0.0.0.0", 8000) == "http://127.0.0.1:8000/healthz"
    assert local_url("::", 8000) == "http://[::1]:8000/healthz"


@pytest.mark.parametrize("command, variable", [
    (["main.py"], "FLASHNODE_BIND"), (["mcp_server.py", "--sse"], "MCP_HOST"),
])
@pytest.mark.parametrize("key", ["", "k" * 31])
def test_process_refuses_a_network_bind(tmp_path, command, variable, key):
    """Sans clé, ou avec une clé trop courte, aucune écoute réseau."""
    env = dict(os.environ, **{variable: "0.0.0.0", "FLASHNODE_API_KEY": key})
    result = subprocess.run([sys.executable, str(BACKEND / command[0]), *command[1:]],
                            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert ("FLASHNODE_API_KEY must have" if key else "Refusing to listen on 0.0.0.0") in result.stderr
