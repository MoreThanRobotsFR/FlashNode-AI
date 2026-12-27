"""
Sonde de santé locale (Docker HEALTHCHECK) : lit /healthz, ne touche ni GPIO, ni USB, ni historique.

Code de sortie 0 si l'API répond et si le MCP, quand il est activé, répond aussi.
"""

import sys
import urllib.request

from settings import load_settings


def local_url(host: str, port: int) -> str:
    """Une écoute sur toutes les interfaces se sonde par la boucle locale."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}/healthz"


def main() -> int:
    settings = load_settings()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(local_url(settings.bind, settings.port), timeout=4) as response:
            return 0 if response.status == 200 else 1
    except OSError as exc:
        print(f"unhealthy: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
