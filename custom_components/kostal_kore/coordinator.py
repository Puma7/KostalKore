"""Code to handle the Plenticore API."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections import defaultdict, deque
from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

from aiohttp.client_exceptions import ClientError
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .communication import CommunicationState
from .const import ADVANCED_WRITE_ARM_TTL_SECONDS, CONF_SERVICE_CODE, DOMAIN
from .helper import (
    ModbusException,  # noqa: F401
    ModbusIllegalDataAddressError,
    ModbusIllegalDataValueError,
    ModbusMemoryParityError,  # noqa: F401
    ModbusServerDeviceBusyError,
    ModbusServerDeviceFailureError,  # noqa: F401
    device_configuration_url,
    firmware_at_least,
    get_hostname_id,
    is_allowed_write_target,
    is_rest_write_supported_target,
    normalize_hostname,
    parse_firmware_version,
    parse_modbus_exception,
    requires_advanced_write_arm,
    validate_cross_field_write_rules,
)
from .pykoplenti import (
    ApiClient,
    ApiException,
    AuthenticationException,
    EventData,
    ExtendedApiClient,
)
from .repairs import (
    clear_issue,
    create_api_unreachable_issue,
    create_inverter_busy_issue,
)

_LOGGER = logging.getLogger(__name__)

EVENT_HISTORY_MAX: int = 50
EVENT_DEDUP_COOLDOWN_SECONDS: int = 300
EVENT_UPDATE_INTERVAL_SECONDS: int = 30
SETUP_FETCH_TIMEOUT_SECONDS: float = 45.0
SETUP_PREWARM_TIMEOUT_SECONDS: float = 30.0
# NEU: Obergrenze für gecachte Stale-Daten. Nach Ablauf werfen Koordinatoren
# UpdateFailed, damit HA-Entities korrekt "Unavailable" werden statt veraltete
# Werte als "available" anzuzeigen (z. B. bei stundenlangem Inverter-Ausfall).
STALE_DATA_MAX_AGE_SECONDS: float = 300.0
# Select entities represent ACTIVE controller state (battery mode, fallback
# behaviour, …) which can change autonomously between polls. A long stale
# window would silently show ghost state after a real mode switch, so the
# cache only bridges short transient 503 bursts (≈ 2 poll cycles at the
# default 30 s select interval) and otherwise lets entities go unavailable.
SELECT_STALE_DATA_MAX_AGE_SECONDS: float = 60.0
DEFAULT_AVAILABLE_MODULES: Final[list[str]] = [
    "devices:local",
    "scb:statistic:EnergyFlow",
    "scb:event",
    "scb:system",
    "scb:network",
]

# Type variables for generic classes
T = TypeVar("T")



# Type alias for config entry with runtime data
# Forward reference: Plenticore class is defined below
if TYPE_CHECKING:  # pragma: no cover
    PlenticoreConfigEntry = ConfigEntry["Plenticore"]
else:
    PlenticoreConfigEntry = ConfigEntry


def _setting_values_equal(expected: str, actual: str) -> bool:
    """Numeric readback must be finite; textual settings must match exactly."""
    try:
        wanted, observed = float(expected), float(actual)
    except (TypeError, ValueError):
        return expected == actual
    return math.isfinite(wanted) and math.isfinite(observed) and abs(wanted - observed) <= 1e-3


def _process_value_text(value: Any) -> str:
    """Preserve textual device states but never renew unusable feedback."""
    text = str(value)
    if value is None or text.strip().casefold() in {"", "none", "null"}:
        raise ValueError("Missing process value")
    try:
        numeric = float(text)
    except ValueError:
        return text
    if not math.isfinite(numeric):
        raise ValueError("Non-finite process value")
    return text


class Plenticore:
    """Manages the Plenticore API."""

    # Class-level defaults: set once the inverter rejects the stored
    # credentials; a reload after reauth starts with a fresh instance.
    _credentials_rejected: bool = False
    _credential_check_lock: asyncio.Lock | None = None

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Create a new plenticore manager instance."""
        self.hass = hass
        self.config_entry = config_entry
        self.rest_communication = CommunicationState()
        self._rest_poll_health: dict[str, bool | None] = {}
        self._rest_coordinators: list[PlenticoreUpdateCoordinator[Any]] = []
        self._rest_setup_complete = False
        self._communication_store = Store[dict[str, Any]](
            hass, 1, f"kostal_kore_rest_communication_{config_entry.entry_id}",
        )
        self._request_scheduler: Any = None

        self._client: ApiClient | None = None
        self._shutdown_remove_listener: CALLBACK_TYPE | None = None

        self.device_info = DeviceInfo(
            configuration_url=device_configuration_url(self.host),
            identifiers={(DOMAIN, self._get_persistent_device_id())},
            manufacturer="Kostal",
            name="Kostal Plenticore",
            model="Unknown",
            sw_version="Unknown",
        )
        self.available_modules: list[str] = list(DEFAULT_AVAILABLE_MODULES)
        self._settings_cache: Mapping[str, Any] | None = None
        self._settings_cache_ts: float = 0.0
        self._process_data_cache: Mapping[str, Any] | None = None
        self._process_data_cache_ts: float = 0.0
        self._advanced_write_armed_until: float = 0.0

    @property
    def host(self) -> str:
        """Return the host of the Plenticore inverter."""
        return cast(str, self.config_entry.data[CONF_HOST])

    async def async_report_rest_communication(self, healthy: bool | None, *, source: str = "process") -> None:
        """Recover only once every active REST polling channel is healthy."""
        if healthy is None:
            if source not in self._rest_poll_health:
                return
            self._rest_poll_health.pop(source)
        else:
            self._rest_poll_health[source] = healthy
        await self._async_publish_rest_health()

    def register_rest_coordinator(self, coordinator: PlenticoreUpdateCoordinator[Any]) -> None:
        """Reserve an untested channel before its entities can start polling."""
        if not hasattr(self, "_rest_coordinators"):
            self._rest_coordinators = []
        self._rest_coordinators.append(coordinator)
        self._rest_poll_health[coordinator.rest_communication_source] = None

    async def async_finish_rest_setup(self) -> None:
        """HA has awaited all platform entity additions, including disabled ones."""
        for coordinator in self._rest_coordinators:
            coordinator.finish_rest_subscription_setup()
            await coordinator._release_rest_health()
        self._rest_setup_complete = True
        await self._async_publish_rest_health()

    async def _async_publish_rest_health(self) -> None:
        healthy = not any(value is False for value in self._rest_poll_health.values())
        if healthy and (
            any(value is None for value in self._rest_poll_health.values())
            or not getattr(self, "_rest_setup_complete", True)
            or self.hass.is_stopping
        ):
            return
        health = self.rest_communication
        if not health.observe([] if healthy else ["rest"], dt_util.now()):
            return
        persistent_notification.async_create(
            self.hass, health.message(), title="Kostal KORE: REST-Kommunikation",
            notification_id=f"kostal_kore_{self.config_entry.entry_id}_rest_communication",
        )
        try:
            await self._communication_store.async_save(health.snapshot())
        except Exception:
            _LOGGER.exception("Cannot persist REST communication incident history")

    @property
    def client(self) -> ApiClient:
        """Return the Plenticore API client."""
        return cast(ApiClient, self._client)

    def raise_if_credentials_rejected(self) -> None:
        """Stop polling once the inverter has rejected the stored credentials.

        Every further request would only repeat a failed login (each one counts
        towards the inverter's lockout), so coordinators call this before they
        poll.
        """
        if self._credentials_rejected:
            raise ConfigEntryAuthFailed(
                f"Inverter {self.host} rejected the stored credentials"
            )

    async def async_raise_if_credentials_rejected(
        self, err: AuthenticationException
    ) -> None:
        """Raise ConfigEntryAuthFailed if ``err`` means the password is wrong.

        pykoplenti raises ``AuthenticationException`` for every HTTP 400, also
        for a bad data request, and its automatic re-login turns a rejected
        password into the same exception. A login with a separate client
        tells the two apart without touching the polling client's session.
        """
        if self._credential_check_lock is None:
            self._credential_check_lock = asyncio.Lock()
        async with self._credential_check_lock:
            if not self._credentials_rejected:
                self._credentials_rejected = await self._async_login_rejected()
        if self._credentials_rejected:
            _LOGGER.error(
                "Inverter %s rejected the stored credentials; "
                "re-authentication is required",
                self.host,
            )
            raise ConfigEntryAuthFailed(
                f"Inverter {self.host} rejected the stored credentials"
            ) from err

    async def _async_login_rejected(self) -> bool:
        """Return True if a fresh login with the stored credentials fails."""
        session = (
            self._client.websession
            if self._client is not None
            else async_get_clientsession(self.hass)
        )
        try:
            async with ApiClient(session, host=self.host) as probe:
                await asyncio.wait_for(
                    probe.login(
                        self.config_entry.data[CONF_PASSWORD],
                        service_code=self.config_entry.data.get(CONF_SERVICE_CODE),
                    ),
                    timeout=15.0,
                )
        except AuthenticationException:
            return True
        except Exception as err:  # noqa: BLE001 - inconclusive, keep polling
            _LOGGER.debug("Credential check for %s was inconclusive: %s", self.host, err)
        return False

    def arm_advanced_writes(
        self, ttl_seconds: int = ADVANCED_WRITE_ARM_TTL_SECONDS
    ) -> None:
        """Arm high-impact writes for a short time window."""
        ttl = max(10, int(ttl_seconds))
        self._advanced_write_armed_until = time.monotonic() + ttl

    def disarm_advanced_writes(self) -> None:
        """Immediately disable high-impact writes."""
        self._advanced_write_armed_until = 0.0

    @property
    def is_advanced_write_armed(self) -> bool:
        """Return whether high-impact writes are currently armed."""
        return time.monotonic() < self._advanced_write_armed_until

    @property
    def advanced_write_arm_seconds_left(self) -> int:
        """Return remaining arm window in seconds."""
        return max(0, int(self._advanced_write_armed_until - time.monotonic()))

    async def async_get_settings_cached(
        self, ttl_seconds: float = 120.0
    ) -> Mapping[str, Any]:
        """Return cached settings metadata with short TTL."""
        if self._client is None:
            return {}
        now = time.monotonic()
        if self._settings_cache is not None and (now - self._settings_cache_ts) < ttl_seconds:
            return self._settings_cache
        data = cast(Mapping[str, Any], await self._client.get_settings())
        self._settings_cache = data
        self._settings_cache_ts = now
        return data

    async def async_get_process_data_cached(
        self, ttl_seconds: float = 60.0
    ) -> Mapping[str, Any]:
        """Return cached process-data-id map with short TTL."""
        if self._client is None:
            return {}
        now = time.monotonic()
        if self._process_data_cache is not None and (now - self._process_data_cache_ts) < ttl_seconds:
            return self._process_data_cache
        data = cast(Mapping[str, Any], await self._client.get_process_data())
        self._process_data_cache = data
        self._process_data_cache_ts = now
        return data

    def invalidate_capability_cache(self) -> None:
        """Clear cached process/settings capability maps."""
        self._settings_cache = None
        self._settings_cache_ts = 0.0
        self._process_data_cache = None
        self._process_data_cache_ts = 0.0

    async def async_setup(self) -> bool:
        """Set up Plenticore API client."""
        try:
            self.rest_communication = CommunicationState(await self._communication_store.async_load())
        except Exception:
            _LOGGER.exception("Cannot load REST communication incident history")
        session = async_get_clientsession(self.hass)
        if self._request_scheduler is not None:
            from .scheduled_session import ScheduledSession
            session = ScheduledSession(session, self._request_scheduler)  # type: ignore[assignment]
        self._client = ExtendedApiClient(session, host=self.host)  # pyright: ignore[reportArgumentType]

        try:
            await asyncio.wait_for(
                self._client.login(
                    self.config_entry.data[CONF_PASSWORD],
                    service_code=self.config_entry.data.get(CONF_SERVICE_CODE),
                ),
                timeout=15.0,
            )
        except asyncio.TimeoutError as timeout_err:  # GEÄNDERT: named for chain
            _LOGGER.error("Login to %s timed out after 15s", self.host)
            create_api_unreachable_issue(self.hass, entry_id=self.config_entry.entry_id)
            raise ConfigEntryNotReady("Login timed out") from timeout_err  # GEÄNDERT
        except AuthenticationException as err:
            # Retrying cannot help: HA marks the entry SETUP_ERROR and starts
            # the reauth flow, which asks for the new password.
            _LOGGER.error(
                "Inverter %s rejected the stored credentials: %s", self.host, err
            )
            # Older versions raised a repair issue instead; the reauth
            # flow supersedes it.
            clear_issue(self.hass, "auth_failed")  # legacy unscoped ID
            clear_issue(self.hass, "auth_failed", entry_id=self.config_entry.entry_id)
            raise ConfigEntryAuthFailed(
                f"Inverter {self.host} rejected the stored credentials"
            ) from err
        except (ClientError, TimeoutError) as err:
            _LOGGER.error("Error connecting to %s", self.host)
            create_api_unreachable_issue(self.hass, entry_id=self.config_entry.entry_id)
            raise ConfigEntryNotReady from err
        except ApiException as err:
            modbus_err = parse_modbus_exception(err)
            _LOGGER.error("API error during login to %s: %s", self.host, modbus_err.message)
            create_api_unreachable_issue(self.hass, entry_id=self.config_entry.entry_id)
            raise ConfigEntryNotReady from err

        _LOGGER.debug("Log-in successfully to %s", self.host)

        self._shutdown_remove_listener = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_shutdown
        )

        # Concurrently fetch modules and device metadata for better performance
        try:
            modules_task = self._fetch_modules()
            metadata_task = self._fetch_device_metadata()

            # Run both operations concurrently
            modules_result, metadata_result = await asyncio.gather(
                asyncio.wait_for(modules_task, timeout=SETUP_FETCH_TIMEOUT_SECONDS),
                asyncio.wait_for(metadata_task, timeout=SETUP_FETCH_TIMEOUT_SECONDS),
                return_exceptions=True,
            )

            # Handle results
            if isinstance(modules_result, asyncio.TimeoutError):
                self.available_modules = list(DEFAULT_AVAILABLE_MODULES)
                _LOGGER.warning(
                    "Module discovery timed out after %.1fs, continuing with defaults",
                    SETUP_FETCH_TIMEOUT_SECONDS,
                )
            elif isinstance(modules_result, Exception):
                raise modules_result
            if isinstance(metadata_result, asyncio.TimeoutError):
                self._set_default_device_info()
                _LOGGER.warning(
                    "Device metadata fetch timed out after %.1fs, continuing with defaults",
                    SETUP_FETCH_TIMEOUT_SECONDS,
                )
            elif isinstance(metadata_result, Exception):
                raise metadata_result

            # Prime capability caches once to reduce duplicate startup probes
            # across sensor/number/select platforms.
            prewarm_results = await asyncio.gather(
                asyncio.wait_for(
                    self.async_get_process_data_cached(ttl_seconds=0.0),
                    timeout=SETUP_PREWARM_TIMEOUT_SECONDS,
                ),
                asyncio.wait_for(
                    self.async_get_settings_cached(ttl_seconds=0.0),
                    timeout=SETUP_PREWARM_TIMEOUT_SECONDS,
                ),
                return_exceptions=True,
            )
            for prewarm_result in prewarm_results:
                if isinstance(prewarm_result, Exception):
                    await _async_raise_on_auth_failure(self, prewarm_result)
                    _LOGGER.debug(
                        "Capability cache prewarm failed (non-fatal): %s",
                        prewarm_result,
                    )

            return True

        except (ApiException, KeyError, ValueError) as err:
            if isinstance(err, ApiException):
                modbus_err = parse_modbus_exception(err)
                _LOGGER.error("Could not get device metadata: %s", modbus_err.message)
            else:
                _LOGGER.error("Error processing device metadata: %s", err)
            return False

    def _get_persistent_device_id(self) -> str:
        """Return a stable device identifier from the device registry.

        Looks up the existing device for this config entry in the HA device
        registry and returns the identifier stored there.  This ensures that
        even when the metadata API call times out, entities are still mapped
        to the *same* device (with the real serial number) that was created
        on the first successful boot.

        Falls back to ``self.host`` only when no device has ever been
        registered (brand-new installation).
        """
        try:
            registry = dr.async_get(self.hass)
            for device in dr.async_entries_for_config_entry(
                registry, self.config_entry.entry_id
            ):
                for domain, identifier in device.identifiers:
                    if domain == DOMAIN and identifier != "unknown":
                        return identifier
        except Exception:  # noqa: BLE001 – defensive; never block setup
            pass
        return self.host

    def _set_default_device_info(self) -> None:
        """Set conservative fallback device metadata.

        Re-uses the identifier stored in the device registry so that HA
        keeps mapping entities to the existing device even when the metadata
        fetch times out.
        """
        device_id = self._get_persistent_device_id()
        self.device_info = DeviceInfo(
            configuration_url=device_configuration_url(self.host),
            identifiers={(DOMAIN, device_id)},
            manufacturer="Kostal",
            model="Unknown",
            name=self.host,
        )

    async def _fetch_modules(self) -> None:
        """Fetch available modules concurrently."""
        if self._client is None:
            return
        try:
            modules = await self._client.get_modules()
            self.available_modules = [m.id for m in modules]
            _LOGGER.debug("Available modules: %s", self.available_modules)
        except (ApiException, ClientError, TimeoutError) as err:
            await _async_raise_on_auth_failure(self, err)
            _LOGGER.warning("Could not get available modules: %s. Using default assumption.", err)
            # Fallback to defaults if modules can't be fetched (older firmware?)
            self.available_modules = list(DEFAULT_AVAILABLE_MODULES)

    async def _fetch_device_metadata(self) -> None:
        """Fetch device metadata concurrently."""
        if self._client is None:
            return
        try:
            hostname_id = await get_hostname_id(self._client)
            settings = await self._client.get_setting_values(
                {
                    "devices:local": [
                        "Properties:SerialNo",
                        "Branding:ProductName1",
                        "Branding:ProductName2",
                        "Properties:VersionIOC",
                        "Properties:VersionMC",
                    ],
                    "scb:network": [hostname_id],
                }
            )
        except (ApiException, ClientError, TimeoutError, asyncio.TimeoutError, KeyError) as err:
            await _async_raise_on_auth_failure(self, err)
            _LOGGER.error("Could not fetch device metadata: %s", err)
            # Set default device info to prevent setup failure
            self._set_default_device_info()
            return

        # Safe dictionary access with defaults
        device_local = settings.get("devices:local", {})
        prod1 = device_local.get("Branding:ProductName1", "Unknown")
        prod2 = device_local.get("Branding:ProductName2", "")
        serial_no = device_local.get("Properties:SerialNo", "unknown")
        version_ioc = device_local.get("Properties:VersionIOC", "unknown")
        version_mc = device_local.get("Properties:VersionMC", "unknown")

        # Heads-up: native Smart AC Charge is default-on since FW 3.05. If KORE's
        # Modbus battery control runs alongside it, the two can fight over the
        # battery. We only log here; coexistence handling is tracked separately.
        firmware_version = parse_firmware_version(version_mc)
        if firmware_at_least(firmware_version, 3, 5):
            _LOGGER.debug(
                "Inverter firmware %s (>= 3.05): native battery control "
                "(Smart AC Charge) is default-on; ensure it does not conflict "
                "with KORE's Modbus battery control.",
                version_mc,
            )

        network_settings = settings.get("scb:network", {})
        hostname = normalize_hostname(network_settings.get(hostname_id), self.host)

        self.device_info = DeviceInfo(
            configuration_url=device_configuration_url(self.host),
            identifiers={(DOMAIN, serial_no)},
            manufacturer="Kostal",
            model=f"{prod1} {prod2}".strip() or "Unknown",
            name=hostname,
            sw_version=(
                f"IOC: {version_ioc} MC: {version_mc}"
            ),
        )

    async def _async_shutdown(self, event: Any) -> None:
        """Call from Homeassistant shutdown event."""
        # unset remove listener otherwise calling it would raise an exception
        self._shutdown_remove_listener = None
        await self.async_unload()

    async def async_unload(self) -> None:
        """Unload the Plenticore API client."""
        self._rest_setup_complete = False
        for coordinator in getattr(self, "_rest_coordinators", ()):
            await coordinator.async_shutdown()
        remove_listener = self._shutdown_remove_listener
        self._shutdown_remove_listener = None
        if remove_listener:
            remove_listener()

        # CHANGELOG (Codex, 2026-02-05):
        # Fix review finding #3 by removing the fragile hass.state string check.
        # If this unload call originates from HA shutdown, _async_shutdown()
        # already cleared the listener before calling async_unload(), so
        # remove_listener is None and logout is skipped.
        try:
            if self._client and remove_listener is not None:
                await asyncio.wait_for(
                    self._client.logout(),  # type: ignore[no-untyped-call]
                    timeout=5.0  # Add timeout to prevent hanging
                )
                _LOGGER.debug("Logged out from %s", self.host)
            else:
                _LOGGER.debug("Skipping logout during shutdown")
        except (ApiException, ClientError, TimeoutError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Error during logout from %s: %s", self.host, err)
        finally:
            self._client = None


def _raise_if_credentials_rejected(plenticore: Plenticore) -> None:
    """Raise ConfigEntryAuthFailed before polling with rejected credentials."""
    check = getattr(plenticore, "raise_if_credentials_rejected", None)
    if callable(check):
        check()


async def _async_raise_on_auth_failure(plenticore: Plenticore, err: Exception) -> None:
    """Turn a rejected re-login during polling into ConfigEntryAuthFailed."""
    if isinstance(err, AuthenticationException):
        await plenticore.async_raise_if_credentials_rejected(err)


class DataUpdateCoordinatorMixin:
    """Base implementation for read and write data."""

    _plenticore: Plenticore
    name: str

    async def async_read_data(
        self, module_id: str, data_id: str
    ) -> Mapping[str, Mapping[str, str]] | None:
        """Read data from Plenticore."""
        if (client := self._plenticore.client) is None:
            return None
        try:
            _raise_if_credentials_rejected(self._plenticore)
        except ConfigEntryAuthFailed as err:
            _LOGGER.debug("Not reading %s:%s: %s", module_id, data_id, err)
            return None

        try:
            data = await client.get_setting_values({module_id: [data_id]})
            # CHANGELOG (Codex, 2026-02-05):
            # Auto-clear transient inverter_busy issue on successful recovery.
            if (hass := getattr(self._plenticore, "hass", None)) is not None:
                clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)
            return data
        except (ApiException, ClientError, TimeoutError) as err:
            # Parse into specific MODBUS exceptions for better error handling
            error_msg = str(err)

            # Handle 404 errors (module/setting not found) gracefully
            if "module or setting not found" in error_msg.lower() or "[404]" in error_msg:
                 _LOGGER.warning(
                     "Setting %s:%s not found on this inverter (404), skipping",
                     module_id,
                     data_id,
                 )
                 return None

            # Handle 503 errors (internal communication error)
            if "internal communication error" in error_msg.lower() or "[503]" in error_msg:
                 create_inverter_busy_issue(self._plenticore.hass, entry_id=self._plenticore.config_entry.entry_id)
                 _LOGGER.warning("Inverter internal communication error (503) reading %s:%s - retrying later", module_id, data_id)
                 return None

            if isinstance(err, ApiException):
                modbus_err = parse_modbus_exception(err)
                _LOGGER.error("MODBUS error reading %s:%s - %s", module_id, data_id, modbus_err.message)
            elif "Unknown API response [500]" in error_msg:
                # Downgrade 500 errors to warning as they often indicate unsupported features
                _LOGGER.warning("Inverter API returned 500 error reading %s:%s - feature likely not supported", module_id, data_id)
            elif "Missing data_id" in error_msg:
                _LOGGER.debug("Missing data_id %s in module %s", data_id, module_id)
            else:
                _LOGGER.error("Error reading %s:%s - %s", module_id, data_id, err)
            return None

    async def async_write_data(self, module_id: str, value: dict[str, str]) -> bool:
        """Write settings back to Plenticore."""
        if (client := self._plenticore.client) is None:
            return False
        _raise_if_credentials_rejected(self._plenticore)

        _LOGGER.debug(
            "Setting value for %s in module %s to %s", self.name, module_id, value
        )

        # Security: explicit write allowlist
        for data_id in value:
            if not is_rest_write_supported_target(data_id):
                raise HomeAssistantError(
                    f"REST write disabled for {data_id}. Use Modbus battery controls instead."
                )
            if not is_allowed_write_target(module_id, data_id):
                raise HomeAssistantError(
                    f"Write to unsupported target blocked: {module_id}/{data_id}"
                )

        # Security: temporary arming for high-impact controls
        strict_verify = any(requires_advanced_write_arm(data_id) for data_id in value)
        if strict_verify:
            if not self._plenticore.is_advanced_write_armed:
                raise HomeAssistantError(
                    "High-impact control is locked. Arm advanced writes first."
                )

        get_setting_values = getattr(client, "get_setting_values", None)
        supports_readback = callable(get_setting_values)
        if strict_verify and not supports_readback:
            raise HomeAssistantError(
                "High-impact write requires readback verification, but API readback is unavailable."
            )

        # Pre-read for cross-field validation and change baseline.
        current_module_values: dict[str, str] = {}
        read_ids = set(value.keys())
        for data_id in value:
            if data_id.endswith("OnPowerThreshold"):
                read_ids.add(data_id.replace("OnPowerThreshold", "OffPowerThreshold"))
            elif data_id.endswith("OffPowerThreshold"):
                read_ids.add(data_id.replace("OffPowerThreshold", "OnPowerThreshold"))

        if get_setting_values is not None and supports_readback:
            try:
                current_response = await get_setting_values({module_id: list(read_ids)})
                current_module_values = dict(current_response.get(module_id, {}))
            except Exception as pre_read_err:
                _LOGGER.debug(
                    "Pre-read before write failed for %s (%s): %s",
                    module_id,
                    list(read_ids),
                    pre_read_err,
                )

        for data_id, raw_new_value in value.items():
            cross_field_error = validate_cross_field_write_rules(
                data_id,
                str(raw_new_value),
                current_module_values,
            )
            if cross_field_error:
                raise HomeAssistantError(cross_field_error)

        try:
            await client.set_setting_values(module_id, value)
        except (ApiException, ClientError, TimeoutError) as err:
            # Parse into specific MODBUS exceptions for better error handling
            error_msg = str(err)
            if isinstance(err, ApiException):
                modbus_err = parse_modbus_exception(err)
                _LOGGER.error("MODBUS error writing %s:%s - %s", module_id, value, modbus_err.message)

                # For certain errors, we might want to retry
                if isinstance(modbus_err, ModbusServerDeviceBusyError):
                    _LOGGER.warning("Inverter busy, consider retrying operation")
                elif isinstance(modbus_err, ModbusIllegalDataValueError):
                    _LOGGER.error("Invalid value provided, check value ranges")
                elif isinstance(modbus_err, ModbusIllegalDataAddressError):
                    _LOGGER.error("Invalid register address, check inverter model compatibility")
            elif "Unknown API response [500]" in error_msg:
                _LOGGER.error("Inverter API returned 500 error when writing %s:%s - feature not supported", module_id, value)
            else:
                _LOGGER.error("Error writing %s:%s - %s", module_id, value, err)

            # Raise translated exception to ensure UI feedback
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_setting_failed",
                translation_placeholders={"error": error_msg},
            ) from err

        mismatches: list[str] = []
        if get_setting_values is not None and supports_readback:
            verify_response: dict[str, Any] | None
            try:
                verify_response = await get_setting_values({module_id: list(value.keys())})
            except (ApiException, ClientError, TimeoutError) as verify_err:
                verify_msg = str(verify_err)
                if strict_verify:
                    raise HomeAssistantError(
                        "Write verification read failed after successful write; "
                        f"setting may already be applied ({verify_msg})"
                    ) from verify_err
                _LOGGER.warning(
                    "Verification read failed after write to %s/%s: %s",
                    module_id,
                    list(value.keys()),
                    verify_msg,
                )
                verify_response = None
            except Exception as verify_err:
                if strict_verify:
                    raise HomeAssistantError(
                        "Write verification failed after successful write; "
                        f"setting may already be applied ({verify_err})"
                    ) from verify_err
                _LOGGER.warning(
                    "Unexpected verification error after write to %s/%s: %s",
                    module_id,
                    list(value.keys()),
                    verify_err,
                )
                verify_response = None

            if verify_response is not None:
                verify_values = dict(verify_response.get(module_id, {}))
                for data_id, expected in value.items():
                    if data_id not in verify_values:
                        mismatches.append(f"{data_id}: missing in readback")
                        continue
                    actual = str(verify_values[data_id])
                    expected_s = str(expected)
                    if not _setting_values_equal(expected_s, actual):
                        mismatches.append(f"{data_id}: expected {expected_s}, got {actual}")

                if mismatches and strict_verify:
                    raise HomeAssistantError(
                        "Write verification failed: " + "; ".join(mismatches)
                    )
                if mismatches and not strict_verify:
                    _LOGGER.warning(
                        "The inverter accepted a write but did not apply it to %s/%s: %s",
                        module_id,
                        list(value.keys()),
                        mismatches,
                    )

        # CHANGELOG (Codex, 2026-02-05):
        # Successful write confirms recovery from prior inverter_busy state.
        if (hass := getattr(self._plenticore, "hass", None)) is not None:
            clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)

        return True


_DataT = TypeVar("_DataT")


class PlenticoreUpdateCoordinator(DataUpdateCoordinator[_DataT]):
    """Base coordinator for Plenticore data."""

    config_entry: PlenticoreConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PlenticoreConfigEntry,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta,
        plenticore: Plenticore,
    ) -> None:
        """Create a new update coordinator for plenticore data."""
        super().__init__(
            hass=hass,
            logger=logger,
            name=name,
            update_interval=update_interval,
        )
        self.config_entry = config_entry
        # data ids to poll
        self._fetch: dict[str, list[str]] = defaultdict(list)
        self._fetch_refcount: dict[tuple[str, str], int] = defaultdict(int)
        self._plenticore = plenticore
        self._rest_health_stopped = False
        self._rest_subscription_setup_complete = False
        register = getattr(plenticore, "register_rest_coordinator", None)
        if callable(register):
            register(self)

    @property
    def rest_communication_source(self) -> str:
        """Identify the process channel independently of settings channels."""
        return "process"

    def _has_rest_demand(self) -> bool:
        return any(self._fetch.values())

    def finish_rest_subscription_setup(self) -> None:
        """Allow removal of channels with no enabled entities or forced reads."""
        self._rest_subscription_setup_complete = True

    async def _release_rest_health(self, *, force: bool = False) -> None:
        """Recheck demand after queued removals and late request completions."""
        if not force and (self._has_rest_demand() or not getattr(self, "_rest_subscription_setup_complete", False)):
            return
        report = getattr(self._plenticore, "async_report_rest_communication", None)
        if callable(report):
            await report(None, source=self.rest_communication_source)

    def _schedule_rest_health_cleanup(self) -> None:
        if not self._has_rest_demand():
            @callback
            def cleanup() -> None:
                self.hass.async_create_task(self._release_rest_health(), "kostal_rest_health_cleanup")

            self.hass.loop.call_soon(cleanup)

    async def _report_rest_result(self, healthy: bool) -> None:
        """Never resurrect a channel removed while its request was in flight."""
        stopped = getattr(self, "_rest_health_stopped", False)
        if self._has_rest_demand() and not stopped:
            self._rest_subscription_setup_complete = True
            report = getattr(self._plenticore, "async_report_rest_communication", None)
            if callable(report):
                await report(healthy, source=self.rest_communication_source)
        else:
            await self._release_rest_health(force=stopped)

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE, context: Any = None) -> CALLBACK_TYPE:
        """Reconcile context demand when HA removes an entity listener."""
        if context is not None:
            self._rest_subscription_setup_complete = True
        remove = super().async_add_listener(update_callback, context)

        @callback
        def unsubscribe() -> None:
            remove()
            self._schedule_rest_health_cleanup()

        return unsubscribe

    async def async_shutdown(self) -> None:
        """Release this source even when no further polling will occur."""
        self._rest_health_stopped = True
        try:
            await super().async_shutdown()
        finally:
            await self._release_rest_health(force=True)

    def start_fetch_data(self, module_id: str, data_id: str) -> CALLBACK_TYPE:
        """Start fetching the given data (module-id and data-id).

        Args:
            module_id: Plenticore module identifier (e.g., "devices:local")
            data_id: Data identifier within the module (e.g., "P")

        Returns:
            Callback function to cancel the scheduled refresh.
        """
        key = (module_id, data_id)
        self._rest_subscription_setup_complete = True
        self._fetch_refcount[key] += 1

        if self._fetch_refcount[key] > 1:
            _LOGGER.debug(
                "Data %s/%s already being fetched (refcount=%d), skipping duplicate registration",
                module_id, data_id, self._fetch_refcount[key],
            )
            def _stop() -> None:
                self.stop_fetch_data(module_id, data_id)
            return _stop

        self._fetch[module_id].append(data_id)
        _LOGGER.debug(
            "Coordinator %s: Registered %s/%s for fetching",
            self.name, module_id, data_id,
        )

        # Force an update of all data. Multiple refresh calls
        # are ignored by the debouncer.
        async def force_refresh(event_time: Any) -> None:
            try:
                await self.async_request_refresh()
            except Exception as err:
                _LOGGER.debug("Deferred refresh failed for %s: %s", self.name, err)

        return async_call_later(self.hass, 0.5, force_refresh)

    def stop_fetch_data(self, module_id: str, data_id: str) -> None:
        """Stop fetching the given data (module-id and data-id)."""
        key = (module_id, data_id)
        if self._fetch_refcount[key] > 0:
            self._fetch_refcount[key] -= 1
        if self._fetch_refcount[key] <= 0:
            self._fetch_refcount.pop(key, None)
            if module_id in self._fetch and data_id in self._fetch[module_id]:
                try:
                    self._fetch[module_id].remove(data_id)
                except ValueError:
                    pass
                if not self._fetch[module_id]:
                    self._fetch.pop(module_id, None)
        self._schedule_rest_health_cleanup()


class AdaptivePollingCoordinatorMixin:
    """Shared adaptive interval behavior for API coordinators."""

    update_interval: timedelta | None
    _base_update_interval: timedelta
    _max_update_interval: timedelta
    _consecutive_failures: int
    _failure_multiplier_cap: int

    def _init_adaptive_polling(
        self,
        *,
        default_base_seconds: int,
        max_interval_floor_seconds: int,
        max_interval_multiplier: int,
        failure_multiplier_cap: int,
    ) -> None:
        base_interval = self.update_interval or timedelta(seconds=default_base_seconds)
        self._base_update_interval = base_interval
        self._max_update_interval = timedelta(
            seconds=max(
                max_interval_floor_seconds,
                int(base_interval.total_seconds() * max_interval_multiplier),
            )
        )
        self._consecutive_failures = 0
        self._failure_multiplier_cap = max(1, int(failure_multiplier_cap))

    def _apply_adaptive_interval(self, multiplier: float) -> None:
        """Apply bounded adaptive interval with light jitter."""
        base_seconds = max(1.0, self._base_update_interval.total_seconds())
        next_seconds = min(
            self._max_update_interval.total_seconds(), base_seconds * multiplier
        )
        # Jitter prevents synchronized poll bursts across instances.
        next_seconds = max(1.0, next_seconds * random.uniform(0.9, 1.1))
        self.update_interval = timedelta(seconds=next_seconds)

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self.update_interval = self._base_update_interval

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        self._apply_adaptive_interval(
            1 + min(self._failure_multiplier_cap, self._consecutive_failures)
        )


# During the nightly G3 "Server device failure" (~03:10) the REST API answers
# the battery SoC with 0 for a poll or two (Puma7/KostalKore#85). A battery
# cannot drop from a real SoC to exactly 0 within one poll, so such a 0 keeps
# the last value; one that persists for longer than this is passed on.
_REST_BATTERY_MODULE: Final[str] = "devices:local:battery"
REST_SOC_MAX_CONSECUTIVE_ZERO_DROPS: Final[int] = 2


class ProcessDataUpdateCoordinator(
    AdaptivePollingCoordinatorMixin,
    PlenticoreUpdateCoordinator[Mapping[str, Mapping[str, str]]],
):
    """Implementation of PlenticoreUpdateCoordinator for process data."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_result: dict[str, dict[str, str]] = {}
        self.fresh_fields: set[tuple[str, str]] = set()
        # NEU: Zeitstempel des letzten erfolgreichen Fetches für Stale-TTL.
        self._last_success_ts: float = 0.0
        self._init_adaptive_polling(
            default_base_seconds=10,
            max_interval_floor_seconds=120,
            max_interval_multiplier=6,
            failure_multiplier_cap=3,
        )

    def _stale_cache_usable(self) -> bool:
        """Return True if the cached _last_result is still within the stale TTL."""
        if not self._last_result or self._last_success_ts <= 0.0:
            return False
        return (time.monotonic() - self._last_success_ts) < STALE_DATA_MAX_AGE_SECONDS

    async def _async_update_data(self) -> dict[str, dict[str, str]]:
        """Expose transport loss separately from availability of display cache."""
        self._communication_roundtrip_ok = False
        self.fresh_fields.clear()
        try:
            _raise_if_credentials_rejected(self._plenticore)
            result = await self._async_fetch_process_data()
        except (UpdateFailed, ConfigEntryAuthFailed):
            self.communication_stale = True
            await self._report_rest_result(False)
            raise
        requested = self._has_rest_demand() and not getattr(self, "_rest_health_stopped", False)
        self.communication_stale = requested and not self._communication_roundtrip_ok
        await self._report_rest_result(not self.communication_stale)
        return result

    def _held_soc_for_zero(self, module_id: str, values: Mapping[str, str]) -> str | None:
        """Return the last SoC to hold when the REST battery SoC reads 0 after a real one."""
        if module_id != _REST_BATTERY_MODULE or "SoC" not in values:
            return None
        last_text = self._last_result.get(module_id, {}).get("SoC")
        try:
            soc = float(values["SoC"])
            last = float(last_text) if last_text is not None else math.nan
        except ValueError:
            return None
        drops: int = getattr(self, "_soc_zero_drops", 0)
        if soc != 0 or not last > 0 or drops >= REST_SOC_MAX_CONSECUTIVE_ZERO_DROPS:
            self._soc_zero_drops = 0 if soc != 0 else drops
            return None
        self._soc_zero_drops = drops + 1
        _LOGGER.info(
            "Inverter answered battery SoC 0 %% right after %s %%; keeping the last value "
            "(read fault, e.g. the nightly inverter internal error)", last_text,
        )
        return last_text

    async def _async_fetch_process_data(self) -> dict[str, dict[str, str]]:
        client = self._plenticore.client

        fetch = {module: ids for module, ids in self._fetch.items() if ids}
        if not fetch or client is None:
            return {}

        _LOGGER.debug("Fetching %s for %s", self.name, self._fetch)

        try:
            fetched_data = await asyncio.wait_for(
                client.get_process_data_values(fetch),
                timeout=15.0
            )
            # CHANGELOG (Codex, 2026-02-05):
            # Auto-clear inverter_busy after a successful process-data roundtrip.
            if (hass := getattr(self._plenticore, "hass", None)) is not None:
                clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)
            self._record_success()
        except asyncio.TimeoutError as timeout_err:
            _LOGGER.error("Timeout fetching process data for %s", self.name)
            # GEÄNDERT: Stale-Cache nur innerhalb STALE_DATA_MAX_AGE_SECONDS nutzen.
            if self._stale_cache_usable():
                _LOGGER.warning(
                    "Timeout fetching process data for %s - using last known values",
                    self.name,
                )
                self._apply_adaptive_interval(1.5)
                return self._last_result
            self._record_failure()
            raise UpdateFailed("Timeout fetching process data") from timeout_err
        except (ApiException, ClientError, TimeoutError, KeyError) as err:
            await _async_raise_on_auth_failure(self._plenticore, err)
            # KeyError: pykoplenti's virtual PV sums raised it when the inverter
            # briefly omitted a requested value (e.g. pv1 'P' for a few seconds
            # around 03:10, home-assistant/core#183701). The bundled copy now
            # skips such a virtual value (stegm/pykoplenti#39); a KeyError is
            # still treated as transient.
            error_msg = str(err)
            # GEÄNDERT: Stale-Cache TTL-gebunden statt unbegrenzt.
            if self._stale_cache_usable():
                if "internal communication error" in error_msg.lower() or "[503]" in error_msg:
                    _LOGGER.warning(
                        "Inverter internal communication error (503) fetching process data - "
                        "using last known values"
                    )
                else:
                    _LOGGER.warning(
                        "Process data fetch failed for %s - using last known values: %s",
                        self.name,
                        error_msg,
                    )
                self._apply_adaptive_interval(1.5)
                return self._last_result
            # Bug #8 / QA-6: 503 on first fetch (empty _last_result) → retry once
            # before giving up. The inverter often returns 503 during warm-up;
            # a single 3-second pause is usually enough to recover.
            # _record_failure() is intentionally deferred to the retry-failure
            # branch so a successful retry leaves the adaptive interval untouched.
            if "internal communication error" in error_msg.lower() or "[503]" in error_msg:
                _LOGGER.warning(
                    "Inverter busy (503) on first fetch for %s – retrying once after 3s",
                    self.name,
                )
                await asyncio.sleep(3.0)
                try:
                    fetched_data = await asyncio.wait_for(
                        client.get_process_data_values(fetch),
                        timeout=15.0,
                    )
                    self._record_success()  # GEÄNDERT: only record success, not prior failure
                    if (hass := getattr(self._plenticore, "hass", None)) is not None:
                        clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)  # NEU
                    _LOGGER.info("Retry after 503 succeeded for %s", self.name)
                except Exception as retry_err:
                    self._record_failure()  # GEÄNDERT: only record failure if retry also fails
                    raise UpdateFailed(
                        f"Inverter busy/internal error: {error_msg}"
                    ) from retry_err
                # Retry succeeded – fall through to result processing below.
            else:
                self._record_failure()  # GEÄNDERT: moved here for non-503 errors
                if isinstance(err, ApiException):
                    modbus_err = parse_modbus_exception(err)
                    _LOGGER.error("Error fetching process data for %s: %s", self.name, modbus_err.message)
                elif "Unknown API response [500]" in error_msg:
                    _LOGGER.warning("Inverter API returned 500 error fetching process data for %s - feature likely not supported", self.name)
                else:
                    _LOGGER.error("Error fetching process data for %s: %s", self.name, err)
                raise UpdateFailed(f"Error communicating with API: {error_msg}") from err

        # QA-5: two separate dicts.
        #   `result`  → what we return to HA (may contain backfilled values).
        #   `fresh_result` → what we cache in `_last_result` (only freshly parsed
        #   values, never backfilled). Keeping these separate prevents a stale
        #   cascade where backfilled values are re-cached and perpetuated forever.
        result: dict[str, dict[str, str]] = {}
        fresh_result: dict[str, dict[str, str]] = {}
        partial_response = bool(set(fetch) - set(fetched_data))
        held_any = False
        for module_id in fetched_data:
            try:
                module_data = fetched_data[module_id]
                if hasattr(module_data, 'items') and callable(getattr(module_data, 'items')):
                    keys = list(module_data.keys())
                elif hasattr(module_data, '__iter__') and hasattr(module_data, '__getitem__'):
                    keys = list(module_data)
                else:
                    _LOGGER.warning("Unsupported data type for module %s: %s", module_id, type(module_data))
                    result[module_id] = {}
                    partial_response = True
                    continue
            except (AttributeError, TypeError) as err:
                _LOGGER.warning("Error inspecting module %s: %s", module_id, err)
                result[module_id] = {}
                partial_response = True
                continue

            # Bug #7: parse field-by-field instead of as one dict-comprehension.
            partial_response = partial_response or bool(set(fetch.get(module_id, ())) - set(keys))
            # Previously, a single bad ProcessData.value access wiped the entire
            # module's data and made every sensor on it "unavailable".
            result[module_id] = {}
            failed_fields: list[str] = []
            for process_data_id in keys:
                try:
                    result[module_id][process_data_id] = _process_value_text(module_data[process_data_id].value)
                except (AttributeError, TypeError, KeyError, ValueError):
                    failed_fields.append(process_data_id)
            held_soc = self._held_soc_for_zero(module_id, result[module_id])

            # Snapshot fresh fields BEFORE backfill so _last_result stays stale-free. // GEÄNDERT
            fresh_result[module_id] = dict(result[module_id])
            if held_soc is not None:
                # Held, not fresh: the cache keeps the last real SoC.
                del fresh_result[module_id]["SoC"]
                result[module_id]["SoC"] = held_soc
                held_any = True
            self.fresh_fields.update((module_id, key) for key in fresh_result[module_id])

            if failed_fields:
                partial_response = True
                last_module = self._last_result.get(module_id, {})
                restored: list[str] = []
                still_missing: list[str] = []
                for process_data_id in failed_fields:
                    last_val = last_module.get(process_data_id)
                    if last_val is not None:
                        result[module_id][process_data_id] = last_val  # backfill into result only
                        restored.append(process_data_id)
                    else:
                        still_missing.append(process_data_id)
                if restored:
                    _LOGGER.debug(
                        "Restored %d cached field(s) in module %s after parse failure: %s",
                        len(restored), module_id, ", ".join(restored),
                    )
                if still_missing:
                    _LOGGER.warning(
                        "Skipped %d field(s) in module %s (no cached value available): %s",
                        len(still_missing), module_id, ", ".join(still_missing),
                    )

        # Per-module merge — NOT wholesale replace. Otherwise:
        #   * a module that hit `continue` (unsupported type / inspect error)
        #     drops out of the cache entirely on the next successful poll,
        #     killing backfill for it forever after.
        #   * a module where every field failed parsing would replace its
        #     last-known-good values with {} ("fresh" but empty), again
        #     destroying the backfill anchor.
        # We only merge entries that actually delivered at least one fresh
        # field, so empty-fresh modules preserve their previous cache while
        # genuinely successful ones overwrite their stale fields.
        any_fresh_data = False
        for module_id, fresh_fields in fresh_result.items():
            if fresh_fields:
                self._last_result.setdefault(module_id, {}).update(fresh_fields)
                any_fresh_data = True
        if any_fresh_data:
            self._last_success_ts = time.monotonic()  # für Stale-TTL-Check
        # A held SoC still answered: the roundtrip is healthy, but the held
        # value neither refreshes the cache nor extends its TTL.
        if any_fresh_data or held_any:
            self._communication_roundtrip_ok = not partial_response
        return result


class SettingDataUpdateCoordinator(
    AdaptivePollingCoordinatorMixin,
    PlenticoreUpdateCoordinator[Mapping[str, Mapping[str, str]]],
    DataUpdateCoordinatorMixin,
):
    """Implementation of PlenticoreUpdateCoordinator for settings data."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize with last-result fallback for 503 errors."""
        super().__init__(*args, **kwargs)
        self._last_result: Mapping[str, Mapping[str, str]] = {}
        # For settings that several entities change bit by bit.
        self.read_modify_write_lock = asyncio.Lock()
        # NEU: TTL-Stempel parallel zu _last_result, damit der 503-Fallback
        # nicht beliebig alte Settings weiterserviert (Konsistenz mit
        # ProcessDataUpdateCoordinator._stale_cache_usable).
        self._last_success_ts: float = 0.0
        self._init_adaptive_polling(
            default_base_seconds=30,
            max_interval_floor_seconds=300,
            max_interval_multiplier=8,
            failure_multiplier_cap=8,
        )

    @property
    def rest_communication_source(self) -> str:
        """Keep number and switch coordinators independent of each other."""
        return f"settings:{id(self)}"

    def _has_rest_demand(self) -> bool:
        """Settings can be requested explicitly or through listener contexts."""
        return super()._has_rest_demand() or bool(tuple(self.async_contexts()))

    def _stale_cache_usable(self) -> bool:
        """Return True if cached settings are within STALE_DATA_MAX_AGE_SECONDS."""
        if not self._last_result or self._last_success_ts <= 0.0:
            return False
        return (time.monotonic() - self._last_success_ts) < STALE_DATA_MAX_AGE_SECONDS

    async def _async_update_data(self) -> Mapping[str, Mapping[str, str]]:
        """Keep last values for display, but expose failed setting reads."""
        self._communication_roundtrip_ok = False
        try:
            _raise_if_credentials_rejected(self._plenticore)
            result = await self._async_fetch_settings()
        except (UpdateFailed, ConfigEntryAuthFailed):
            self.communication_stale = True
            await self._report_rest_result(False)
            raise
        requested = self._has_rest_demand() and not getattr(self, "_rest_health_stopped", False)
        self.communication_stale = requested and not self._communication_roundtrip_ok
        await self._report_rest_result(not self.communication_stale)
        return result

    async def _async_fetch_settings(self) -> Mapping[str, Mapping[str, str]]:
        if (client := self._plenticore.client) is None:
            return {}

        fetch = defaultdict(set)

        for module_id, data_ids in self._fetch.items():
            if data_ids:
                fetch[module_id].update(data_ids)

        for module_id, data_id in self.async_contexts():
            fetch[module_id].add(data_id)

        if not fetch:
            return {}

        _LOGGER.debug("Fetching %s for %s", self.name, fetch)

        try:
            result = await asyncio.wait_for(
                client.get_setting_values(fetch),
                timeout=20.0,
            )
            self._last_result = result
            self._last_success_ts = time.monotonic()  # NEU: TTL-Stempel
            self._communication_roundtrip_ok = True
            # CHANGELOG (Codex, 2026-02-05):
            # Auto-clear inverter_busy once settings communication recovers.
            if (hass := getattr(self._plenticore, "hass", None)) is not None:
                clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)
            self._record_success()
            return result
        except (ApiException, ClientError, TimeoutError) as err:
            await _async_raise_on_auth_failure(self._plenticore, err)
            error_msg = str(err)
            # GEÄNDERT: _record_failure() NICHT mehr unbedingt aufrufen. Bei
            # erfolgreichem 503-Fallback (cached data returned) wurde der
            # Koordinator vorher fälschlich gedrosselt, was nach längeren 503-Bursts
            # zu 4+ Minuten Reaktionszeit führte, obwohl der Wechselrichter wieder
            # antwortet. Failure wird jetzt nur registriert, wenn wir wirklich
            # keine Daten liefern können.

            # Handle 503 errors (internal communication error)
            if "internal communication error" in error_msg.lower() or "[503]" in error_msg:
                 # Fallback to last known data only while within stale-TTL,
                 # otherwise the inverter could serve months-old switch states.
                 if self._stale_cache_usable():
                     _LOGGER.warning(
                         "Inverter internal communication error (503) - using last known data for settings"
                     )
                     self._apply_adaptive_interval(1.5)
                     return self._last_result

                 self._record_failure()  # nur drosseln, wenn kein Cache greift
                 create_inverter_busy_issue(self._plenticore.hass, entry_id=self._plenticore.config_entry.entry_id)
                 _LOGGER.warning(
                     "Inverter internal communication error (503) fetching settings - retrying later"
                 )
                 return {}

            # NEU: für alle anderen Fehler hier eine einzige record_failure-Stelle
            self._record_failure()

            # Handle 404 errors (missing setting) - warn but continue
            if "[404]" in error_msg or "not found" in error_msg.lower():
                 _LOGGER.warning(
                     "Some settings are not available on this device (404) - feature unsupported: %s",
                     self.name,
                 )
                 return {}

            if "Missing data_id" in error_msg:
                 _LOGGER.warning("Missing data_id during settings fetch: %s", error_msg)
                 return {}

            if isinstance(err, ApiException):
                modbus_err = parse_modbus_exception(err)
                _LOGGER.error("Error fetching setting data for %s: %s", self.name, modbus_err.message)
            elif "Unknown API response [500]" in error_msg:
                _LOGGER.warning("Inverter API returned 500 error fetching setting data for %s - feature likely not supported", self.name)
            else:
                _LOGGER.error("Error fetching setting data for %s: %s", self.name, err)
            raise UpdateFailed(f"Error communicating with API: {error_msg}") from err


class EventDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for inverter event snapshots and bounded event history."""

    config_entry: PlenticoreConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PlenticoreConfigEntry,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta,
        plenticore: Plenticore,
    ) -> None:
        try:
            super().__init__(
                hass=hass,
                logger=logger,
                config_entry=config_entry,
                name=name,
                update_interval=update_interval,
            )
        except TypeError:
            # HA < 2024.11: DataUpdateCoordinator did not yet accept config_entry
            super().__init__(
                hass=hass,
                logger=logger,
                name=name,
                update_interval=update_interval,
            )
            self.config_entry = config_entry
        self._plenticore = plenticore
        self._history: deque[dict[str, Any]] = deque(maxlen=EVENT_HISTORY_MAX)
        self._last_signature_ts: dict[str, float] = {}
        self._last_result: dict[str, Any] = {}
        # NEU: TTL-Stempel für Stale-Cache-Begrenzung im Fehlerpfad. Ohne TTL
        # konnte ein altes Event-Snapshot beliebig lange "letztes Ereignis"
        # melden, obwohl die Verbindung längst stand.
        self._last_success_ts: float = 0.0

    def _stale_cache_usable(self) -> bool:
        """Return True if cached events are within STALE_DATA_MAX_AGE_SECONDS."""
        if not self._last_result or self._last_success_ts <= 0.0:
            return False
        return (time.monotonic() - self._last_success_ts) < STALE_DATA_MAX_AGE_SECONDS

    @property
    def history(self) -> list[dict[str, Any]]:
        """Return bounded event history (newest first)."""
        return list(self._history)

    def _event_signature(self, event: EventData) -> str:
        return f"{event.code}:{event.category}:{event.is_active}"

    def _event_to_payload(self, event: EventData) -> dict[str, Any]:
        return {
            "code": int(event.code),
            "category": str(event.category),
            "is_active": bool(event.is_active),
            "description": str(event.description),
            "group": str(event.group),
            "start_time": event.start_time.isoformat(),
            "end_time": event.end_time.isoformat(),
        }

    def _append_history_if_new(self, event: EventData) -> None:
        now = time.monotonic()
        signature = self._event_signature(event)
        last_seen = self._last_signature_ts.get(signature)
        if (
            last_seen is not None
            and (now - last_seen) < EVENT_DEDUP_COOLDOWN_SECONDS
        ):
            return
        self._last_signature_ts[signature] = now
        self._history.appendleft(self._event_to_payload(event))
        # NEU: Stale-Signaturen prunen, sonst wächst _last_signature_ts über
        # Monate unbegrenzt (eine Entry pro jemals gesehener (code,category,active)-
        # Kombination). 10× Cooldown ist großzügig (jenseits davon ist der Eintrag
        # ohnehin funktionslos für die Dedup-Entscheidung).
        cutoff = now - EVENT_DEDUP_COOLDOWN_SECONDS * 10
        stale_keys = [k for k, ts in self._last_signature_ts.items() if ts < cutoff]
        for k in stale_keys:
            del self._last_signature_ts[k]

    async def _async_update_data(self) -> dict[str, Any]:
        client = self._plenticore.client
        if client is None:
            return self._last_result

        _raise_if_credentials_rejected(self._plenticore)
        try:
            events = list(await client.get_events(max_count=25))
            events.sort(key=lambda e: e.start_time, reverse=True)

            for event in events:
                self._append_history_if_new(event)

            latest = events[0] if events else None
            active_error_count = sum(
                1 for event in events if event.category.lower() == "error" and event.is_active
            )
            now_epoch = time.time()
            result: dict[str, Any]
            if latest is None:
                result = {
                    "last_event_code": None,
                    "last_event_category": None,
                    "last_event_age_s": None,
                    "active_error_events_count": 0,
                    "last_event_description": None,
                    "history_size": len(self._history),
                    "history_dropped": False,
                    "fetched_count": 0,
                }
            else:
                latest_age = max(0, int(now_epoch - latest.start_time.timestamp()))
                result = {
                    "last_event_code": int(latest.code),
                    "last_event_category": str(latest.category),
                    "last_event_age_s": latest_age,
                    "active_error_events_count": int(active_error_count),
                    "last_event_description": str(latest.description),
                    "history_size": len(self._history),
                    "history_dropped": len(self._history) >= EVENT_HISTORY_MAX,
                    "fetched_count": len(events),
                }

            self._last_result = result
            self._last_success_ts = time.monotonic()  # NEU: TTL-Stempel
            return result

        except (ApiException, ClientError, TimeoutError) as err:
            await _async_raise_on_auth_failure(self._plenticore, err)
            error_msg = str(err)
            if "internal communication error" in error_msg.lower() or "[503]" in error_msg:
                _LOGGER.debug("Event fetch busy (503), using last event snapshot")
                # Only serve cached snapshot while within stale TTL; beyond
                # that the data is too old to be a meaningful "last event".
                return self._last_result if self._stale_cache_usable() else {}
            if isinstance(err, ApiException):
                modbus_err = parse_modbus_exception(err)
                _LOGGER.debug("Event fetch failed: %s", modbus_err.message)
            else:
                _LOGGER.debug("Event fetch failed: %s", err)
            return self._last_result if self._stale_cache_usable() else {}
        except Exception as err:
            _LOGGER.debug("Event fetch failed unexpectedly: %s", err)
            return self._last_result if self._stale_cache_usable() else {}


class PlenticoreSelectUpdateCoordinator(DataUpdateCoordinator[_DataT]):
    """Base implementation of DataUpdateCoordinator for Plenticore data."""

    config_entry: PlenticoreConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PlenticoreConfigEntry,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta,
        plenticore: Plenticore,
    ) -> None:
        """Create a new update coordinator for plenticore data."""
        super().__init__(
            hass=hass,
            logger=logger,
            name=name,
            update_interval=update_interval,
        )
        self.config_entry = config_entry
        # CHANGELOG (Codex, 2026-02-05):
        # Fix review finding #1 (select fetch overwrite). Store multiple select
        # entities per module to avoid overwriting previously registered entries.
        # Map: module_id -> data_id -> list[str] (all options)
        self._fetch: dict[str, dict[str, list[str]]] = {}
        self._plenticore = plenticore

    def start_fetch_data(
        self, module_id: str, data_id: str, all_options: list[str]
    ) -> CALLBACK_TYPE:
        """Start fetching the given data (module-id and entry-id)."""
        module_fetch = self._fetch.setdefault(module_id, {})
        module_fetch[data_id] = list(all_options)

        # Force an update of all data. Multiple refresh calls
        # are ignored by the debouncer.
        async def force_refresh(event_time: Any) -> None:
            try:
                await self.async_request_refresh()
            except Exception as err:
                _LOGGER.debug("Deferred select refresh failed for %s: %s", self.name, err)

        return async_call_later(self.hass, 2, force_refresh)

    def stop_fetch_data(
        self, module_id: str, data_id: str, all_options: list[str]
    ) -> None:
        """Stop fetching the given data (module-id and entry-id)."""
        if module_id not in self._fetch:
            return
        self._fetch[module_id].pop(data_id, None)
        if not self._fetch[module_id]:
            self._fetch.pop(module_id, None)


class SelectDataUpdateCoordinator(
    PlenticoreSelectUpdateCoordinator[dict[str, dict[str, str]]],
    DataUpdateCoordinatorMixin,
):
    """Implementation of PlenticoreUpdateCoordinator for select data."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize with per-module last-result fallback for 503 bursts."""
        super().__init__(*args, **kwargs)
        # Per-module last-known-good cache. Stale-TTL is checked per module
        # so a 503 burst on one module cannot resurrect month-old options for
        # another module. We deliberately do NOT mirror the whole result —
        # only modules that actually saw a fresh batch get a timestamp.
        self._module_last_result: dict[str, dict[str, str]] = {}
        self._module_last_success_ts: dict[str, float] = {}

    def _module_stale_cache_usable(self, module_id: str) -> bool:
        """Return True if cached options for module_id are within stale-TTL.

        Uses a short SELECT-specific TTL (not the 300 s shared by other
        coordinators) because select values reflect active controller state,
        not measured quantities — silently serving multi-minute-old mode
        labels would mask real autonomous changes.
        """
        ts = self._module_last_success_ts.get(module_id, 0.0)
        if ts <= 0.0 or module_id not in self._module_last_result:
            return False
        return (time.monotonic() - ts) < SELECT_STALE_DATA_MAX_AGE_SECONDS

    async def _async_update_data(self) -> dict[str, dict[str, str]]:
        if self._plenticore.client is None:
            return {}

        _raise_if_credentials_rejected(self._plenticore)
        _LOGGER.debug("Fetching select %s for %s", self.name, self._fetch)

        # Snapshot fetch map to avoid RuntimeError when entities are added/removed
        # while an update round is iterating with await points.
        fetch_snapshot = {
            module: {
                data_id: list(options)
                for data_id, options in data_map.items()
            }
            for module, data_map in self._fetch.items()
        }
        return await self._async_get_current_option(fetch_snapshot)

    async def _async_get_current_option(
        self,
        module_id: dict[str, dict[str, list[str]]],
    ) -> dict[str, dict[str, str]]:
        """Get current option."""
        # GEÄNDERT: Statt eines HTTP-Requests pro Option (N×1) genau ein
        # Batch-Request pro Modul mit allen Options als data_ids – die
        # pykoplenti get_setting_values({module: [ids]})-Form. Reduziert die
        # API-Last von z. B. 3 Requests pro Select-Update auf 1 und vermeidet
        # 503-Bursts.
        result: dict[str, dict[str, str]] = {}
        client = self._plenticore.client
        if client is None:
            return result

        for mid, data_map in list(module_id.items()):
            module_result: dict[str, str] = {}
            # Sammle alle data_ids dieses Moduls einmalig (Set → keine Duplikate).
            options_to_query: list[str] = sorted({
                opt
                for all_options in data_map.values()
                for opt in all_options
                if opt != "None"
            })

            module_values: Mapping[str, str] = {}
            batch_failed = False
            if options_to_query:
                try:
                    batch = await client.get_setting_values({mid: options_to_query})
                    module_values = dict(batch.get(mid, {}))
                    if (hass := getattr(self._plenticore, "hass", None)) is not None:
                        clear_issue(hass, "inverter_busy", entry_id=self._plenticore.config_entry.entry_id)
                except (ApiException, ClientError, TimeoutError) as err:
                    await _async_raise_on_auth_failure(self._plenticore, err)
                    error_msg = str(err)
                    if "[404]" in error_msg or "not found" in error_msg.lower():
                        _LOGGER.warning(
                            "Select options not available on %s (404): %s",
                            mid, options_to_query,
                        )
                    elif "[503]" in error_msg or "internal communication error" in error_msg.lower():
                        _LOGGER.warning(
                            "Inverter busy (503) batch-reading select options for %s – retrying later",
                            mid,
                        )
                        batch_failed = True
                    else:
                        _LOGGER.error("Batch select read failed for %s: %s", mid, err)
                        batch_failed = True
                    module_values = {}

            # Transient batch failures (503 / network) should not flap the UI:
            # serve the previous freshly-read options for THIS module if they
            # are within stale-TTL. 404 / "options not available" is treated
            # as a permanent state and falls through to "None" defaults.
            if batch_failed and self._module_stale_cache_usable(mid):
                result[mid] = dict(self._module_last_result[mid])
                continue

            for data_id, all_options in list(data_map.items()):
                selected_option = "None"
                for all_option in all_options:
                    if all_option == "None":
                        continue
                    if module_values.get(all_option) == "1":
                        selected_option = all_option
                        break
                module_result[data_id] = selected_option

            if module_result:
                result[mid] = module_result
                # Only refresh the per-module cache on a real batch success;
                # 404 yields module_result full of "None" which we must NOT
                # cache (would mask a subsequent recovery).
                if not batch_failed and options_to_query and module_values:
                    self._module_last_result[mid] = dict(module_result)
                    self._module_last_success_ts[mid] = time.monotonic()
        return result
