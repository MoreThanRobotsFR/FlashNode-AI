"""Tests sur ordinateur : GPIO simulé, coffre et historique temporaires, faux outils de flashage."""

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# Les singletons du backend lisent l'environnement à l'import.
_ROOT = Path(tempfile.mkdtemp(prefix="flashnode-tests-"))
os.environ.update({
    "GPIO_BACKEND": "mock",
    "MCP_ENABLED": "false",
    "VAULT_PATH": str(_ROOT / "vault"),
    "HISTORY_DB": str(_ROOT / "history.db"),
    "FIRMWARE_IMPORT_DIR": str(_ROOT / "import"),
})
for name in ("FLASHNODE_BIND", "FLASHNODE_API_KEY", "FLASHNODE_ALLOWED_ORIGINS", "FLASHNODE_PUBLISHED_ON_LOOPBACK",
             "MCP_HOST", "FIRMWARE_FETCH_ALLOWED_HOSTS"):
    os.environ.pop(name, None)
(_ROOT / "import").mkdir()

MALICIOUS_NAMES = [
    "../escape.bin", "../../escape.bin", "/etc/hostname", "..", ".", "", "sub/fw.bin",
    "..\\escape.bin", "fw\0.bin", "%2e%2e%2fescape.bin", ".hidden.bin", "-rf.bin",
    "a; b; .bin", "a; b c; .bin", "a|b.bin", "$(id).bin",
    "`id`.bin", "[exec id].bin", "$env(HOME).bin", "{a}.bin", "a b.bin", "a\"b.bin", "a'b.bin",
    "fw.bin\n", "fw\nexit.bin", "é.bin", "\u2025/fw.bin", "a" * 129, "fw.bin.md5", "fw.bin.SHA256",
]


@pytest.fixture
def root():
    return _ROOT


@pytest.fixture
def vault():
    """Le coffre utilisé par l'API et le MCP, vidé avant chaque test."""
    from core.vault_manager import vault_manager
    for target in ("RP2040", "ESP32"):
        for entry in (_ROOT / "vault" / target).iterdir():
            entry.unlink()
    return vault_manager


@pytest.fixture
def snapshot(root):
    """Contenu de tout le répertoire de test hors historique, pour prouver qu'un refus n'écrit rien."""
    def take():
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
                if p.is_file() and not p.name.startswith("history.db")}
    return take


@pytest.fixture
def fake_tools(tmp_path, monkeypatch):
    """Faux openocd, esptool.py et picotool, seuls dans le PATH. Renvoie la liste de leurs appels."""
    bin_dir, log = tmp_path / "bin", tmp_path / "calls.jsonl"
    bin_dir.mkdir()
    script = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "files = {n: open(n, 'rb').read().decode('latin-1') for n in os.listdir('.')} "
        "if 'flashnode-openocd-' in os.getcwd() else {}\n"
        f"open({str(log)!r}, 'a').write(json.dumps("
        "{'argv': [os.path.basename(sys.argv[0]), *sys.argv[1:]], 'cwd_files': files}) + '\\n')\n"
    )
    for name in ("openocd", "esptool.py", "picotool"):
        tool = bin_dir / name
        tool.write_text(script)
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(bin_dir))

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return calls


@pytest.fixture
def serial_port(monkeypatch):
    """Fait croire que /dev/ttyUSB0 est branché."""
    import core.flasher.esptool_runner as runner
    monkeypatch.setattr(runner, "list_serial_ports", lambda: ["/dev/ttyUSB0"])
    return "/dev/ttyUSB0"
