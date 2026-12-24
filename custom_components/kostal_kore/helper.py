"""Code to handle the Plenticore API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any, Final, cast

from aiohttp.client_exceptions import ClientError
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers.device_registry import DeviceInfo
from yarl import URL

from .const import CONF_INSTALLER_ACCESS, DOMAIN
from .const_ids import ModuleId, SettingId
from .pykoplenti import ApiClient, ApiException
from .repairs import clear_issue, create_installer_required_issue

_LOGGER = logging.getLogger(__name__)

# Known hostname identifiers
_KNOWN_HOSTNAME_IDS: Final[tuple[str, ...]] = (SettingId.HOSTNAME, "Hostname")

# Performance constants
HOSTNAME_ID_TIMEOUT_SECONDS: Final[float] = 30.0
DEFAULT_CONFIRMATION_CODE_LEN: Final[int] = 6
DEFAULT_CONFIRMATION_CODE_ALPHABET: Final[str] = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def device_info_as_dict(device_info: DeviceInfo | None) -> dict[str, Any]:
    """Return the set fields of a device info as a new dict.

    Home Assistant 2026.12 made ``DeviceInfo`` a dataclass and drops its
    dict-style access in 2027.12; before that it is a plain dict.
    """
    if device_info is None:
        return {}
    if isinstance(device_info, Mapping):
        return dict(device_info)
    fields: dict[str, Any] = device_info.as_dict()
    return fields


def validate_bind_address(value: Any) -> str | None:
    """Return the cleaned bind IP for the Modbus proxy, or None if invalid.

    Single validation authority for ``CONF_MODBUS_PROXY_BIND``: only literal
    IP addresses are accepted so a typo can never silently bind the inverter
    control proxy to an unexpected interface. The options flow surfaces None
    as a visible form error instead of silently rewriting the stored value;
    the proxy itself logs a warning for anything non-loopback it binds.
    """
    text = str(value).strip()
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return None
    return text


# ASCII digits only: bare int() also accepts signs, underscores, and non-ASCII
# decimal digits ('3.5.-1' -> (3, 5, -1)), which would silently bypass the
# documented None fail-safe for malformed vendor strings.
_VERSION_PART_RE: Final = re.compile(r"[0-9]+")


def parse_firmware_version(raw: str | None) -> tuple[int, int, int] | None:
    """Parse a Kostal firmware string like ``'03.05.00.20534'`` to ``(3, 5, 0)``.

    Returns ``None`` for missing or unparseable values (e.g. ``'unknown'``, a
    string with fewer than three dotted parts, or non-ASCII-digit components)
    so callers can treat unknown firmware as "no version-gated behaviour"
    rather than guessing.
    """
    if not raw:
        return None
    parts = raw.strip().split(".")
    if len(parts) < 3:
        return None
    if any(not _VERSION_PART_RE.fullmatch(part) for part in parts[:3]):
        return None
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def firmware_at_least(
    version: tuple[int, int, int] | None, major: int, minor: int, patch: int = 0
) -> bool:
    """Return ``True`` when parsed ``version`` is >= ``(major, minor, patch)``.

    An unknown (``None``) version returns ``False`` — fail-safe, so we never
    assume a newer-firmware feature is present when we cannot prove it.
    """
    if version is None:
        return False
    return version >= (major, minor, patch)


# Safety-first heuristic: only treat very small active-PV values as kOhm-reported.
# This avoids masking critical low-ohm readings (e.g. 5000 Ohm).
ISOLATION_KOHM_HEURISTIC_MAX: Final[float] = 1000.0

# Modbus isolation-resistance sentinel (= 0xFFFF × 1000, i.e. UINT16-max
# multiplied by the inverter's internal kΩ→Ω scale factor = 65,535,000 Ω).
#
# Kostal uses this when the UINT16 kΩ channel overflows (~65.535 MΩ max) or
# when no measurement is available. During PV / IsoMeas it matches the WR UI
# showing about "65.5 MΩ" (very high / off-scale). At night it means "no reading".
ISOLATION_SENTINEL_OHM: Final[float] = 65_535_000.0
ISOLATION_OFF_SCALE_DISPLAY_MOHM: Final[float] = 65.5

# Do not restore persisted isolation samples older than this (seconds).
ISOLATION_PERSIST_MAX_AGE_SECONDS: Final[float] = 86_400.0

# Conservative DC→AC factor when comparing Modbus total_dc_power (register 100,
# DC side) with home_from_* registers (AC house consumption, Kostal footnote 8).
INVERTER_DC_TO_AC_EFFICIENCY: Final[float] = 0.96


def optional_float(val: Any) -> float | None:
    """Parse a numeric Modbus/REST value; reject NaN/Inf."""
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


# The home_from_* registers jitter a few watts below zero whenever the battery
# or PV supplies the house (-0.07 to -12.75 W seen on a G3). That is measurement
# noise, not a fault; only values beyond this band are worth a warning.
HOME_POWER_NOISE_BAND_W: Final[float] = 50.0
NEGATIVE_HOME_POWER_WARN_INTERVAL_S: Final[float] = 600.0
_negative_home_power_warned_at: dict[str, float] = {}


def safe_home_power_w(value: float | None, *, register: str) -> float:
    """Return non-negative home power [W]; warn (rate-limited) on real negatives."""
    if value is None:
        return 0.0
    if value < 0:
        if value >= -HOME_POWER_NOISE_BAND_W:
            return 0.0
        # Several consumers sum the same poll; one warning per register and
        # interval is enough.
        now = time.monotonic()
        last = _negative_home_power_warned_at.get(register)
        if last is None or now - last >= NEGATIVE_HOME_POWER_WARN_INTERVAL_S:
            _negative_home_power_warned_at[register] = now
            _LOGGER.warning(
                "Unexpected negative home power on %s: %s W — treating as 0",
                register,
                value,
            )
        return 0.0
    return value


def sum_home_consumption_power_w(
    home_from_pv: float | None,
    home_from_battery: float | None,
    home_from_grid: float | None,
) -> float | None:
    """Sum Kostal home_from_* [W] when all three registers are present."""
    parts = (home_from_pv, home_from_battery, home_from_grid)
    if all(p is None for p in parts):
        return None
    if any(p is None for p in parts):
        return None
    return (
        safe_home_power_w(home_from_pv, register="home_from_pv")
        + safe_home_power_w(home_from_battery, register="home_from_battery")
        + safe_home_power_w(home_from_grid, register="home_from_grid")
    )


def dc_pv_power_to_ac_estimate_w(dc_power_w: float) -> float:
    """Estimate AC PV output from total_dc_power (register 100)."""
    return max(0.0, dc_power_w * INVERTER_DC_TO_AC_EFFICIENCY)


def battery_efficiency_measurement_quality(
    charge_pv_kwh: float,
    charge_grid_kwh: float,
) -> str:
    """Classify hybrid battery-efficiency inputs for sensor attributes."""
    total = charge_pv_kwh + charge_grid_kwh
    if total <= 0:
        return "no_charge"
    if charge_grid_kwh <= 0:
        return "pure_dc"
    if charge_pv_kwh <= 0:
        return "pure_ac"
    grid_share = charge_grid_kwh / total
    # Heuristic bands for sensor attributes (not used in control logic).
    if grid_share < 0.05:
        return "mostly_dc"
    if grid_share > 0.95:
        return "mostly_ac"
    return "mixed"


def integration_entry_store(hass: HomeAssistant, entry_id: str) -> dict[str, Any]:
    """Return mutable per-entry integration state store.

    During normal operation the store lives in hass.data[DOMAIN][entry_id].
    After async_unload_entry has popped the entry, callers may still fire
    (e.g. lingering callbacks). In that case we return a detached empty dict
    so writes are harmless no-ops instead of resurrecting the store.
    """
    domain_data = hass.data.get(DOMAIN)
    if domain_data is None:
        # Integration not set up at all — should not happen during normal
        # operation, but return detached dict to be safe.
        _LOGGER.debug("integration_entry_store called but DOMAIN not in hass.data")
        return {}
    entry_data = domain_data.get(entry_id)
    if entry_data is None:
        # Entry not (or no longer) in domain data. Return detached dict
        # to avoid re-creating a ghost store after unload.
        _LOGGER.debug("integration_entry_store: entry %s not in domain data", entry_id)
        return {}
    return cast(dict[str, Any], entry_data)


def generate_confirmation_code(
    *,
    length: int = DEFAULT_CONFIRMATION_CODE_LEN,
    alphabet: str = DEFAULT_CONFIRMATION_CODE_ALPHABET,
) -> str:
    """Generate a short human-friendly confirmation code."""
    return "".join(secrets.choice(alphabet) for _ in range(length))


def normalize_isolation_resistance_ohm(
    value: Any,
    *,
    pv_active: bool,
    inverter_state: int | None = None,
) -> float | None:
    """Normalize isolation resistance to ohm across firmware unit variants.

    Some firmware variants report isolation resistance in kOhm while others use
    ohm. When PV is actively producing and a very small value (<10k) is seen, it
    is treated as kOhm and converted to ohm.
    """
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    if not pv_active:
        return numeric
    if inverter_state in (0, 1, 10, 15):
        return numeric
    if 0 < abs(numeric) <= ISOLATION_KOHM_HEURISTIC_MAX:
        # Bug #10: boundary is INCLUSIVE. A reading of exactly 1000 kΩ (= 1 MΩ)
        # is a healthy isolation value and must be converted to 1_000_000 Ω.
        # The strict `<` form would leave 1000 as raw Ω → false critical alarm.
        return numeric * 1000.0
    return numeric

# Inverter state constants
INVERTER_STATE_OFF: Final[int] = 0
INVERTER_STATE_INIT: Final[int] = 1
INVERTER_STATE_ISOMEAS: Final[int] = 2


def is_isolation_sentinel_ohm(value: float) -> bool:
    """Return True when Modbus register 120 reports the Kostal sentinel / overflow."""
    return value == ISOLATION_SENTINEL_OHM


def isolation_sentinel_as_off_scale_high(
    *, pv_active: bool, inverter_state: int | None
) -> bool:
    """During production, treat the sentinel like the WR's ~65.5 MΩ off-scale display."""
    return isolation_measurement_expected(
        pv_active=pv_active, inverter_state=inverter_state
    )


def isolation_kostal_display_mohm(ohm: float | None) -> float | None:
    """Convert stored Ω to the same MΩ scale shown on Kostal inverters (~65.5)."""
    if ohm is None:
        return None
    return round(ohm / 1_000_000, 1)


def isolation_measurement_expected(
    *, pv_active: bool, inverter_state: int | None
) -> bool:
    """Return True when the inverter should provide a real isolation reading."""
    return pv_active or inverter_state == INVERTER_STATE_ISOMEAS


INVERTER_STATE_GRID_CHECK: Final[int] = 3
INVERTER_STATE_START_UP: Final[int] = 4
INVERTER_STATE_FEED_IN: Final[int] = 6
INVERTER_STATE_THROTTLED: Final[int] = 7
INVERTER_STATE_EXT_SWITCH_OFF: Final[int] = 8
INVERTER_STATE_UPDATE: Final[int] = 9
INVERTER_STATE_STANDBY: Final[int] = 10
INVERTER_STATE_GRID_SYNC: Final[int] = 11
INVERTER_STATE_GRID_PRE_CHECK: Final[int] = 12
INVERTER_STATE_GRID_SWITCH_OFF: Final[int] = 13
INVERTER_STATE_OVERHEATING: Final[int] = 14
INVERTER_STATE_SHUTDOWN: Final[int] = 15
INVERTER_STATE_IMPROPER_DC_VOLTAGE: Final[int] = 16
INVERTER_STATE_ESB: Final[int] = 17
INVERTER_STATE_BATTERY_CHARGING: Final[int] = 18
INVERTER_STATE_BATTERY_DISCHARGING: Final[int] = 19
INVERTER_STATE_MAINTENANCE: Final[int] = 20

# Energy manager state constants
EM_STATE_IDLE: Final[int] = 0
EM_STATE_EMERGENCY_BATTERY_CHARGE: Final[int] = 2
EM_STATE_WINTER_MODE_STEP_1: Final[int] = 8
EM_STATE_WINTER_MODE_STEP_2: Final[int] = 16


def _safe_int_conversion(state: str) -> int | str:
    """
    Safely convert string to int with fallback.

    Args:
        state: String to convert

    Returns:
        Integer if successful, original string otherwise
    """
    try:
        return int(state)
    except (TypeError, ValueError):
        try:
            # Handle float-like strings (e.g., "6.0")
            return int(float(state))
        except (TypeError, ValueError):
            return state


def _safe_float_conversion(state: str) -> float | str:
    """
    Safely convert string to float with fallback.

    Args:
        state: String to convert

    Returns:
        Float if successful, original string otherwise
    """
    try:
        return float(state)
    except (TypeError, ValueError):
        return state


def _handle_format_error(state: str, formatter_name: str) -> None:
    """Handle formatting errors consistently with logging.

    Returns None so that numeric sensors report unknown/unavailable rather
    than propagating a non-numeric string (which triggers HA ValueError
    for energy/measurement sensors).
    """
    _LOGGER.debug("Error in %s formatter with input: %s", formatter_name, state)
    return None


class PlenticoreDataFormatter:
    """Provides method to format values of process or settings data."""

    INVERTER_STATES: Final[dict[int, str]] = {
        INVERTER_STATE_OFF: "Off",
        INVERTER_STATE_INIT: "Init",
        INVERTER_STATE_ISOMEAS: "IsoMEas",
        INVERTER_STATE_GRID_CHECK: "GridCheck",
        INVERTER_STATE_START_UP: "StartUp",
        INVERTER_STATE_FEED_IN: "FeedIn",
        INVERTER_STATE_THROTTLED: "Throttled",
        INVERTER_STATE_EXT_SWITCH_OFF: "ExtSwitchOff",
        INVERTER_STATE_UPDATE: "Update",
        INVERTER_STATE_STANDBY: "Standby",
        INVERTER_STATE_GRID_SYNC: "GridSync",
        INVERTER_STATE_GRID_PRE_CHECK: "GridPreCheck",
        INVERTER_STATE_GRID_SWITCH_OFF: "GridSwitchOff",
        INVERTER_STATE_OVERHEATING: "Overheating",
        INVERTER_STATE_SHUTDOWN: "Shutdown",
        INVERTER_STATE_IMPROPER_DC_VOLTAGE: "ImproperDcVoltage",
        INVERTER_STATE_ESB: "ESB",
        INVERTER_STATE_BATTERY_CHARGING: "BatteryCharging",
        INVERTER_STATE_BATTERY_DISCHARGING: "BatteryDischarging",
        INVERTER_STATE_MAINTENANCE: "Maintenance",
    }

    # Only the values Kostal documents for register 104. Others do occur (32 has
    # been seen on a G3), but their meaning is not published, so they are shown
    # as "Unknown EM State <value>".
    EM_STATES: Final[dict[int, str]] = {
        EM_STATE_IDLE: "Idle",
        1: "n/a",
        EM_STATE_EMERGENCY_BATTERY_CHARGE: "Emergency Battery Charge",
        4: "n/a",
        EM_STATE_WINTER_MODE_STEP_1: "Winter Mode Step 1",
        EM_STATE_WINTER_MODE_STEP_2: "Winter Mode Step 2",
    }

    @classmethod
    def get_method(cls, name: str) -> Callable[[Any], Any]:
        """Return a callable formatter of the given name."""
        return cast(Callable[[Any], Any], getattr(cls, name))

    @staticmethod
    def format_round(state: str) -> int | None:
        """Return the given state value as rounded integer."""
        try:
            value = float(state)
            if math.isnan(value) or math.isinf(value):
                return None
            return round(value)
        except (TypeError, ValueError, OverflowError):
            _handle_format_error(state, "round")
            return None

    @staticmethod
    def format_round_back(value: float) -> str:
        """Return a numeric string suitable for the inverter API.

        Preserves fractional precision when the value is not a whole number,
        so entities with native_step < 1 (e.g. 0.1, 0.01) are written correctly.
        """
        try:
            fval = float(value)
            if math.isnan(fval) or math.isinf(fval):
                return ""
            # Preserve decimals for fractional values; use integer string for whole numbers
            if fval == int(fval):
                return str(int(fval))
            return str(round(fval, 3))
        except (TypeError, ValueError, OverflowError):
            return ""

    @staticmethod
    def format_float(state: str) -> float | None:
        """Return the given state value as float rounded to three decimal places."""
        try:
            value = round(float(state), 3)
            if math.isnan(value) or math.isinf(value):
                return None
            return value
        except (TypeError, ValueError):
            _handle_format_error(state, "float")
            return None

    @staticmethod
    def format_float_back(value: float) -> str:
        """Return the given float value as string for the inverter API."""
        try:
            return str(round(float(value), 3))
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def format_energy(state: str) -> float | None:
        """Return the given state value as energy value, scaled to kWh."""
        try:
            value = round(float(state) / 1000, 1)
            if math.isnan(value) or math.isinf(value):
                return None
            if value < 0:
                # Return None instead of 0.0 to avoid a counter-reset on
                # TOTAL_INCREASING sensors. None makes the sensor unavailable
                # for one tick without touching the running total.
                return None
            return value
        except (TypeError, ValueError):
            _handle_format_error(state, "energy")
            return None

    @staticmethod
    def format_inverter_state(state: str) -> str | None:
        """Return a readable string of the inverter state."""
        value = _safe_int_conversion(state)
        if isinstance(value, str):
            return value

        # Try to get the known state, fallback to "Unknown State X" for unknown codes
        known_state = PlenticoreDataFormatter.INVERTER_STATES.get(value)
        if known_state is not None:
            return known_state
        return f"Unknown State {value}"

    @staticmethod
    def format_em_manager_state(state: str) -> str | None:
        """Return a readable state of the energy manager."""
        value = _safe_int_conversion(state)
        if isinstance(value, str):
            return value

        # Try to get the known state, fallback to "Unknown EM State X" for unknown codes
        known_state = PlenticoreDataFormatter.EM_STATES.get(value)
        if known_state is not None:
            return known_state
        return f"Unknown EM State {value}"

    @staticmethod
    def format_battery_management_mode(state: str) -> str:
        """Return readable battery management mode."""
        modes: Final[dict[int, str]] = {
            0x00: "No external battery management",
            0x01: "External management via digital I/O",
            0x02: "External management via MODBUS",
        }
        try:
            return modes.get(int(state), f"Unknown mode: {state}")
        except (TypeError, ValueError):
            return state

    @staticmethod
    def format_sensor_type(state: str) -> str:
        """Return readable sensor type."""
        sensors: Final[dict[int, str]] = {
            0x00: "SDM 630 (B+G E-Tech)",
            0x01: "B-Control EM-300 LR",
            0x02: "Reserved",
            0x03: "KOSTAL Smart Energy Meter",
            0xFF: "No sensor",
        }
        try:
            return sensors.get(int(state), f"Unknown sensor: {state}")
        except (TypeError, ValueError):
            return state

    @staticmethod
    def format_string(state: str) -> str:
        """Return the string value as-is."""
        return state

    @staticmethod
    def format_battery_type(state: str) -> str:
        battery_types: Final[dict[int, str]] = {
            0x0000: "No battery (PV-Functionality)",
            0x0002: "PIKO Battery Li",
            0x0004: "BYD",
            0x0008: "BMZ",
            0x0010: "AXIstorage Li SH",
            0x0040: "LG",
            0x0200: "Pyontech Force H",
            0x0400: "AXIstorage Li SV",
            0x1000: "Dyness Tower / TowerPro",
            0x2000: "VARTA.wall",
            0x4000: "ZYC",
        }
        try:
            value = int(state)
            return battery_types.get(value, f"Unknown battery type: {state}")
        except (TypeError, ValueError):
            return state

    @staticmethod
    def format_pssb_fuse_state(state: str) -> str:
        """Return readable PSSB fuse state."""
        fuse_states: Final[dict[int, str]] = {
            0x00: "Fuse fail",
            0x01: "Fuse ok",
            0xFF: "Unchecked",
        }
        try:
            value = int(state)
            return fuse_states.get(value, f"Unknown fuse state: {state}")
        except (TypeError, ValueError):
            return state


def normalize_hostname(value: Any, fallback: str) -> str:
    """Return the plain inverter hostname from a possibly JSON-encoded value.

    Plenticore G3 FW 3.07.03.27419 returns the hostname setting as JSON
    (``'{"Hostname":"scb-5b162a"}'``, home-assistant/core#187116); extract the
    name so the JSON does not leak into device names, entry titles and entity
    IDs. A JSON string literal is unquoted as well. Empty values fall back to
    ``fallback``.
    """
    text = str(value).strip() if value is not None else ""
    if text[:1] in ('{', '"'):
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            decoded = next(
                (v for k, v in decoded.items() if str(k).lower() == "hostname"), None
            )
        if isinstance(decoded, str):
            text = decoded.strip()
    return text or fallback


async def get_hostname_id(client: ApiClient) -> str:
    """Check for known existing hostname ids with timeout protection."""
    try:
        all_settings = await asyncio.wait_for(
            client.get_settings(), timeout=HOSTNAME_ID_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        _LOGGER.error("Timeout getting settings for hostname ID")
        raise
    except (ApiException, ClientError, TimeoutError) as err:
        _LOGGER.error("Could not get settings for hostname ID: %s", err)
        raise

    network_settings = all_settings.get("scb:network", [])
    if not network_settings:
        raise ApiException("No network settings found in API response")  # type: ignore[no-untyped-call]

    for entry in network_settings:
        if entry.id in _KNOWN_HOSTNAME_IDS:
            return entry.id

    raise ApiException("Hostname identifier not found in KNOWN_HOSTNAME_IDS")  # type: ignore[no-untyped-call]


class ModbusException(Exception):
    """Base exception for MODBUS communication errors."""

    def __init__(self, message: str, exception_code: int | None = None) -> None:
        super().__init__(message)
        self.exception_code = exception_code
        self.message = message


class ModbusIllegalFunctionError(ModbusException):
    """MODBUS illegal function exception (0x01)."""

    def __init__(self, function_code: int) -> None:
        super().__init__(
            f"Function code 0x{function_code:02X} not supported by inverter",
            0x01,
        )


class ModbusIllegalDataAddressError(ModbusException):
    """MODBUS illegal data address exception (0x02)."""

    def __init__(self) -> None:
        super().__init__("Register address not valid for this inverter model", 0x02)


class ModbusIllegalDataValueError(ModbusException):
    """MODBUS illegal data value exception (0x03)."""

    def __init__(self) -> None:
        super().__init__("Invalid value provided", 0x03)


class ModbusServerDeviceFailureError(ModbusException):
    """MODBUS server device failure exception (0x04)."""

    def __init__(self) -> None:
        super().__init__("Inverter internal error during operation", 0x04)


class ModbusServerDeviceBusyError(ModbusException):
    """MODBUS server device busy exception (0x06)."""

    def __init__(self) -> None:
        super().__init__("Inverter busy processing long command, retry later", 0x06)


class ModbusMemoryParityError(ModbusException):
    """MODBUS memory parity error exception (0x08)."""

    def __init__(self) -> None:
        super().__init__("Inverter memory consistency check failed", 0x08)


def parse_modbus_exception(api_exception: ApiException) -> ModbusException:
    """Parse an ApiException into a specific ModbusException.

    Uses specific multi-word phrases to avoid false-positive matches
    on common single words like "value" or "failure".
    """
    error_msg = str(api_exception).lower()

    if "illegal function" in error_msg:
        return ModbusIllegalFunctionError(0x01)
    if "illegal data address" in error_msg:
        return ModbusIllegalDataAddressError()
    if "illegal data value" in error_msg:
        return ModbusIllegalDataValueError()
    if "server device failure" in error_msg:
        return ModbusServerDeviceFailureError()
    if "server device busy" in error_msg:
        return ModbusServerDeviceBusyError()
    if "memory parity" in error_msg:
        return ModbusMemoryParityError()

    return ModbusException(f"MODBUS communication error: {api_exception}")


def requires_installer_service_code(data_id: str) -> bool:
    """Return True if a data ID requires installer/service code."""
    advanced_controls = (
        "ChargePower",
        "ChargeCurrent",
        "MaxChargePower",
        "MaxDischargePower",
        "TimeUntilFallback",
        "DigitalOutputs:Customer:",
        "Battery:BackupMode:Enable",
    )
    return any(control in data_id for control in advanced_controls)


def is_battery_control(data_id: str) -> bool:
    """Return True if a data ID targets battery control settings."""
    return data_id.startswith("Battery:")


# Explicit allowlist of writable setting prefixes/IDs used by this integration.
# Unknown targets are blocked by default.
_ALLOWED_WRITE_PREFIXES: Final[tuple[str, ...]] = (
    "Battery:",
    "EnergyMgmt:",
    "EnergyManagement:",
    "ActivePower:",
    "ReactivePower:",
    "DigitalOut",
    "DigitalOutputs:Customer:",
    "Generator:",
    "Inverter:",
    "POfF:",
    "POfU:",
    "LvrtHvrt:",
    "Pave:",
)

_ALLOWED_WRITE_IDS: Final[frozenset[str]] = frozenset(
    {
        SettingId.SHADOW_MGMT_ENABLE,
        SettingId.BATTERY_MIN_SOC,
        SettingId.BATTERY_MIN_SOC_REL,
        SettingId.BATTERY_MIN_HOME_CONSUMPTION,
        SettingId.BATTERY_MIN_HOME_CONSUMPTION_LEGACY,
        "Battery:BackupMode:Enable",
        "Battery:SmartBatteryControl:Enable",
        "Battery:Strategy",
    }
)

# High-impact controls require explicit temporary arming.
_ARM_REQUIRED_PREFIXES: Final[tuple[str, ...]] = (
    "DigitalOutputs:Customer:",
)

_ARM_REQUIRED_IDS: Final[frozenset[str]] = frozenset(
    {
        "Battery:BackupMode:Enable",
        "Battery:ExternControl:AcPowerAbs",
        "Battery:ChargePowerAcAbsolute",
        "Battery:ChargePowerDcAbs",
        "Battery:ChargePower",
        "Battery:ChargeCurrent",
        "Battery:MaxChargePowerG3",
        "Battery:MaxDischargePowerG3",
        "Battery:Limit:Charge_P",
        "Battery:Limit:Discharge_P",
        "Battery:Limit:FallbackCharge_P",
        "Battery:Limit:FallbackDischarge_P",
        "Battery:Limit:FallbackTime",
    }
)
_ARM_REQUIRED_FRAGMENTS: Final[tuple[str, ...]] = (
    "Battery:ChargePower",
    "Battery:ChargeCurrent",
    "Battery:ExternControl",
)

# Battery charge/discharge control is intentionally MODBUS-only in this
# integration. These REST IDs are kept out of write paths to avoid false
# "accepted" writes that do not reliably change inverter behavior.
_REST_MODBUS_ONLY_IDS: Final[frozenset[str]] = frozenset(
    {
        "Battery:ExternControl:AcPowerAbs",
        "Battery:ChargePowerAcAbsolute",
        "Battery:ChargeCurrentDcRel",
        "Battery:ChargePowerAcRel",
        "Battery:ChargeCurrentDcAbs",
        "Battery:ChargePowerDcAbs",
        "Battery:ChargePowerDcRel",
    }
)


def is_allowed_write_target(module_id: str, data_id: str) -> bool:
    """Return True if this module/data_id is allowed for writes."""
    if module_id != ModuleId.DEVICES_LOCAL:
        return False
    if not is_rest_write_supported_target(data_id):
        return False
    if data_id in _ALLOWED_WRITE_IDS:
        return True
    return any(data_id.startswith(prefix) for prefix in _ALLOWED_WRITE_PREFIXES)


def is_rest_write_supported_target(data_id: str) -> bool:
    """Return False for settings intentionally kept Modbus-only."""
    return data_id not in _REST_MODBUS_ONLY_IDS


def requires_advanced_write_arm(data_id: str) -> bool:
    """Return True if writing this data_id requires temporary arming."""
    if data_id in _ARM_REQUIRED_IDS:
        return True
    if any(fragment in data_id for fragment in _ARM_REQUIRED_FRAGMENTS):
        return True
    return any(data_id.startswith(prefix) for prefix in _ARM_REQUIRED_PREFIXES)


def validate_cross_field_write_rules(
    data_id: str,
    new_value: str,
    current_module_values: dict[str, str] | None = None,
) -> str | None:
    """Validate cross-field write rules and return error message if invalid."""
    try:
        if data_id.endswith("OnPowerThreshold"):
            off_key = data_id.replace("OnPowerThreshold", "OffPowerThreshold")
            if current_module_values and off_key in current_module_values:
                off_value = float(current_module_values[off_key])
                on_value = float(new_value)
                if on_value <= off_value:
                    return (
                        f"{data_id} must be greater than {off_key} "
                        f"(got on={on_value}, off={off_value})"
                    )
        elif data_id.endswith("OffPowerThreshold"):
            on_key = data_id.replace("OffPowerThreshold", "OnPowerThreshold")
            if current_module_values and on_key in current_module_values:
                on_value = float(current_module_values[on_key])
                off_value = float(new_value)
                if off_value >= on_value:
                    return (
                        f"{data_id} must be lower than {on_key} "
                        f"(got off={off_value}, on={on_value})"
                    )
    except (TypeError, ValueError):
        # If value cannot be parsed as float, let lower-level validation handle it.
        return None
    return None


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    """Raise unless ``context`` belongs to an administrator or to no user.

    Mirrors Home Assistant's admin-service guard: calls without a user
    (automations, scripts, internal callers) pass, a non-admin user raises
    ``Unauthorized``. A confirmation code proves intent, not authority.
    """
    user_id = context.user_id if context is not None else None
    if not user_id:
        return
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        raise UnknownUser(context=context, user_id=user_id)
    if not user.is_admin:
        raise Unauthorized(context=context)


def ensure_installer_access(
    entry: Any,
    requires_installer: bool,
    module_id: str,
    data_id: str,
    operation: str,
    log_level: str = "warning",
    hass: HomeAssistant | None = None,
) -> bool:
    """Return True if installer access is available or not required."""
    if not requires_installer:
        return True

    # Mirror __init__.async_setup_entry: only the persisted flag counts.
    # A bare service code without an installer-grade role must NOT grant
    # writes — the config flow already vetted that combination.
    installer_access = bool(entry.data.get(CONF_INSTALLER_ACCESS, False))
    if not installer_access:
        log_fn = getattr(_LOGGER, log_level, _LOGGER.warning)
        log_fn(
            "Installer service code required for %s on %s/%s",
            operation,
            module_id,
            data_id,
        )
        if hass is not None:
            create_installer_required_issue(hass, entry_id=getattr(entry, "entry_id", ""))
        return False

    if hass is not None:
        clear_issue(hass, "installer_required", entry_id=getattr(entry, "entry_id", ""))
    return True


def device_configuration_url(host: str) -> str | None:
    """Return the inverter's web UI URL for the device registry, or None.

    An IPv6 address needs brackets in a URL (``http://[2001:db8::5]``); the
    plain ``f"http://{host}"`` is rejected by the device registry, and then
    every entity of the entry fails to be added. A host yarl cannot build a
    URL from is left without a link instead.
    """
    try:
        return str(URL.build(scheme="http", host=str(host).strip()))
    except (TypeError, ValueError):
        return None
