import os
import shutil
import tempfile
from typing import List

from security import (
    validate_adapter_speed,
    validate_firmware_extension,
    validate_firmware_path,
    validate_openocd_argv,
    validate_openocd_interface,
    validate_openocd_target,
)
from .base import BaseFlasher

class OpenOCDRunner(BaseFlasher):
    """
    OpenOCD exécute la valeur de `-c` comme un script TCL. Aucun nom venu de l'utilisateur
    n'y entre : le firmware est copié sous le nom constant `firmware.<ext>` dans un répertoire
    temporaire privé, et OpenOCD est lancé depuis ce répertoire.
    """

    async def flash(self, firmware_path: str, interface_cfg: str = "interface/cmsis-dap.cfg", target_cfg: str = "target/rp2040.cfg", adapter_speed: int = 5000) -> bool:
        return await self._run_staged(firmware_path, interface_cfg, target_cfg, [
            f"adapter speed {validate_adapter_speed(adapter_speed)}",
            "program {staged} verify reset exit",
        ])

    async def verify(self, firmware_path: str, interface_cfg: str = "interface/cmsis-dap.cfg", target_cfg: str = "target/rp2040.cfg") -> bool:
        return await self._run_staged(firmware_path, interface_cfg, target_cfg, [
            "verify_image {staged}",
            "exit",
        ])

    async def _run_staged(self, firmware_path: str, interface_cfg: str, target_cfg: str, commands: List[str]) -> bool:
        source = validate_firmware_extension(validate_firmware_path(firmware_path))
        staged = "firmware" + os.path.splitext(source)[1].lower()
        cmd = [
            "openocd",
            "-f", validate_openocd_interface(interface_cfg),
            "-f", validate_openocd_target(target_cfg),
        ]
        for command in commands:
            cmd.extend(["-c", command.replace("{staged}", staged)])
        validate_openocd_argv(cmd)

        with tempfile.TemporaryDirectory(prefix="flashnode-openocd-") as workdir:
            shutil.copyfile(source, os.path.join(workdir, staged), follow_symlinks=False)
            await self._emit_output(f"Starting OpenOCD ({os.path.basename(source)}): {' '.join(cmd)}")
            return await self._run_command(cmd, cwd=workdir)

    async def _parse_output_for_progress(self, line: str):
        # OpenOCD output is sometimes tricky, typical output:
        # "** Programming Started **"
        # "** Programming Finished **"
        # "** Verify Started **"
        # "** Verified OK **"
        
        if "** Programming Started **" in line:
            await self._emit_progress(10, "Programming")
        elif "** Programming Finished **" in line:
            await self._emit_progress(50, "Programming OK")
        elif "** Verify Started **" in line:
            await self._emit_progress(60, "Verifying")
        elif "** Verified OK **" in line:
            await self._emit_progress(95, "Verify OK")
