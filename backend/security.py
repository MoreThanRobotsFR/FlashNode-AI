"""
FlashNode-AI — contrôles de sécurité (module pur : bibliothèque standard uniquement).

Aucune dépendance à FastAPI, au MCP ou au matériel : tout est testable sur ordinateur.
NON TESTÉ SUR CARTE.

Chaque fonction `validate_*` renvoie la valeur normalisée ou lève `SecurityError`.
"""

import hmac
import ipaddress
import os
import re
import socket
import stat
from typing import Callable, Iterable, List, Optional, Sequence


class SecurityError(ValueError):
    """Entrée refusée. Le message ne contient ni chemin interne ni secret."""


class FirmwareTooLarge(SecurityError):
    """Contenu plus gros que la limite autorisée."""


# ── Listes autorisées ────────────────────────────────────────────────────────

TARGETS = ("RP2040", "ESP32")
TOOLS = ("picotool", "esptool", "openocd")
CHIPS = (
    "auto", "esp32", "esp32s2", "esp32s3", "esp32c2", "esp32c3",
    "esp32c5", "esp32c6", "esp32h2", "esp32p4",
)
FIRMWARE_EXTENSIONS = (".bin", ".uf2", ".elf", ".hex")

# Scripts fournis par OpenOCD. Ajouter une sonde = ajouter une ligne ici.
OPENOCD_INTERFACES = ("interface/cmsis-dap.cfg", "interface/jlink.cfg", "interface/stlink.cfg")
OPENOCD_TARGETS = ("target/rp2040.cfg",)

MAX_FLASH_ADDRESS = 0x0200_0000  # 32 Mio
MIN_BAUDRATE, MAX_BAUDRATE = 300, 4_000_000
MIN_ADAPTER_SPEED, MAX_ADAPTER_SPEED = 1, 50_000  # kHz
MAX_DURATION_MS = 600_000  # 10 minutes
_DIGEST_LENGTH = {"md5": 32, "sha256": 64}

# `fullmatch` partout : `$` accepterait un retour à la ligne final.
_FIRMWARE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SIDECAR_SUFFIXES = (".md5", ".sha256")
_SERIAL_TTY = re.compile(r"/dev/tty(?:USB|ACM)[0-9]{1,3}")
_SERIAL_BY_ID = re.compile(r"/dev/serial/by-id/[A-Za-z0-9][A-Za-z0-9._:+-]{0,199}")
_FLASH_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{1,8}")

# Seules formes acceptées après `-c`. Le nom du fichier est une constante
# (voir `core/flasher/openocd_runner.py`) : aucune donnée utilisateur n'arrive au TCL.
_STAGED = r"firmware\.(?:bin|uf2|elf|hex)"
_OPENOCD_COMMANDS = tuple(re.compile(p) for p in (
    r"adapter speed [0-9]{1,5}",
    rf"program {_STAGED} verify reset exit",
    rf"verify_image {_STAGED}",
    r"exit",
))


# ── Noms et énumérations ─────────────────────────────────────────────────────

def _choice(value: object, allowed: Sequence[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise SecurityError(f"Invalid {label}. Allowed: {', '.join(allowed)}")
    return value


def validate_firmware_name(name: object) -> str:
    if not isinstance(name, str) or not _FIRMWARE_NAME.fullmatch(name):
        raise SecurityError(
            "Invalid firmware name: 1 to 128 characters among A-Z a-z 0-9 . _ - "
            "and it must start with a letter or a digit"
        )
    # `a.bin.md5` écraserait l'empreinte de `a.bin`.
    if name.lower().endswith(_SIDECAR_SUFFIXES):
        raise SecurityError("Invalid firmware name: .md5 and .sha256 are reserved")
    return name


def validate_firmware_extension(name: str) -> str:
    if not name.lower().endswith(FIRMWARE_EXTENSIONS):
        raise SecurityError(f"Invalid firmware type. Allowed: {', '.join(FIRMWARE_EXTENSIONS)}")
    return name


def validate_target(target: object) -> str:
    return _choice(target.upper() if isinstance(target, str) else target, TARGETS, "target")


def validate_tool(tool: object, allowed: Sequence[str] = TOOLS) -> str:
    return _choice(tool, allowed, "tool")


def validate_chip(chip: object) -> str:
    return _choice(chip, CHIPS, "chip")


def validate_openocd_interface(cfg: object) -> str:
    return _choice(cfg, OPENOCD_INTERFACES, "OpenOCD interface config")


def validate_openocd_target(cfg: object) -> str:
    return _choice(cfg, OPENOCD_TARGETS, "OpenOCD target config")


def _bounded_int(value: object, low: int, high: int, label: str) -> int:
    # bool est un int en Python : refusé explicitement.
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SecurityError(f"Invalid {label}: integer between {low} and {high} expected")
    return value


def validate_baudrate(value: object) -> int:
    return _bounded_int(value, MIN_BAUDRATE, MAX_BAUDRATE, "baudrate")


def validate_adapter_speed(value: object) -> int:
    return _bounded_int(value, MIN_ADAPTER_SPEED, MAX_ADAPTER_SPEED, "adapter speed")


def validate_duration_ms(value: object, low: int = 1, high: int = MAX_DURATION_MS) -> int:
    return _bounded_int(value, low, high, "duration (ms)")


def validate_digest(value: object, algorithm: str) -> str:
    """Empreinte hexadécimale complète, en minuscules."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{%d}" % _DIGEST_LENGTH[algorithm], value):
        raise SecurityError(f"Invalid {algorithm}: {_DIGEST_LENGTH[algorithm]} hexadecimal characters expected")
    return value.lower()


def validate_flash_address(value: object) -> str:
    if (not isinstance(value, str) or not _FLASH_ADDRESS.fullmatch(value)
            or int(value, 16) >= MAX_FLASH_ADDRESS):
        raise SecurityError(f"Invalid flash address: hexadecimal below {MAX_FLASH_ADDRESS:#x} expected")
    return value.lower()


def validate_port(port: object, available: Optional[Iterable[str]] = None) -> str:
    """Forme du port, puis présence dans `available` si la liste est fournie."""
    if not isinstance(port, str) or not (_SERIAL_TTY.fullmatch(port) or _SERIAL_BY_ID.fullmatch(port)):
        raise SecurityError("Invalid port: /dev/ttyUSB*, /dev/ttyACM* or /dev/serial/by-id/* expected")
    if available is not None and port not in set(available):
        raise SecurityError("Serial port not connected")
    return port


# ── Fichiers ─────────────────────────────────────────────────────────────────

def resolve_inside(base: str, user_path: object) -> str:
    """
    Chemin réel d'une entrée directe de `base`.

    `user_path` est un nom, jamais un chemin : absolu, `..`, séparateurs, NUL et liens
    symboliques sont refusés. L'entrée peut ne pas exister encore.
    """
    if not isinstance(user_path, str) or not user_path or "\0" in user_path:
        raise SecurityError("Invalid path")
    if "/" in user_path or "\\" in user_path or user_path in (".", "..") or os.path.isabs(user_path):
        raise SecurityError("Invalid path: a plain file name is expected")

    real_base = os.path.realpath(base)
    candidate = os.path.join(real_base, user_path)
    if os.path.islink(candidate):
        raise SecurityError("Invalid path: symbolic links are refused")
    resolved = os.path.realpath(candidate)
    try:
        inside = os.path.commonpath([real_base, resolved]) == real_base
    except ValueError:  # lecteurs différents sous Windows
        inside = False
    if not inside or resolved == real_base:
        raise SecurityError("Invalid path: outside of the allowed directory")
    return resolved


def read_regular_file(path: str, max_bytes: int) -> bytes:
    """
    Lit un fichier ordinaire sans suivre de lien.

    Le contrôle porte sur le descripteur ouvert, pas sur le chemin : pas de fenêtre
    entre la vérification et la lecture. O_NONBLOCK évite de rester bloqué sur un FIFO.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SecurityError("File not found or not readable") from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise SecurityError("Not a regular file")
    with os.fdopen(fd, "rb") as handle:
        content = handle.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise FirmwareTooLarge(f"Firmware larger than {max_bytes} bytes")
    return content


def validate_firmware_path(path: object) -> str:
    """Dernier contrôle avant un outil : absolu, nom valide, fichier ordinaire."""
    if not isinstance(path, str) or "\0" in path or not os.path.isabs(path):
        raise SecurityError("Invalid firmware path")
    validate_firmware_name(os.path.basename(path))
    try:
        mode = os.lstat(path).st_mode
    except OSError as exc:
        raise SecurityError("Firmware not found") from exc
    if not stat.S_ISREG(mode):
        raise SecurityError("Firmware is not a regular file")
    return path


# ── OpenOCD ──────────────────────────────────────────────────────────────────

def validate_openocd_argv(argv: Sequence[str]) -> List[str]:
    """
    Refuse tout argv qui n'est pas exactement `openocd (-f <cfg connu> | -c <forme connue>)+`.

    OpenOCD interprète `-c` en TCL (`;`, `[...]`, `$`, `exec`...) : liste fermée plutôt
    qu'échappement.
    """
    args = list(argv)
    if len(args) < 3 or len(args) % 2 == 0 or args[0] != "openocd":
        raise SecurityError("Invalid OpenOCD command")
    for flag, value in zip(args[1::2], args[2::2]):
        if flag == "-f":
            _choice(value, OPENOCD_INTERFACES + OPENOCD_TARGETS, "OpenOCD config")
        elif flag == "-c":
            if not isinstance(value, str) or not any(p.fullmatch(value) for p in _OPENOCD_COMMANDS):
                raise SecurityError("Invalid OpenOCD command")
        else:
            raise SecurityError("Invalid OpenOCD command")
    return args


# ── Réseau sortant (SSRF) ────────────────────────────────────────────────────

# Préfixes IPv6 qui transportent une adresse IPv4 : la cible réelle échapperait au contrôle.
_EMBEDDED_V4 = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32"))


def is_blocked_ip(address: str) -> bool:
    """Vrai pour toute adresse qui n'est pas une adresse publique ordinaire."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return is_blocked_ip(str(ip.ipv4_mapped))
        if ip.is_site_local or any(ip in net for net in _EMBEDDED_V4):
            return True
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def resolve_host(host: str, port: int = 443) -> List[str]:
    """Toutes les adresses de `host`, sans doublon, dans l'ordre du système."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def is_blocked_host(host: object, resolver: Callable[[str], List[str]] = resolve_host) -> bool:
    """
    Vrai si `host` ne se résout pas, ou si UNE SEULE de ses adresses est interdite.

    Pour se connecter ensuite, réutiliser les adresses vérifiées (voir `core/safe_fetch.py`) :
    une seconde résolution rouvrirait la porte au DNS rebinding.
    """
    if not isinstance(host, str) or not host:
        return True
    try:
        addresses = resolver(host)
    except (OSError, UnicodeError):
        return True
    return not addresses or any(is_blocked_ip(a) for a in addresses)


# ── Secret et exposition réseau ──────────────────────────────────────────────

MIN_API_KEY_LENGTH = 32


def compare_secret(provided: object, expected: object) -> bool:
    """Comparaison à temps constant. Un secret attendu vide ne correspond jamais."""
    if not isinstance(provided, str) or not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def is_loopback_bind(host: object) -> bool:
    if not isinstance(host, str):
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def require_auth_config(host: str, api_key: Optional[str], *, published_on_loopback: bool = False) -> None:
    """
    Refuse une écoute réseau sans clé. La clé elle-même est vérifiée par `access_policy.py`.

    `published_on_loopback` : le processus est dans un conteneur dont les ports ne sont
    publiés que sur 127.0.0.1 de l'hôte (cas de docker-compose.yml).
    """
    if is_loopback_bind(host) or published_on_loopback:
        return
    if not api_key or len(api_key) < MIN_API_KEY_LENGTH:
        raise SecurityError(
            f"Refusing to listen on {host}: FLASHNODE_API_KEY must have at least {MIN_API_KEY_LENGTH} characters."
        )
