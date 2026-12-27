"""Exécution des pipelines. Les règles (validation, résultat final) sont dans pipeline_rules.py."""

import asyncio
import logging
from typing import Any, Callable, Dict, List, Optional

from security import validate_port
from .gpio.factory import get_gpio_backend
from .gpio.power_rails import power_rails
from .gpio.sequences import sequence_runner
from .history_db import history_db
from .pipeline_rules import (
    CANCELLED,
    COMPLETED,
    FAILED,
    SIMULATED,
    SUCCESS,
    PipelineResult,
    StepResult,
    continues_after_error,
    final_status,
    flash_target,
    validate_pipeline,
)
from .serial_monitor import wait_for_text
from .serial_ports import list_serial_ports
from .vault_manager import vault_manager

logger = logging.getLogger(__name__)

_HISTORY_STATUS = {COMPLETED: "SUCCESS", SIMULATED: "SIMULATED", FAILED: "FAILED", CANCELLED: "CANCELLED"}


def _outcome(success: bool, failure: str) -> StepResult:
    return StepResult(SUCCESS) if success is True else StepResult(FAILED, failure)


class PipelineEngine:
    def __init__(self, on_step_progress: Callable = None):
        self.on_step_progress = on_step_progress

    async def _emit_progress(self, pipeline_id: str, step_idx: int, total: int, status: str,
                             step: Optional[Dict[str, Any]], results: List[StepResult]):
        """`results` : une entrée par étape terminée. `status` vaut "running" jusqu'au résultat final."""
        if self.on_step_progress:
            await self.on_step_progress(pipeline_id, step_idx, total, status, step or {}, [r.as_dict() for r in results])

    @staticmethod
    def check(pipeline_def: Dict[str, Any]) -> None:
        """Lève `SecurityError` si le pipeline ne peut pas être exécuté tel qu'il est écrit."""
        backend = get_gpio_backend()
        validate_pipeline(pipeline_def, sequences=sequence_runner.sequences, pins=backend.pins,
                          simulated_mode=backend.is_mock)

    async def run_pipeline(self, pipeline_def: Dict[str, Any], cancel_check: Callable[[], bool] = None) -> PipelineResult:
        name = pipeline_def.get("name", pipeline_def.get("id", "Unknown"))
        pipeline_id = pipeline_def.get("id", name)

        try:
            self.check(pipeline_def)
        except ValueError as e:
            logger.error(f"Pipeline {name} refused: {e}")
            history_db.log_operation("FAILED", f"Pipeline {name}", details=f"Refused: {e}")
            await self._emit_progress(pipeline_id, 0, 0, FAILED, None, [])
            return PipelineResult(FAILED, [], str(e))

        steps = pipeline_def["steps"]
        total = len(steps)
        results: List[StepResult] = []
        cancelled = False
        logger.info(f"Starting pipeline {name} (ID: {pipeline_id}) with {total} steps.")
        history_db.log_operation("STARTED", f"Pipeline {name}")

        for i, step in enumerate(steps, 1):
            if cancel_check and cancel_check():
                cancelled = True
                break

            await self._emit_progress(pipeline_id, i, total, "running", step, results)
            logger.info(f"Step {i}: {step.get('description', step['action'])}")
            try:
                result = await self._execute_step(step)
            except Exception as e:
                logger.exception(f"Error in step {i}")
                result = StepResult(FAILED, str(e) or type(e).__name__)
            results.append(result)

            if result.status == SIMULATED:
                logger.warning(f"Step {i} SIMULATED: {result.detail}")
            elif result.status != SUCCESS:
                logger.error(f"Step {i} failed: {result.detail}")
                if not continues_after_error(pipeline_def, step):
                    break

        outcome = PipelineResult(final_status(results, total, cancelled), results)
        if outcome.failed_step:
            detail = f"Failed at step {outcome.failed_step}: {results[outcome.failed_step - 1].detail}"
        elif cancelled:
            detail = f"Cancelled before step {len(results) + 1}"
        elif outcome.simulated_steps:
            detail = f"Simulated steps: {', '.join(map(str, outcome.simulated_steps))}. Nothing was proven on hardware."
        else:
            detail = ""
        outcome = PipelineResult(outcome.status, results, detail)

        last = outcome.failed_step or min(len(results) + (1 if cancelled else 0), total)
        history_db.log_operation(_HISTORY_STATUS[outcome.status], f"Pipeline {name}", details=detail or None)
        logger.info(f"Pipeline {name}: {outcome.status}. {detail}")
        await self._emit_progress(pipeline_id, last, total, outcome.status, steps[last - 1], results)
        return outcome

    @staticmethod
    def _gpio_done() -> StepResult:
        if get_gpio_backend().is_mock:
            return StepResult(SIMULATED, "GPIO_BACKEND=mock: no pin was driven")
        return StepResult(SUCCESS)

    async def _run_sequence(self, sequence: str) -> StepResult:
        report = await sequence_runner.run_sequence(sequence)
        return self._gpio_done() if report["success"] is True else StepResult(FAILED, report["error"])

    async def _execute_step(self, step: Dict[str, Any]) -> StepResult:
        """Une étape déjà validée par `check`. Une exception vaut un échec."""
        action = step["action"]

        if step.get("simulate"):
            return StepResult(SIMULATED, f"{action}: simulate is true, nothing was run")

        if action == "gpio_set":
            await asyncio.to_thread(get_gpio_backend().set, step["pin"], step["value"])
            return self._gpio_done()

        if action == "gpio_pulse":
            await asyncio.to_thread(get_gpio_backend().pulse, step["pin"], step.get("duration_ms", 100))
            return self._gpio_done()

        if action == "gpio_sequence":
            if step["sequence"] == "power_cycle":
                await power_rails.power_cycle_async(step.get("off_duration_ms", 500))
                return self._gpio_done()
            return await self._run_sequence(step["sequence"])

        if action == "reset":
            return await self._run_sequence(f"{step.get('target', 'RP2040').lower()}_reset")

        if action == "delay":
            await asyncio.sleep(step["duration_ms"] / 1000.0)
            return StepResult(SUCCESS)

        if action in ("flash", "flash_and_verify"):
            return await self._flash(step)

        if action == "erase":
            from .flasher.esptool_runner import EspToolRunner
            return _outcome(await EspToolRunner().erase(step.get("port", "/dev/ttyUSB0")), "esptool erase_flash failed")

        if action == "monitor_serial":
            port = validate_port(step["port"], list_serial_ports())
            timeout_ms = step.get("timeout_ms", 10000)
            found = await asyncio.to_thread(wait_for_text, port, step["expected_output"], timeout_ms / 1000.0,
                                            step.get("baudrate", 115200))
            return _outcome(found, f"{step['expected_output']!r} not received on {port} within {timeout_ms} ms")

        if action == "verify_checksum":
            target, firmware = step.get("target", "RP2040"), step["firmware"]
            report = vault_manager.verify_firmware(target, firmware, {a: step[a] for a in ("md5", "sha256") if a in step})
            if report is None:
                return StepResult(FAILED, f"Firmware {firmware} not found for {target}")
            return _outcome(report["ok"], f"Checksum of {firmware} does not match its reference, or has none")

        return StepResult(FAILED, f"Unknown action: {action}")

    async def _flash(self, step: Dict[str, Any]) -> StepResult:
        """Les trois outils relisent la mémoire après l'écriture : `flash` vaut `flash_and_verify`."""
        tool, firmware, target = step["tool"], step["firmware"], flash_target(step)
        fw_path = vault_manager.get_firmware_path(target, firmware)
        if not fw_path:
            return StepResult(FAILED, f"Firmware {firmware} not found for {target}")

        if tool == "picotool":
            from .flasher.picotool_runner import PicotoolRunner
            success = await PicotoolRunner().flash(fw_path)
        elif tool == "esptool":
            from .flasher.esptool_runner import EspToolRunner
            success = await EspToolRunner().flash(
                fw_path, step.get("port", "/dev/ttyUSB0"), step.get("baudrate", 921600),
                step.get("chip", "esp32"), step.get("flash_address", "0x1000"))
        else:
            from .flasher.openocd_runner import OpenOCDRunner
            success = await OpenOCDRunner().flash(fw_path)
        return _outcome(success, f"{tool} failed to flash {firmware}")


pipeline_engine = PipelineEngine()
