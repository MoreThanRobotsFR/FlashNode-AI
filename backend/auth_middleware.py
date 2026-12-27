"""
Application de `access_policy.py` aux serveurs ASGI (API + WebSockets, et MCP en SSE).

Middleware ASGI et non dépendance de route : une route ajoutée plus tard est protégée
sans que personne ait à y penser, et un WebSocket est refusé AVANT d'être accepté.
"""

import logging
from typing import Callable, Dict

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from access_policy import WS_PROTOCOL, AccessPolicy, bearer_key, websocket_key

logger = logging.getLogger(__name__)

# 4000-4999 : codes réservés aux applications (RFC 6455, section 7.4.2).
_WS_CODES = {401: 4401, 403: 4403, 421: 4403, 429: 4429}


class AuthMiddleware:
    def __init__(self, app, policy: AccessPolicy, is_public: Callable[[str, str], bool]):
        """`is_public(méthode, chemin)` : ce qui se lit sans clé. Un WebSocket n'est jamais public."""
        self.app, self.policy, self.is_public = app, policy, is_public

    async def __call__(self, scope, receive, send):
        websocket = scope["type"] == "websocket"
        if not websocket and (scope["type"] != "http" or self.is_public(scope["method"], scope["path"])):
            return await self.app(scope, receive, send)

        headers = Headers(scope=scope)
        key = bearer_key(headers.getlist("authorization"))
        if websocket and key is None:
            key = websocket_key(scope.get("subprotocols", []))
        client = scope["client"][0] if scope.get("client") else "unknown"
        refusal = self.policy.check(client=client, hosts=headers.getlist("host"),
                                    origins=headers.getlist("origin"), key=key)

        if refusal is None:
            return await self.app(scope, receive, self._select_protocol(scope, send) if websocket else send)

        logger.warning("Refused %s from %s: %s", repr(scope["path"][:200]), client, refusal.detail)
        if websocket:
            # Avant `accept` : uvicorn répond 403 à la poignée de main, aucune donnée ne part.
            await send({"type": "websocket.close", "code": _WS_CODES[refusal.status], "reason": refusal.detail})
            return
        extra: Dict[str, str] = {}
        if refusal.status == 401:
            extra["WWW-Authenticate"] = "Bearer"
        if refusal.retry_after:
            extra["Retry-After"] = str(refusal.retry_after)
        await JSONResponse({"detail": refusal.detail}, refusal.status, extra)(scope, receive, send)

    @staticmethod
    def _select_protocol(scope, send):
        """Un navigateur coupe la connexion si aucun des sous-protocoles proposés n'est retenu."""
        if WS_PROTOCOL not in scope.get("subprotocols", []):
            return send

        async def wrapped(message):
            if message["type"] == "websocket.accept":
                message = {**message, "subprotocol": WS_PROTOCOL}
            await send(message)
        return wrapped


# 'unsafe-inline' pour les styles seulement : xterm.js en crée à l'exécution.
_PAGE_CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
             "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; object-src 'none'; "
             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]

        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                if not path.startswith("/assets/"):
                    headers["Cache-Control"] = "no-store"
                # Swagger UI charge ses fichiers depuis un CDN : la page /docs garde les autres en-têtes.
                if not path.startswith(("/docs", "/redoc")):
                    headers["Content-Security-Policy"] = _PAGE_CSP
            await send(message)
        await self.app(scope, receive, wrapped)
