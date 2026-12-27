from typing import List, Optional
import re

from core.serial_ports import list_serial_ports
from security import (
    validate_baudrate,
    validate_chip,
    validate_firmware_path,
    validate_flash_address,
    validate_port,
)
from .base import BaseFlasher

class EspToolRunner(BaseFlasher):
    async def flash(self, firmware_path: str, port: str, baudrate: int = 921600, chip: str = "esp32", flash_address: str = "0x1000") -> bool:
        cmd = [
            "esptool.py",
            "--port", validate_port(port, list_serial_ports()),
            "--chip", validate_chip(chip),
            "--baud", str(validate_baudrate(baudrate)),
            "--before", "default_reset",
            "--after", "hard_reset",
            "write_flash",
            "-z",
            "--flash_mode", "dio",
            "--flash_freq", "40m",
            "--flash_size", "detect",
            validate_flash_address(flash_address),
            validate_firmware_path(firmware_path)
        ]
        
        await self._emit_output(f"Starting esptool: {' '.join(cmd)}")
        return await self._run_command(cmd)

    async def erase(self, port: Optional[str] = None) -> bool:
        return await self._run_command([*self._auto_chip(port), "erase_flash"])

    async def verify(self, firmware_path: str, port: Optional[str] = None, flash_address: str = "0x1000") -> bool:
        return await self._run_command([
            *self._auto_chip(port), "verify_flash",
            validate_flash_address(flash_address), validate_firmware_path(firmware_path)
        ])

    @staticmethod
    def _auto_chip(port: Optional[str]) -> List[str]:
        """Sans port, esptool cherche lui-même la carte."""
        selected = ["--port", validate_port(port, list_serial_ports())] if port else []
        return ["esptool.py", *selected, "--chip", "auto"]

    async def _parse_output_for_progress(self, line: str):
        # Example output: "Writing at 0x00010000... (16 %)"
        match = re.search(r"Writing at .* \(([0-9]+) %\)", line)
        if match:
            percentage = int(match.group(1))
            await self._emit_progress(percentage, "Writing Flash")
        elif "Erasing flash..." in line:
            await self._emit_progress(0, "Erasing Flash")
        elif "Verifying just-written flash..." in line:
            await self._emit_progress(95, "Verifying")
