import json
import os
from abc import ABC, abstractmethod
from typing import Any, Dict

from security import SecurityError


class GPIOError(RuntimeError):
    """La broche n'a pas pu être pilotée ou lue. Ne jamais la remplacer par une valeur supposée."""


def load_pin_map() -> Dict[str, Dict[str, Any]]:
    """Broches de config/gpio_mapping.json, par identifiant. Un fichier illisible arrête le démarrage."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    with open(os.path.join(root, "config", "gpio_mapping.json"), "r", encoding="utf-8") as f:
        return {pin["id"]: pin for pin in json.load(f)["pins"]}


class GPIOBackend(ABC):
    def __init__(self):
        self.pins = load_pin_map()

    def _check(self, pin_id: str, value: int = 0) -> None:
        """Même refus en mode simulé et sur le matériel : une faute de frappe ne passe nulle part."""
        if pin_id not in self.pins:
            raise SecurityError(f"Unknown GPIO pin. Allowed: {', '.join(self.pins)}")
        if value not in (0, 1):
            raise SecurityError("Invalid GPIO value: 0 or 1 expected")

    @abstractmethod
    def set(self, pin_id: str, value: int):
        """Set a GPIO pin to HIGH (1) or LOW (0)"""
        pass

    @abstractmethod
    def get(self, pin_id: str) -> int:
        """Get the current state of a GPIO pin"""
        pass

    @abstractmethod
    def pulse(self, pin_id: str, duration_ms: int):
        """Pulse a target pin"""
        pass

    @property
    def is_mock(self) -> bool:
        """Returns True if this backend is a mock (no real hardware)."""
        return False

    @property
    def backend_name(self) -> str:
        """Human-readable name of this backend."""
        return "unknown"
