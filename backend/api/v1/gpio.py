from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Dict, Any

from core.gpio.factory import get_gpio_backend
from core.gpio.power_rails import power_rails
from core.gpio.sequences import sequence_runner

router = APIRouter(prefix="/gpio", tags=["GPIO & Power"])
backend = get_gpio_backend()

def _done() -> Dict[str, Any]:
    """En mode simulé, aucune broche n'a bougé : la réponse le dit."""
    return {"status": "simulated" if backend.is_mock else "ok", "simulated": backend.is_mock}

@router.get("/status")
def get_status() -> Dict[str, Any]:
    return power_rails.get_status()

@router.post("/rail/{rail}/on")
def rail_on(rail: str):
    if rail.lower() == "5v":
        backend.set(power_rails.rail_5v_pin, 1)
    elif rail.lower() == "3v3":
        backend.set(power_rails.rail_3v3_pin, 1)
    else:
        raise HTTPException(status_code=400, detail="Invalid rail")
    return _done()

@router.post("/rail/{rail}/off")
def rail_off(rail: str):
    if rail.lower() == "5v":
        backend.set(power_rails.rail_5v_pin, 0)
    elif rail.lower() == "3v3":
        backend.set(power_rails.rail_3v3_pin, 0)
    else:
        raise HTTPException(status_code=400, detail="Invalid rail")
    return _done()

@router.post("/sequence/{seq_name}")
async def run_sequence(seq_name: str):
    if seq_name == "power_cycle":
        await power_rails.power_cycle_async()
        return _done()
        
    if seq_name not in sequence_runner.sequences:
        raise HTTPException(status_code=404, detail="Sequence not found")
    report = await sequence_runner.run_sequence(seq_name)
    if report["success"] is not True:
        raise HTTPException(status_code=503, detail="Sequence failed. See the server logs.")
    return _done()

class PinActionRequest(BaseModel):
    value: int = Field(1, ge=0, le=1)
    duration_ms: int = Field(100, ge=1, le=60_000)

@router.post("/pin/{pin_id}/set")
def set_pin(pin_id: str, payload: PinActionRequest):
    backend.set(pin_id, payload.value)
    return _done()

@router.post("/pin/{pin_id}/pulse")
def pulse_pin(pin_id: str, payload: PinActionRequest):
    backend.pulse(pin_id, payload.duration_ms)
    return _done()
