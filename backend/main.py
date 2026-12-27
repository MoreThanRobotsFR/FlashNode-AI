from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from dotenv import load_dotenv
import logging
import os
import sys
from contextlib import asynccontextmanager

# Load environment variables from .env file FIRST
load_dotenv()

# We can import our modules locally after env load
from core.gpio.base import GPIOError
from core.gpio.factory import get_gpio_backend
from auth_middleware import AuthMiddleware, SecurityHeadersMiddleware
from core.mcp_supervisor import McpSupervisor
from healthcheck import local_url
from security import FirmwareTooLarge, SecurityError, resolve_inside
from settings import load_settings

# Import Routers
from api.v1.firmware import router as firmware_router
from api.v1.devices import router as devices_router
from api.v1.actions import router as actions_router
from api.v1.pipeline import router as pipeline_router
from api.v1.gpio import router as gpio_router
from api.v1.debug import router as debug_router
from api.v1.system import router as system_router

# Import WS
from ws.flash_ws import router as flash_ws_router
from ws.serial_ws import router as serial_ws_router
from ws.devices_ws import router as devices_ws_router
from ws.system_ws import router as system_ws_router
from ws.pipeline_ws import router as pipeline_ws_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

settings = load_settings()
mcp_supervisor = McpSupervisor(
    # Same python executable, so it runs in the same environment (e.g. venv)
    [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_server.py"), "--sse"],
    local_url(settings.mcp_host, settings.mcp_port),
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.mcp_enabled:
        mcp_supervisor.start()
    else:
        logger.info("MCP Server disabled (MCP_ENABLED=false)")
    
    yield  # The main FastAPI backend runs here
    
    await mcp_supervisor.stop()

app = FastAPI(
    title="FlashNode-AI API",
    description="Station de programmation et test matériel",
    version="1.0.0",
    lifespan=lifespan
)

def is_public(method: str, path: str) -> bool:
    """Sans clé : la sonde et les fichiers de l'interface, qui ne contiennent aucune donnée."""
    return method in ("GET", "HEAD") and not path.startswith(("/api", "/ws", "/docs", "/redoc", "/openapi.json"))

# Le dernier ajouté s'exécute en premier : en-têtes, puis CORS, puis authentification.
app.add_middleware(AuthMiddleware, policy=settings.access_policy(), is_public=is_public)
# L'interface est servie par la même origine : aucune autre n'est autorisée par défaut.
# Pas de cookie, donc pas de `allow_credentials`.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.allowed_origins),
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)
app.add_middleware(SecurityHeadersMiddleware)

# Une entrée refusée par security.py n'est jamais une erreur serveur.
@app.exception_handler(SecurityError)
async def refused_input(request: Request, exc: SecurityError):
    return JSONResponse({"detail": str(exc)}, status_code=413 if isinstance(exc, FirmwareTooLarge) else 400)

# Une broche inaccessible n'est jamais annoncée comme pilotée.
@app.exception_handler(GPIOError)
async def gpio_failure(request: Request, exc: GPIOError):
    logger.error(exc)
    return JSONResponse({"detail": "GPIO not available. See the server logs."}, status_code=503)

# Sonde sans effet de bord ni information interne.
@app.get("/healthz", include_in_schema=False)
async def healthz():
    mcp = "disabled" if not settings.mcp_enabled else "ok" if mcp_supervisor.healthy else "down"
    return JSONResponse({"status": "ok", "mcp": mcp}, status_code=503 if mcp == "down" else 200)

# Include Routers
app.include_router(firmware_router, prefix="/api/v1")
app.include_router(devices_router, prefix="/api/v1")
app.include_router(actions_router, prefix="/api/v1")
app.include_router(pipeline_router, prefix="/api/v1")
app.include_router(gpio_router, prefix="/api/v1")
app.include_router(debug_router, prefix="/api/v1")
app.include_router(system_router, prefix="/api/v1")

# Include WS
app.include_router(flash_ws_router, prefix="/ws")
app.include_router(serial_ws_router, prefix="/ws")
app.include_router(devices_ws_router, prefix="/ws")
app.include_router(system_ws_router, prefix="/ws")
app.include_router(pipeline_ws_router, prefix="/ws")

# Initialize GPIO backend immediately to log which one is used
gpio_backend = get_gpio_backend()
logger.info(f"Initialized GPIO backend: {gpio_backend.__class__.__name__}")

# ---- Serve Frontend (Production) ----
# Look for built frontend in multiple possible locations
_frontend_dist = None
for _candidate in [
    os.path.join(os.path.dirname(__file__), '..', 'frontend', 'dist'),       # Dev: ../frontend/dist
    os.path.join(os.path.dirname(__file__), '..', 'frontend_dist'),           # Docker: ../frontend_dist
    '/opt/flashnode/frontend_dist',                                           # Systemd install
]:
    if os.path.isdir(_candidate):
        _frontend_dist = os.path.abspath(_candidate)
        break

if _frontend_dist:
    logger.info(f"Serving frontend from: {_frontend_dist}")
    # Serve static assets (js, css, images)
    app.mount("/assets", StaticFiles(directory=os.path.join(_frontend_dist, "assets")), name="frontend-assets")

    @app.get("/")
    async def serve_index():
        return FileResponse(os.path.join(_frontend_dist, "index.html"))

    # SPA catch-all: any path that doesn't match /api or /ws returns index.html
    @app.get("/{full_path:path}")
    async def serve_spa(request: Request, full_path: str):
        # Don't intercept API or WS routes
        if full_path.startswith(("api/", "ws/", "docs", "openapi.json", "redoc")):
            raise HTTPException(status_code=404, detail="Not found")
        # Try to serve a static file first. Vite ne place que des fichiers à la racine
        # (le reste est sous /assets) : tout chemin composé retombe sur index.html.
        try:
            static_file = resolve_inside(_frontend_dist, full_path)
        except SecurityError:
            static_file = None
        if static_file and os.path.isfile(static_file):
            return FileResponse(static_file)
        # Fallback to index.html for SPA routing
        return FileResponse(os.path.join(_frontend_dist, "index.html"))
else:
    logger.info("No frontend build found. API-only mode.")

    @app.get("/")
    def read_root():
        return {"message": "Welcome to FlashNode-AI API", "docs": "/docs"}

# Seul point d'entrée prévu (Docker, systemd, dev) : l'écoute est contrôlée ici.
if __name__ == "__main__":
    import uvicorn
    try:
        settings.check_exposure(settings.bind)
    except SecurityError as e:
        logger.error(e)
        sys.exit(1)
    if not settings.api_key:
        logger.warning("FLASHNODE_API_KEY is not set: any program on this machine can drive the station")
    # proxy_headers=False : X-Forwarded-For permettrait de contourner la limite d'essais.
    uvicorn.run(app, host=settings.bind, port=settings.port, proxy_headers=False)

