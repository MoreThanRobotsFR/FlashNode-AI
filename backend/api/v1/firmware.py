from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from pydantic import BaseModel
from core.safe_fetch import FetchError, fetch_firmware
from core.vault_manager import vault_manager
from security import validate_firmware_extension, validate_firmware_name, validate_target
from settings import load_settings
from typing import Dict, Any, Optional
from urllib.parse import urlsplit

# Une entrée refusée lève SecurityError : main.py la traduit en 400 (413 si trop gros).
router = APIRouter(prefix="/firmware", tags=["Firmwares"])

@router.post("/upload")
async def upload_firmware(target: str = Form(...), file: UploadFile = File(...)) -> Dict[str, Any]:
    """Uploads a firmware to the vault"""
    target = validate_target(target)
    filename = validate_firmware_extension(validate_firmware_name(file.filename))
    # Un octet de plus que la limite suffit à détecter le dépassement sans tout charger.
    content = await file.read(vault_manager.max_bytes + 1)
    checksums = vault_manager.save_firmware(target, filename, content)
    return {
        "status": "success",
        "filename": filename,
        "target": target,
        "checksums": checksums
    }

@router.get("/list")
async def list_firmwares() -> Dict[str, Any]:
    """Lists all firmwares in the vault by target"""
    return vault_manager.list_firmwares()

@router.get("/{target}/{filename}/checksum")
async def get_checksum(target: str, filename: str) -> Dict[str, Any]:
    """Returns MD5 + SHA256 checksums for a specific firmware"""
    checksums = vault_manager.get_checksums(target, filename)
    if not checksums:
        raise HTTPException(status_code=404, detail="Firmware not found")
    return {
        "filename": filename,
        "target": target.upper(),
        "checksums": checksums
    }

@router.delete("/{target}/{filename}")
async def delete_firmware(target: str, filename: str) -> Dict[str, Any]:
    """Deletes a firmware from the vault"""
    success = vault_manager.delete_firmware(target, filename)
    if not success:
        raise HTTPException(status_code=404, detail="Firmware not found or could not be deleted")
    return {"status": "success"}

class FetchURLRequest(BaseModel):
    url: str
    target: str
    filename: Optional[str] = None

@router.post("/fetch-url")
async def fetch_firmware_from_url(request: FetchURLRequest) -> Dict[str, Any]:
    """Downloads a firmware over HTTPS from an allowed host (disabled by default)"""
    settings = load_settings()
    target = validate_target(request.target)
    
    # Derive filename from URL if not provided
    try:
        filename = request.filename or urlsplit(request.url).path.rsplit("/", 1)[-1]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid URL")
    validate_firmware_extension(validate_firmware_name(filename))
    
    try:
        content = await fetch_firmware(request.url, settings.fetch_allowed_hosts, vault_manager.max_bytes)
    except FetchError as e:
        raise HTTPException(status_code=502, detail=str(e))
    
    checksums = vault_manager.save_firmware(target, filename, content)
    return {
        "status": "success",
        "filename": filename,
        "target": target,
        "size_bytes": len(content),
        "checksums": checksums
    }
