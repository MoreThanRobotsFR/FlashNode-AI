import os
import hashlib
import logging
import stat
import tempfile
from typing import List, Dict, Optional

from security import (
    TARGETS,
    FirmwareTooLarge,
    SecurityError,
    resolve_inside,
    validate_firmware_extension,
    validate_firmware_name,
    validate_target,
)
from settings import load_settings

logger = logging.getLogger(__name__)

class VaultManager:
    """
    Coffre de firmwares. Toutes les méthodes publiques lèvent `SecurityError` si la cible
    ou le nom est refusé : aucun appelant (API, MCP, pipeline) ne peut sortir du coffre.
    """

    def __init__(self, vault_path: str = None, max_bytes: int = None):
        if vault_path is None:
            # Default to project_root/vault
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            vault_path = os.environ.get("VAULT_PATH", os.path.join(base_dir, "vault"))
        
        self.vault_path = os.path.realpath(vault_path)
        self.max_bytes = max_bytes or load_settings().max_firmware_bytes
        self._init_vault()

    def _init_vault(self):
        for target in TARGETS:
            os.makedirs(os.path.join(self.vault_path, target), exist_ok=True)
        logger.info(f"VaultManager initialized at {self.vault_path}")

    def _target_dir(self, target: str) -> str:
        """Répertoire d'une cible. Un lien symbolique à la place du répertoire est refusé."""
        return resolve_inside(self.vault_path, validate_target(target))

    def _entry_path(self, target: str, filename: str) -> str:
        return resolve_inside(self._target_dir(target), validate_firmware_name(filename))

    @staticmethod
    def _write_atomic(directory: str, filename: str, content: bytes):
        """
        Fichier temporaire (O_EXCL) dans le même répertoire, puis renommage.

        `os.replace` remplace un éventuel lien posé entre-temps au lieu de le suivre, et
        aucun lecteur ne voit un firmware à moitié écrit.
        """
        fd, tmp_path = tempfile.mkstemp(prefix=".upload-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, os.path.join(directory, filename))
        except BaseException:
            os.unlink(tmp_path)
            raise

    def _calculate_checksum(self, filepath: str, algorithm: str = 'md5') -> str:
        """Calculates the checksum of a file."""
        if not os.path.exists(filepath):
            return None
        
        hash_algo = getattr(hashlib, algorithm)()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(4096), b""):
                hash_algo.update(chunk)
        return hash_algo.hexdigest()

    def save_firmware(self, target: str, filename: str, content: bytes) -> Dict[str, str]:
        """Saves firmware and generates md5 and sha256 checksums."""
        target_dir = self._target_dir(target)
        self._entry_path(target, filename)
        validate_firmware_extension(filename)
        if len(content) > self.max_bytes:
            raise FirmwareTooLarge(f"Firmware larger than {self.max_bytes} bytes")

        checksums = {
            "md5": hashlib.md5(content).hexdigest(),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        self._write_atomic(target_dir, filename, content)
        for algorithm, digest in checksums.items():
            self._write_atomic(target_dir, f"{filename}.{algorithm}", digest.encode("ascii"))
            
        logger.info(f"Saved firmware {filename} to {target_dir}")
        return checksums

    def list_firmwares(self) -> Dict[str, List[Dict]]:
        """Lists all firmwares and their details."""
        result = {target: [] for target in TARGETS}
        
        for target in TARGETS:
            for filename in sorted(os.listdir(self._target_dir(target))):
                if filename.startswith(".") or filename.endswith((".md5", ".sha256")):
                    continue
                try:
                    filepath = self.get_firmware_path(target, filename)
                except SecurityError:
                    # Dépôt manuel : inutilisable par l'API, donc signalé plutôt qu'affiché.
                    logger.warning(f"Ignored vault entry with a refused name in {target}: {filename!r}")
                    continue
                if not filepath:
                    continue

                result[target].append({
                    "filename": filename,
                    "target": target,
                    "size_bytes": os.path.getsize(filepath),
                    "md5": self._stored_checksum(target, filename, "md5")
                })
                
        return result

    def _stored_checksum(self, target: str, filename: str, algorithm: str) -> str:
        """Empreinte enregistrée à l'upload, recalculée si le fichier annexe manque."""
        filepath = self._entry_path(target, filename)
        sidecar = resolve_inside(self._target_dir(target), f"{filename}.{algorithm}")
        if os.path.exists(sidecar):
            with open(sidecar, "r") as f:
                return f.read().strip()
        return self._calculate_checksum(filepath, algorithm)
        
    def get_firmware_path(self, target: str, filename: str) -> Optional[str]:
        filepath = self._entry_path(target, filename)
        try:
            if stat.S_ISREG(os.lstat(filepath).st_mode):
                return filepath
        except FileNotFoundError:
            pass
        return None

    def get_checksums(self, target: str, filename: str) -> Optional[Dict[str, str]]:
        """Returns MD5 and SHA256 checksums for a specific firmware."""
        if not self.get_firmware_path(target, filename):
            return None
        return {algorithm: self._stored_checksum(target, filename, algorithm) for algorithm in ("md5", "sha256")}

    def verify_firmware(self, target: str, filename: str, expected: Optional[Dict[str, str]] = None) -> Optional[Dict]:
        """
        Recalcule les empreintes et les compare à celles de l'upload, puis à `expected`.

        Une référence absente n'est pas une réussite : comparer un fichier à lui-même ne prouve rien.
        """
        filepath = self.get_firmware_path(target, filename)
        if not filepath:
            return None
        report = {"ok": True}
        for algorithm in ("md5", "sha256"):
            sidecar = resolve_inside(self._target_dir(target), f"{filename}.{algorithm}")
            stored = self._stored_checksum(target, filename, algorithm) if os.path.exists(sidecar) else None
            computed = self._calculate_checksum(filepath, algorithm)
            wanted = (expected or {}).get(algorithm)
            match = stored == computed and (wanted is None or wanted.lower() == computed)
            report[algorithm] = {"stored": stored, "computed": computed, "match": match}
            report["ok"] = report["ok"] and match
        return report

    def delete_firmware(self, target: str, filename: str) -> bool:
        """Deletes a firmware and its checksum files."""
        filepath = self.get_firmware_path(target, filename)
        if not filepath:
            return False
            
        try:
            # `os.remove` supprime l'entrée elle-même, jamais la cible d'un lien.
            os.remove(filepath)
            for algorithm in ("md5", "sha256"):
                if os.path.lexists(f"{filepath}.{algorithm}"):
                    os.remove(f"{filepath}.{algorithm}")
            logger.info(f"Deleted firmware {filename} from {validate_target(target)}")
            return True
        except OSError as e:
            logger.error(f"Failed to delete {filepath}: {e}")
            return False

vault_manager = VaultManager()
