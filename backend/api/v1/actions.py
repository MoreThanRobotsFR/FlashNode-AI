from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Dict, Any, Optional
import logging
import time

from core.vault_manager import vault_manager
from core.history_db import history_db
from ws.connection_manager import manager
from security import SecurityError, validate_target, validate_tool

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/action", tags=["Actions"])

# ---- State ----
_current_action = {
    "status": "idle",
    "tool": None,
    "target": None,
    "firmware": None,
    "started_at": None,
    "progress": 0,
    "step": ""
}

def _set_action_state(status: str, tool: str = None, target: str = None, firmware: str = None):
    _current_action["status"] = status
    _current_action["tool"] = tool
    _current_action["target"] = target
    _current_action["firmware"] = firmware
    _current_action["started_at"] = time.time() if status == "running" else _current_action.get("started_at")
    _current_action["progress"] = 0 if status == "running" else _current_action["progress"]
    _current_action["step"] = ""


# ---- Flasher callbacks for WebSocket integration ----
async def _ws_output_callback(line: str):
    await manager.broadcast({"type": "stdout", "data": line}, channel="flash_output")

async def _ws_progress_callback(percentage: int, step: str):
    _current_action["progress"] = percentage
    _current_action["step"] = step
    await manager.broadcast({"progress": percentage, "step": step}, channel="flash_progress")


def _get_runner(tool: str):
    """Returns the correct flasher runner instance with WS callbacks"""
    if tool == "picotool":
        from core.flasher.picotool_runner import PicotoolRunner
        return PicotoolRunner(on_output=_ws_output_callback, on_progress=_ws_progress_callback)
    elif tool == "esptool":
        from core.flasher.esptool_runner import EspToolRunner
        return EspToolRunner(on_output=_ws_output_callback, on_progress=_ws_progress_callback)
    elif tool == "openocd":
        from core.flasher.openocd_runner import OpenOCDRunner
        return OpenOCDRunner(on_output=_ws_output_callback, on_progress=_ws_progress_callback)
    else:
        return None


# ---- Models ----
class FlashRequest(BaseModel):
    tool: str
    target: str
    firmware: str
    port: Optional[str] = None
    baudrate: int = 921600
    interface_cfg: str = "interface/cmsis-dap.cfg"
    target_cfg: str = "target/rp2040.cfg"
    adapter_speed: int = 5000

class EraseRequest(BaseModel):
    tool: str
    target: str
    port: Optional[str] = None

class VerifyRequest(BaseModel):
    tool: str
    target: str
    firmware: str
    port: Optional[str] = None
    flash_address: str = "0x1000"

class ResetRequest(BaseModel):
    target: str


# ---- Endpoints ----
# Une entrée refusée lève SecurityError avant tout processus : main.py la traduit en 400.
def _find_firmware(target: str, firmware: str) -> str:
    fw_path = vault_manager.get_firmware_path(target, firmware)
    if not fw_path:
        raise HTTPException(status_code=404, detail="Firmware not found")
    return fw_path


async def _run_action(label: str, tool: str, target: str, firmware: Optional[str], operation) -> Dict[str, Any]:
    """Lance l'opération, tient l'état et l'historique à jour."""
    _set_action_state("running", tool, target, firmware)
    start_time = time.time()
    try:
        success = await operation
    except SecurityError as e:
        _set_action_state("error")
        history_db.log_operation("REFUSED", f"{label} {target} ({tool})", details=str(e))
        raise
    except Exception as e:
        logger.exception(f"{label} {target} failed")
        _set_action_state("error")
        history_db.log_operation("ERROR", f"{label} {target}", details=str(e))
        raise HTTPException(status_code=500, detail=f"{label} failed. See the server logs.")
    
    duration = round(time.time() - start_time, 2)
    status = "SUCCESS" if success else "FAILED"
    _set_action_state(status.lower())
    history_db.log_operation(status, f"{label} {target} ({tool})", target=firmware, duration_s=duration)
    return {"status": status.lower(), "duration_s": duration}


@router.post("/flash")
async def flash_single(request: FlashRequest):
    """Flashes a single device"""
    tool = validate_tool(request.tool)
    target = validate_target(request.target)
    fw_path = _find_firmware(target, request.firmware)
    runner = _get_runner(tool)
    
    if tool == "picotool":
        operation = runner.flash(fw_path)
    elif tool == "esptool":
        operation = runner.flash(fw_path, request.port or "/dev/ttyUSB0", request.baudrate)
    else:
        operation = runner.flash(fw_path, request.interface_cfg, request.target_cfg, request.adapter_speed)
    return await _run_action("Flash", tool, target, request.firmware, operation)


@router.post("/erase")
async def erase_flash(request: EraseRequest):
    """Erases the flash memory of a target device"""
    tool = validate_tool(request.tool)
    target = validate_target(request.target)
    if tool == "picotool":
        # picotool doesn't have a dedicated erase, but we can load an empty binary
        raise HTTPException(status_code=501, detail="Erase via picotool not directly supported. Use flash with empty binary.")
    if tool != "esptool":
        raise HTTPException(status_code=400, detail=f"Tool {tool} unsupported for erase.")
    return await _run_action("Erase", tool, target, None, _get_runner(tool).erase(request.port))


@router.post("/verify")
async def verify_flash(request: VerifyRequest):
    """Verifies firmware on device without re-flashing"""
    tool = validate_tool(request.tool)
    target = validate_target(request.target)
    if tool == "picotool":
        raise HTTPException(status_code=400, detail=f"Tool {tool} unsupported for verify.")
    fw_path = _find_firmware(target, request.firmware)
    runner = _get_runner(tool)
    if tool == "esptool":
        operation = runner.verify(fw_path, request.port, request.flash_address)
    else:
        operation = runner.verify(fw_path)
    return await _run_action("Verify", tool, target, request.firmware, operation)


@router.post("/reset")
async def reset_device(request: ResetRequest):
    """Performs a software/GPIO reset on the target device"""
    from core.gpio.sequences import sequence_runner
    
    target = request.target.upper()
    if target == "RP2040":
        success = await sequence_runner.run_sequence("rp2040_reset")
    elif target == "ESP32":
        success = await sequence_runner.run_sequence("esp32_reset")
    else:
        raise HTTPException(status_code=400, detail=f"Unknown target: {request.target}")
    
    history_db.log_operation("SUCCESS" if success else "FAILED", f"Reset {target}")
    return {"status": "success" if success else "failed", "target": target}


@router.get("/status")
async def get_action_status():
    """Returns the status of the current/last action"""
    result = dict(_current_action)
    if result["started_at"]:
        result["elapsed_s"] = round(time.time() - result["started_at"], 2)
    return result
