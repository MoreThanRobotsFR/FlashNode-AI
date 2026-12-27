"""Attente d'un texte sur un port série. Toute erreur du port remonte à l'appelant."""

import time

import serial

MAX_BUFFER = 64 * 1024


def wait_for_text(port: str, expected: str, timeout_s: float, baudrate: int = 115200) -> bool:
    """
    Vrai si `expected` est reçu avant `timeout_s`. Appel bloquant : à lancer dans un thread.

    `serial.Serial(None)` n'ouvre rien et ne signale rien (documentation pySerial, classe
    Serial) : l'absence de port est donc refusée ici.
    """
    if not port or not expected:
        raise ValueError("A port and an expected text are required")
    wanted, received = expected.encode("utf-8"), b""
    deadline = time.monotonic() + timeout_s
    with serial.Serial(port, baudrate=baudrate, timeout=0.2) as link:
        while time.monotonic() < deadline:
            received = (received + link.read(link.in_waiting or 1))[-MAX_BUFFER:]
            if wanted in received:
                return True
    return False
