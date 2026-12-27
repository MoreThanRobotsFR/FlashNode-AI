"""
Supervision du serveur MCP : relance s'il s'arrête, le tue s'il ne répond plus.
"""

import asyncio
import logging
from typing import Optional, Sequence

import httpx

logger = logging.getLogger(__name__)


class McpSupervisor:
    def __init__(self, command: Sequence[str], health_url: str, *,
                 probe_interval_s: float = 15.0, max_failures: int = 3,
                 min_backoff_s: float = 1.0, max_backoff_s: float = 60.0):
        self.command = list(command)
        self.health_url = health_url
        self.probe_interval_s = probe_interval_s
        self.max_failures = max_failures
        self.min_backoff_s = min_backoff_s
        self.max_backoff_s = max_backoff_s
        self.healthy = False
        self.restarts = 0
        self._process: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._supervise())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._terminate()

    async def _supervise(self) -> None:
        backoff = self.min_backoff_s
        while True:
            try:
                self._process = await asyncio.create_subprocess_exec(*self.command)
                logger.info(f"MCP server started (PID {self._process.pid})")
                if await self._watch(self._process):
                    backoff = self.min_backoff_s  # il a fonctionné : on repart du délai court
            except OSError as exc:
                logger.error(f"MCP server could not start: {exc}")
            self.healthy = False
            self.restarts += 1
            logger.error(f"MCP server is down, restarting in {backoff:g}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.max_backoff_s)

    async def _watch(self, process: asyncio.subprocess.Process) -> bool:
        """Rend la main quand le processus est arrêté. Vrai s'il a répondu au moins une fois."""
        was_healthy = False
        failures = 0
        while True:
            # Sonde rapprochée jusqu'à la première réponse, pour un état juste au démarrage.
            delay = self.probe_interval_s if was_healthy else min(1.0, self.probe_interval_s)
            try:
                await asyncio.wait_for(process.wait(), timeout=delay)
                logger.error(f"MCP server exited with code {process.returncode}")
                return was_healthy
            except asyncio.TimeoutError:
                pass

            self.healthy = await self._probe()
            if self.healthy:
                was_healthy, failures = True, 0
                continue
            failures += 1
            # Au démarrage, laisser 60 sondes d'une seconde (import lent sur ARM).
            if failures >= (self.max_failures if was_healthy else 60):
                logger.error("MCP server does not answer, stopping it")
                await self._terminate()
                return was_healthy

    async def _probe(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                return (await client.get(self.health_url)).status_code == 200
        except httpx.HTTPError:
            return False

    async def _terminate(self) -> None:
        self.healthy = False
        process = self._process
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except asyncio.TimeoutError:
            logger.warning("MCP server did not terminate gracefully, killing it")
            process.kill()
            await process.wait()
