"""
FlashNode-AI — ce qu'un pipeline a le droit de faire, et ce qu'on a le droit d'en conclure.

Module pur : aucun accès au matériel, au disque ou au réseau. NON TESTÉ SUR CARTE.

- Un pipeline mal écrit est refusé en entier, avant la première étape.
- Une étape réussit, échoue ou est simulée. Une étape simulée n'est jamais un succès.
- Une seule étape en échec, ou non exécutée, et le pipeline est en échec.
"""

from dataclasses import dataclass, field
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence

from security import (
    SecurityError,
    validate_baudrate,
    validate_chip,
    validate_digest,
    validate_duration_ms,
    validate_firmware_name,
    validate_flash_address,
    validate_port,
    validate_target,
    validate_tool,
)

# Résultat d'une étape.
SUCCESS, SIMULATED, FAILED = "success", "simulated", "failed"
# Résultat d'un pipeline (en plus de SIMULATED et FAILED).
COMPLETED, CANCELLED = "completed", "cancelled"

MAX_STEPS = 100
ON_ERROR = ("stop", "continue")
ON_TIMEOUT = ("fail", "continue")
TOOL_TARGET = {"picotool": "RP2040", "openocd": "RP2040", "esptool": "ESP32"}
# Étapes qui acceptent `"simulate": true`, en mode simulé seulement.
SIMULATABLE = ("flash", "flash_and_verify", "erase", "monitor_serial")


@dataclass(frozen=True)
class StepResult:
    status: str
    detail: str = ""

    def as_dict(self) -> Dict[str, str]:
        return {"status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class PipelineResult:
    status: str
    steps: List[StepResult] = field(default_factory=list)
    detail: str = ""

    @property
    def failed_step(self) -> Optional[int]:
        """Numéro (à partir de 1) de la première étape en échec."""
        return next((i for i, s in enumerate(self.steps, 1) if s.status == FAILED), None)

    @property
    def simulated_steps(self) -> List[int]:
        return [i for i, s in enumerate(self.steps, 1) if s.status == SIMULATED]


def final_status(steps: Sequence[StepResult], total: int, cancelled: bool = False) -> str:
    if any(s.status not in (SUCCESS, SIMULATED) for s in steps):
        return FAILED
    if cancelled:
        return CANCELLED
    if not total or len(steps) != total:
        return FAILED
    return SIMULATED if any(s.status == SIMULATED for s in steps) else COMPLETED


def continues_after_error(pipeline: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    """Arrêt par défaut. Continuer est un choix écrit, et le résultat final reste un échec."""
    if step.get("on_timeout") == "continue":
        return True
    return (step.get("on_error") or pipeline.get("on_error") or "stop") == "continue"


def flash_target(step: Mapping[str, Any]) -> str:
    return validate_target(step.get("target") or TOOL_TARGET[validate_tool(step.get("tool"))])


def _one_of(value: object, allowed: Collection[str], label: str) -> None:
    if not isinstance(value, str) or value not in allowed:
        raise SecurityError(f"unknown {label} {str(value)[:80]!r}. Allowed: {', '.join(sorted(allowed))}")


def _check_flash(step, sequences, pins):
    tool = validate_tool(step.get("tool"))
    if flash_target(step) != TOOL_TARGET[tool]:
        raise SecurityError(f"{tool} only flashes {TOOL_TARGET[tool]}")
    validate_firmware_name(step.get("firmware"))
    if tool == "esptool":
        validate_port(step.get("port", "/dev/ttyUSB0"))
        validate_baudrate(step.get("baudrate", 921600))
        validate_chip(step.get("chip", "esp32"))
        validate_flash_address(step.get("flash_address", "0x1000"))


def _check_erase(step, sequences, pins):
    validate_tool(step.get("tool", "esptool"), ("esptool",))
    validate_port(step.get("port", "/dev/ttyUSB0"))


def _check_monitor(step, sequences, pins):
    # Sans texte attendu, le premier octet reçu suffirait.
    if not isinstance(step.get("expected_output"), str) or not step["expected_output"].strip():
        raise SecurityError("monitor_serial needs a non-empty expected_output")
    if step.get("simulate") is not True or step.get("port") is not None:
        validate_port(step.get("port"))
    validate_duration_ms(step.get("timeout_ms", 10000))
    validate_baudrate(step.get("baudrate", 115200))
    _one_of(step.get("on_timeout", "fail"), ON_TIMEOUT, "on_timeout")


def _check_checksum(step, sequences, pins):
    validate_target(step.get("target", "RP2040"))
    validate_firmware_name(step.get("firmware"))
    for algorithm in ("md5", "sha256"):
        if algorithm in step:
            validate_digest(step[algorithm], algorithm)


def _check_gpio_set(step, sequences, pins):
    _one_of(step.get("pin"), pins, "pin")
    if type(step.get("value")) is not int or step["value"] not in (0, 1):
        raise SecurityError("gpio_set needs a value of 0 or 1")


def _check_gpio_pulse(step, sequences, pins):
    _one_of(step.get("pin"), pins, "pin")
    validate_duration_ms(step.get("duration_ms", 100))


def _check_gpio_sequence(step, sequences, pins):
    _one_of(step.get("sequence"), sequences, "sequence")
    if step["sequence"] == "power_cycle":
        validate_duration_ms(step.get("off_duration_ms", 500))


_CHECKS = {
    "flash": _check_flash,
    "flash_and_verify": _check_flash,
    "erase": _check_erase,
    "reset": lambda step, sequences, pins: validate_target(step.get("target", "RP2040")),
    "gpio_set": _check_gpio_set,
    "gpio_pulse": _check_gpio_pulse,
    "gpio_sequence": _check_gpio_sequence,
    "delay": lambda step, sequences, pins: validate_duration_ms(step.get("duration_ms"), low=0),
    "monitor_serial": _check_monitor,
    "verify_checksum": _check_checksum,
}


def validate_pipeline(pipeline: Mapping[str, Any], *, sequences: Collection[str], pins: Collection[str],
                      simulated_mode: bool) -> None:
    """Lève `SecurityError` avec le numéro de l'étape en cause."""
    if pipeline.get("on_error"):
        _one_of(pipeline["on_error"], ON_ERROR, "on_error")
    steps = pipeline.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise SecurityError(f"A pipeline needs 1 to {MAX_STEPS} steps")

    for number, step in enumerate(steps, 1):
        try:
            if not isinstance(step, dict):
                raise SecurityError("an object is expected")
            _one_of(step.get("action"), _CHECKS, "action")
            if step.get("on_error"):
                _one_of(step["on_error"], ON_ERROR, "on_error")
            if step.get("simulate", False) is not False:
                if step["simulate"] is not True or step["action"] not in SIMULATABLE:
                    raise SecurityError(f"simulate: true is only accepted for {', '.join(SIMULATABLE)}")
                if not simulated_mode:
                    raise SecurityError("a simulated step is refused outside of the simulated mode (GPIO_BACKEND=mock)")
            _CHECKS[step["action"]](step, sequences, pins)
        except SecurityError as e:
            raise SecurityError(f"Step {number}: {e}") from None
