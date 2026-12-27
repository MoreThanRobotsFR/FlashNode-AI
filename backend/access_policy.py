"""
FlashNode-AI — qui a le droit de parler à l'API, aux WebSockets et au MCP.

Module pur (bibliothèque standard uniquement), partagé par les deux serveurs et testable
sur ordinateur. L'adaptation à ASGI est dans `auth_middleware.py`. NON TESTÉ SUR CARTE.

- Clé configurée : elle est exigée partout, même sur la boucle locale.
- Pas de clé : le démarrage n'est accepté que sur la boucle locale (`require_auth_config`)
  et le nom demandé (en-tête Host) doit être local, ce qui bloque le DNS rebinding.
- Dans les deux cas, une page web d'une autre origine est refusée. CORS n'y suffit pas : un
  POST sans corps part sans contrôle préalable et couperait déjà un rail.
"""

import ipaddress
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from security import MIN_API_KEY_LENGTH, SecurityError, compare_secret, is_loopback_bind

# Un navigateur ne peut pas ajouter d'en-tête à un WebSocket : la clé y passe par un
# sous-protocole. Le serveur ne répond que WS_PROTOCOL, jamais la clé.
WS_PROTOCOL = "flashnode"
WS_KEY_PREFIX = "flashnode.key."

# Caractères admis à la fois par `Authorization: Bearer` et par un nom de sous-protocole.
_API_KEY = re.compile(r"[A-Za-z0-9._~-]{%d,256}" % MIN_API_KEY_LENGTH)
_ORIGIN = re.compile(r"https?://(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?")


def validate_api_key(key: str) -> str:
    """Le message ne répète jamais la clé."""
    if not _API_KEY.fullmatch(key):
        raise SecurityError(
            f"FLASHNODE_API_KEY must have {MIN_API_KEY_LENGTH} to 256 characters among A-Z a-z 0-9 . _ ~ -"
        )
    return key


def validate_origin(origin: str) -> str:
    """`https://hote[:port]` exact : ni joker, ni chemin."""
    origin = origin.lower()
    if not _ORIGIN.fullmatch(origin):
        raise SecurityError("FLASHNODE_ALLOWED_ORIGINS: exact origins expected, such as http://localhost:5173")
    return origin


def bearer_key(authorization: Sequence[str]) -> Optional[str]:
    """Clé de l'en-tête Authorization. Un en-tête répété est ambigu : ignoré."""
    if len(authorization) != 1:
        return None
    scheme, _, value = authorization[0].partition(" ")
    return value.strip() or None if scheme.lower() == "bearer" else None


def websocket_key(protocols: Sequence[str]) -> Optional[str]:
    keys = [p[len(WS_KEY_PREFIX):] for p in protocols if p.startswith(WS_KEY_PREFIX)]
    return keys[0] or None if len(keys) == 1 else None


def is_local_host_header(host: str) -> bool:
    if "@" in host:
        return False
    try:
        return is_loopback_bind(urlsplit(f"//{host}").hostname)
    except ValueError:
        return False


class FailureLimiter:
    """Compte les mauvaises clés par adresse, sur une fenêtre fixe et en mémoire bornée."""

    def __init__(self, max_failures: int = 20, window_s: float = 60.0, max_clients: int = 1024,
                 clock: Callable[[], float] = time.monotonic):
        self.max_failures, self.window_s, self.max_clients = max_failures, window_s, max_clients
        self._clock = clock
        self._failures: Dict[str, Tuple[int, float]] = {}  # client -> (nombre, début)

    @staticmethod
    def _group(client: str) -> str:
        """Une machine IPv6 dispose d'un /64 entier : il compte pour un seul client."""
        try:
            ip = ipaddress.ip_address(client)
        except ValueError:
            return client
        return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if ip.version == 6 and not ip.ipv4_mapped else client

    def retry_after(self, client: str) -> int:
        """Secondes à attendre, 0 si le client n'est pas bloqué."""
        count, start = self._failures.get(self._group(client), (0, 0.0))
        remaining = start + self.window_s - self._clock()
        return int(remaining) + 1 if count >= self.max_failures and remaining > 0 else 0

    def record(self, client: str) -> None:
        client, now = self._group(client), self._clock()
        count, start = self._failures.pop(client, (0, now))
        if now - start >= self.window_s:
            count, start = 0, now
        while len(self._failures) >= self.max_clients:
            self._failures.pop(next(iter(self._failures)))
        self._failures[client] = (count + 1, start)


@dataclass(frozen=True)
class Refusal:
    status: int
    detail: str
    retry_after: int = 0


@dataclass(frozen=True)
class AccessPolicy:
    api_key: Optional[str] = field(repr=False)
    allowed_origins: Tuple[str, ...] = ()
    limiter: FailureLimiter = field(default_factory=FailureLimiter, repr=False)

    def check(self, *, client: str, hosts: List[str], origins: List[str], key: Optional[str]) -> Optional[Refusal]:
        """None si la requête est acceptée. Les refus ne disent pas ce qui était attendu."""
        if len(hosts) != 1 or (not self.api_key and not is_local_host_header(hosts[0])):
            return Refusal(421, "Invalid Host header")
        if len(origins) > 1 or (origins and not self._origin_allowed(origins[0], hosts[0])):
            return Refusal(403, "Origin not allowed")
        if not self.api_key:
            return None
        # Une clé absente n'est pas une tentative : seules les mauvaises clés sont comptées.
        if key is None:
            return Refusal(401, "Authentication required")
        wait = self.limiter.retry_after(client)
        if wait:
            return Refusal(429, "Too many failed attempts", wait)
        if not compare_secret(key, self.api_key):
            self.limiter.record(client)
            return Refusal(401, "Authentication required")
        return None

    def _origin_allowed(self, origin: str, host: str) -> bool:
        origin = origin.lower()
        if origin in self.allowed_origins:
            return True
        # Même origine : le schéma n'est pas comparé, un proxy TLS peut être devant.
        return bool(_ORIGIN.fullmatch(origin)) and origin.partition("://")[2] == host.lower()
