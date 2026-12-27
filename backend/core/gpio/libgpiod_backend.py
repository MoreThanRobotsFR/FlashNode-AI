import logging
import time
from .base import GPIOBackend, GPIOError

logger = logging.getLogger(__name__)


class LibgpiodBackend(GPIOBackend):
    """
    GPIO backend using libgpiod v2 Python API (python3-gpiod >= 2.0).
    NON TESTÉ SUR CARTE.

    Une broche inaccessible lève GPIOError : jamais de repli simulé sur le matériel.

    Pin mapping is loaded from config/gpio_mapping.json.
    Each pin entry must have: id, chip (e.g. "/dev/gpiochip3"), offset (int), label (str), active ("high"|"low").
    """

    def __init__(self):
        super().__init__()
        self.gpiod = None
        self._lines = {}    # pin_id -> gpiod.LineRequest object

        try:
            import gpiod
            # Detect API version: v2 has gpiod.request_lines(), v1 has gpiod.Chip()
            if not hasattr(gpiod, 'request_lines'):
                raise ImportError(
                    "libgpiod v2 required (gpiod.request_lines not found). "
                    "Install python3-gpiod >= 2.0 or upgrade libgpiod."
                )
            self.gpiod = gpiod
            logger.info(f"libgpiod v2 module imported successfully (version: {getattr(gpiod, '__version__', 'unknown')})")
        except ImportError as e:
            logger.error(f"Failed to import gpiod v2: {e}")

    def _get_line(self, pin_id: str):
        """Get or request a gpiod v2 line for the given pin_id."""
        self._check(pin_id)
        if not self.gpiod:
            raise GPIOError("libgpiod v2 is not available")
        if pin_id in self._lines:
            return self._lines[pin_id]

        pin = self.pins[pin_id]
        chip_path, offset = pin["chip"], int(pin["offset"])
        try:
            # gpiod v2 API: request_lines(chip, {offset: LineSettings})
            line_settings = self.gpiod.LineSettings(
                direction=self.gpiod.line.Direction.OUTPUT,
                output_value=self.gpiod.line.Value.INACTIVE,
            )
            request = self.gpiod.request_lines(
                chip_path,
                consumer="flashnode-ai",
                config={offset: line_settings}
            )
        except Exception as e:
            raise GPIOError(f"Cannot use GPIO {pin_id} ({chip_path}:{offset}): {e}") from e
        self._lines[pin_id] = request
        logger.info(f"Requested GPIO line (v2): {pin_id} -> {chip_path}:{offset}")
        return request

    def _to_gpio_value(self, pin_id: str, int_value: int):
        """Convert integer 0/1 to gpiod v2 Value enum, respecting active-low config."""
        active_low = self.pins[pin_id].get("active", "high") == "low"
        # When active_low: writing 1 means INACTIVE (inverted)
        if active_low:
            int_value = 1 - int_value
        return self.gpiod.line.Value.ACTIVE if int_value else self.gpiod.line.Value.INACTIVE

    def set(self, pin_id: str, value: int):
        self._check(pin_id, value)
        request = self._get_line(pin_id)
        try:
            request.set_value(int(self.pins[pin_id]["offset"]), self._to_gpio_value(pin_id, value))
        except Exception as e:
            raise GPIOError(f"Cannot set GPIO {pin_id}: {e}") from e
        logger.info(f"GPIO {pin_id} -> {value}")

    def get(self, pin_id: str) -> int:
        request = self._get_line(pin_id)
        try:
            raw = 1 if request.get_value(int(self.pins[pin_id]["offset"])) == self.gpiod.line.Value.ACTIVE else 0
        except Exception as e:
            raise GPIOError(f"Cannot read GPIO {pin_id}: {e}") from e
        # Invert if active-low
        return 1 - raw if self.pins[pin_id].get("active", "high") == "low" else raw

    def pulse(self, pin_id: str, duration_ms: int):
        self.set(pin_id, 1)
        time.sleep(duration_ms / 1000.0)
        self.set(pin_id, 0)

    def cleanup(self):
        """Release all GPIO line requests."""
        for pin_id, request in self._lines.items():
            try:
                request.release()
                logger.info(f"Released GPIO line: {pin_id}")
            except Exception:
                pass
        self._lines.clear()

    @property
    def is_mock(self) -> bool:
        return False

    @property
    def backend_name(self) -> str:
        return "libgpiod-v2"
