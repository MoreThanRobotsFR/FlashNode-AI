"""Ports série réellement présents, sous leurs seules formes autorisées."""

import glob
import os
import re
from typing import List


def list_serial_ports() -> List[str]:
    return sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*") + _by_id())


def _by_id() -> List[str]:
    """Un lien by-id n'est retenu que s'il mène à un ttyUSB ou un ttyACM."""
    return [p for p in glob.glob("/dev/serial/by-id/*")
            if re.fullmatch(r"/dev/tty(?:USB|ACM)[0-9]+", os.path.realpath(p))]
