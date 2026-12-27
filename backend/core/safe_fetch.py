"""
Téléchargement HTTPS d'un firmware sans SSRF. Désactivé tant que
FIRMWARE_FETCH_ALLOWED_HOSTS est vide.

- HTTPS sur le port 443, domaines autorisés un par un ;
- toutes les adresses résolues doivent être publiques ;
- connexion à l'adresse vérifiée (pas de seconde résolution, donc pas de DNS rebinding),
  avec le certificat contrôlé sur le nom de domaine ;
- chaque redirection repasse par les mêmes contrôles ;
- taille, durée et type de contenu limités.
"""

import asyncio
import ssl
from typing import Callable, List, Optional, Sequence
from urllib.parse import urljoin, urlsplit

import httpx

from security import FirmwareTooLarge, SecurityError, is_blocked_ip, resolve_host

MAX_REDIRECTS = 3
TIMEOUT_S = 60.0
CONTENT_TYPES = (
    "application/octet-stream", "binary/octet-stream", "application/x-binary",
    "application/x-elf", "application/x-executable",
)


class FetchError(Exception):
    """Le serveur distant a échoué (à distinguer d'une demande refusée)."""


def _checked_host(url: str, allowed_hosts: Sequence[str]) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SecurityError("Invalid URL") from exc
    if parts.scheme != "https":
        raise SecurityError("Only https:// URLs are allowed")
    if parts.username is not None or parts.password is not None or port not in (None, 443):
        raise SecurityError("Credentials and custom ports are not allowed in the URL")
    host = (parts.hostname or "").lower()
    if host not in allowed_hosts:
        raise SecurityError("This host is not in FIRMWARE_FETCH_ALLOWED_HOSTS")
    return host


async def _checked_address(host: str, resolver: Callable[[str], List[str]],
                           blocked: Callable[[str], bool]) -> str:
    try:
        addresses = await asyncio.to_thread(resolver, host)
    except (OSError, UnicodeError) as exc:
        raise FetchError("Host name could not be resolved") from exc
    if not addresses or any(blocked(a) for a in addresses):
        raise SecurityError("This host resolves to a non-public address")
    return addresses[0]


async def fetch_firmware(url: str, allowed_hosts: Sequence[str], max_bytes: int, *,
                         resolver: Callable[[str], List[str]] = resolve_host,
                         blocked: Callable[[str], bool] = is_blocked_ip,
                         ssl_context: Optional[ssl.SSLContext] = None,
                         connect_port: int = 443) -> bytes:
    """`resolver`, `blocked`, `ssl_context` et `connect_port` ne servent qu'aux tests."""
    if not allowed_hosts:
        raise SecurityError("Download by URL is disabled. Upload the file, or set FIRMWARE_FETCH_ALLOWED_HOSTS")
    try:
        async with asyncio.timeout(TIMEOUT_S):
            # trust_env=False : un proxy de l'environnement referait la résolution à notre place.
            async with httpx.AsyncClient(timeout=15.0, trust_env=False, follow_redirects=False,
                                         verify=ssl_context or ssl.create_default_context()) as client:
                for _ in range(MAX_REDIRECTS + 1):
                    host = _checked_host(url, allowed_hosts)
                    address = await _checked_address(host, resolver, blocked)
                    pinned = httpx.URL(url).copy_with(host=address, port=connect_port, fragment=None)
                    request = client.build_request(
                        "GET", pinned,
                        headers={"Host": host, "Accept-Encoding": "identity"},
                        extensions={"sni_hostname": host},
                    )
                    response = await client.send(request, stream=True)
                    try:
                        if response.is_redirect:
                            url = urljoin(url, response.headers["location"])
                            continue
                        return await _read_body(response, max_bytes)
                    finally:
                        await response.aclose()
                raise SecurityError("Too many redirects")
    except (httpx.HTTPError, TimeoutError) as exc:
        raise FetchError("Download failed") from exc


async def _read_body(response: httpx.Response, max_bytes: int) -> bytes:
    if response.status_code != 200:
        raise FetchError(f"Remote server error: {response.status_code}")
    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in CONTENT_TYPES:
        raise SecurityError("The remote file is not served as a binary")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise SecurityError("Compressed responses are not allowed")
    body = bytearray()
    async for chunk in response.aiter_raw():
        body += chunk
        if len(body) > max_bytes:
            raise FirmwareTooLarge(f"Firmware larger than {max_bytes} bytes")
    return bytes(body)
