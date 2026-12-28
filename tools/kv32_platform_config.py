"""Single source of truth for platform.json loading and validation.

configure.py and tests/run_tests.py both import this module so that a
configuration accepted by the build is also accepted by the regression.

Two rule sets exist:
  * platform rules: what the RTL, PMA and generated headers require;
  * harness rules: extra layout/timing assumptions of the simulator and the
    fixture generator.  Every Verilator build produced by configure.py is a
    test harness, so build mode applies both sets.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "config" / "platform.json"
KEYS = ("ram_base", "ram_bytes", "reset_pc", "mtvec_reset", "test_tohost", "clock_hz",
        "msip_addr", "mtimecmp_addr", "mtime_addr", "uart_tx_addr", "uart_status_addr", "uart_div")
MMIO_SPANS = (("msip_addr", 4), ("mtimecmp_addr", 8), ("mtime_addr", 8),
              ("uart_tx_addr", 4), ("uart_status_addr", 4))

# Harness layout: reset entry at RAM_BASE, trap entry at +0x100 (spec 3.3),
# fixture text at +0x200, tohost at +0x1000, data/bss up to +0x2000.
HARNESS_MTVEC_OFFSET = 0x100
HARNESS_TOHOST_OFFSET = 0x1000
HARNESS_MIN_RAM_BYTES = 0x2000
# The C++ UART monitor samples at mid-bit, so a bit must last at least two clocks.
HARNESS_UART_DIV_MIN = 2
# Upper bound keeps the longest UART fixture (15 frames) inside the fixed
# 90000-cycle IRQ windows and the 100000-cycle per-case watchdog.
HARNESS_UART_DIV_MAX = 512


class ConfigError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise ConfigError(message)


def _number(key, value):
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError:
            raise ConfigError(f"{key}: not an integer: {value!r}") from None
    _require(type(value) is int, f"{key}: must be an integer or integer string")
    return value


def load(path=DEFAULT_PATH):
    """Read a platform.json file and return {key: int} without validation."""
    path = Path(path)
    try:
        raw = json.loads(path.read_text())
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from None
    except json.JSONDecodeError as error:
        raise ConfigError(f"{path}: invalid JSON: {error}") from None
    _require(isinstance(raw, dict) and set(raw) == set(KEYS),
             "platform.json must contain exactly these keys: " + ", ".join(KEYS))
    return {key: _number(key, raw[key]) for key in KEYS}


def validate_platform(values):
    _require(all(0 <= values[key] <= 0xFFFFFFFF for key in KEYS),
             "configuration values must be unsigned 32-bit integers")
    base, size = values["ram_base"], values["ram_bytes"]
    _require(not base & 3 and not size & 3 and size >= 0x400 and base + size <= 1 << 32,
             "RAM must be word-aligned, at least 0x400 bytes and must not wrap")
    _require(not values["reset_pc"] & 1 and base <= values["reset_pc"] <= base + size - 2,
             "reset_pc must be a complete aligned RAM halfword")
    for key in ("mtvec_reset", "test_tohost"):
        _require(not values[key] & 3 and base <= values[key] <= base + size - 4,
                 f"{key} must be a complete aligned RAM word")
    _require(values["clock_hz"] > 0, "clock_hz must be positive")
    _require(values["uart_div"] > 0, "uart_div must be positive")
    regions = [(base, size)]
    for key, span in MMIO_SPANS:
        address = values[key]
        _require(not address & 3 and address + span <= 1 << 32,
                 f"{key} must be word-aligned and must not cross the top of the address space")
        _require(not any(address < other + length and other < address + span for other, length in regions),
                 f"{key} overlaps RAM or another MMIO register")
        regions.append((address, span))


def validate_harness(values):
    base = values["ram_base"]
    _require(values["reset_pc"] == base, "harness requires reset_pc == ram_base")
    _require(values["mtvec_reset"] == base + HARNESS_MTVEC_OFFSET,
             f"harness requires mtvec_reset == ram_base + {HARNESS_MTVEC_OFFSET:#x}")
    _require(values["test_tohost"] == base + HARNESS_TOHOST_OFFSET,
             f"harness requires test_tohost == ram_base + {HARNESS_TOHOST_OFFSET:#x}")
    _require(values["ram_bytes"] >= HARNESS_MIN_RAM_BYTES,
             f"harness requires ram_bytes >= {HARNESS_MIN_RAM_BYTES:#x}")
    _require(HARNESS_UART_DIV_MIN <= values["uart_div"] <= HARNESS_UART_DIV_MAX,
             f"harness requires {HARNESS_UART_DIV_MIN} <= uart_div <= {HARNESS_UART_DIV_MAX}")


def load_validated(path=DEFAULT_PATH, harness=True):
    values = load(path)
    validate_platform(values)
    if harness:
        validate_harness(values)
    return values
