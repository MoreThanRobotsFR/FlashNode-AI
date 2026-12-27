"""
FlashNode-AI — configuration réseau et limites, lue dans l'environnement.

Une valeur illisible arrête le démarrage : pas de repli silencieux vers un défaut.
"""

import os
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from security import SecurityError, require_auth_config

# Passe à True le jour où l'API, les WebSockets ET le MCP vérifient FLASHNODE_API_KEY
# (carte t_0eef0a86). D'ici là, aucune écoute réseau n'est possible.
AUTH_ENFORCED = False


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SecurityError(f"{name} must be true or false")


def _integer(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = low - 1
    if not low <= value <= high:
        raise SecurityError(f"{name} must be an integer between {low} and {high}")
    return value


@dataclass(frozen=True)
class Settings:
    bind: str
    port: int
    mcp_enabled: bool
    mcp_host: str
    mcp_port: int
    api_key: Optional[str]
    published_on_loopback: bool
    max_firmware_bytes: int
    fetch_allowed_hosts: Tuple[str, ...]

    def check_exposure(self, host: str) -> None:
        require_auth_config(host, self.api_key, auth_enforced=AUTH_ENFORCED,
                            published_on_loopback=self.published_on_loopback)


def load_settings(env: Optional[Mapping[str, str]] = None) -> Settings:
    env = os.environ if env is None else env
    hosts = tuple(h.strip().lower() for h in env.get("FIRMWARE_FETCH_ALLOWED_HOSTS", "").split(",") if h.strip())
    return Settings(
        bind=env.get("FLASHNODE_BIND", "").strip() or "127.0.0.1",
        port=_integer(env, "FLASHNODE_PORT", 8000, 1, 65535),
        mcp_enabled=_flag(env, "MCP_ENABLED", True),
        mcp_host=env.get("MCP_HOST", "").strip() or "127.0.0.1",
        mcp_port=_integer(env, "MCP_PORT", 8001, 1, 65535),
        api_key=env.get("FLASHNODE_API_KEY", "").strip() or None,
        published_on_loopback=_flag(env, "FLASHNODE_PUBLISHED_ON_LOOPBACK", False),
        max_firmware_bytes=_integer(env, "MAX_FIRMWARE_MB", 64, 1, 1024) * 1024 * 1024,
        fetch_allowed_hosts=hosts,
    )
