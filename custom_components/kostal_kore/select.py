"""Platform for Kostal Plenticore select widgets."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

from aiohttp.client_exceptions import ClientError
from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er  # noqa: F401
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, UpdateFailed

from .const import AddConfigEntryEntitiesCallback
from .const_ids import ModuleId
from .coordinator import PlenticoreConfigEntry, SelectDataUpdateCoordinator
from .helper import parse_modbus_exception
from .naming import async_translated_adder
from .pykoplenti import ApiException

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # Coordinator serialises all API calls

# Performance and security constants
SELECT_UPDATE_INTERVAL_SECONDS: Final[int] = 30
SELECT_SETTINGS_FETCH_TIMEOUT_SECONDS: Final[float] = 15.0
UNKNOWN_API_500_RESPONSE: Final[str] = "Unknown API response [500]"
NONE_OPTION_VALUE: Final[str] = "None"


def _normalize_translation_key(key: str) -> str:
    """Normalize translation keys to a stable snake_case identifier."""
    normalized = key.replace(":", "_").replace(".", "_").replace(" ", "_")
    while "__" in normalized:
        normalized = normalized.replace("__", "_")
    return normalized.lower()


def _handle_select_error(err: Exception, operation: str) -> None:
    """
    Centralized error handling for select operations.
    
    Args:
        err: Exception that occurred
        operation: Description of the operation being performed
    """  # noqa: W293
    if isinstance(err, ApiException):
        modbus_err = parse_modbus_exception(err)
        _LOGGER.error("Could not get %s for select: %s", operation, modbus_err.message)
    elif isinstance(err, TimeoutError):
        _LOGGER.warning("Timeout during %s for select", operation)
    elif isinstance(err, (ClientError, asyncio.TimeoutError)):
        _LOGGER.error("Network error during %s for select: %s", operation, err)
    else:
        _LOGGER.error("Unexpected error during %s for select: %s", operation, err)


def _validate_select_options(
    description: PlenticoreSelectEntityDescription,
    available_settings_data: dict[str, Any],
) -> bool:
    """
    Validate that select options are available in settings data.
    
    Args:
        description: Select entity description
        available_settings_data: Available settings data from API
        
    Returns:
        True if all required options are available, False otherwise
    """  # noqa: W293
    if description.module_id not in available_settings_data:
        return False

    options = description.options or []
    needed_data_ids = {data_id for data_id in options if data_id != NONE_OPTION_VALUE}
    available_data_ids = {
        setting.id for setting in available_settings_data[description.module_id]
    }

    return needed_data_ids <= available_data_ids


async def _get_settings_data_safe(plenticore: Any, operation: str) -> dict[str, Any]:
    """
    Get settings data with timeout and error handling.
    
    Args:
        plenticore: Plenticore client instance
        operation: Description of the operation
        
    Returns:
        Settings data or empty dict if error occurs
    """  # noqa: W293
    try:
        getter = (
            plenticore.async_get_settings_cached
            if hasattr(plenticore, "async_get_settings_cached")
            else plenticore.client.get_settings
        )
        settings: dict[str, Any] = await asyncio.wait_for(
            getter(),
            timeout=SELECT_SETTINGS_FETCH_TIMEOUT_SECONDS
        )
        return settings
    except Exception as err:
        _handle_select_error(err, operation)
        return {}


@dataclass(frozen=True, kw_only=True)
class PlenticoreSelectEntityDescription(SelectEntityDescription):
    """A class that describes plenticore select entities."""

    module_id: str


SELECT_SETTINGS_DATA = [
    PlenticoreSelectEntityDescription(
        module_id=ModuleId.DEVICES_LOCAL,
        key="battery_charge",
        name="Battery Charging / Usage mode",
        options=[
            NONE_OPTION_VALUE,
            "Battery:SmartBatteryControl:Enable",
            "Battery:TimeControl:Enable",
        ],
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlenticoreConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add kostal plenticore Select widget."""
    async_add_entities = await async_translated_adder(hass, "select", async_add_entities)
    plenticore = entry.runtime_data

    # Fetch fresh settings data with timeout protection and retry
    available_settings_data = await _get_settings_data_safe(plenticore, "settings data for select")

    if not available_settings_data:
        _LOGGER.warning(
            "Initial select settings fetch failed, retrying in 1 second..."
        )
        await asyncio.sleep(1)
        available_settings_data = await _get_settings_data_safe(
            plenticore, "settings data for select (retry)"
        )
    available_settings_data = available_settings_data or {}

    from .const import CONF_MODBUS_ENABLED
    _modbus_active = entry.options.get(CONF_MODBUS_ENABLED, False)
    _select_interval = 90 if _modbus_active else SELECT_UPDATE_INTERVAL_SECONDS

    select_data_update_coordinator = SelectDataUpdateCoordinator(
        hass, entry, _LOGGER, "Settings Data", timedelta(seconds=_select_interval), plenticore
    )

    # Some select entities are safe to create even if settings data is temporarily
    # unavailable (e.g., inverter busy). This avoids them staying grey forever.
    FORCE_CREATE_KEYS = {"battery_charge"}

    entities = []
    for description in SELECT_SETTINGS_DATA:
        assert description.options is not None

        # Use centralized validation function
        if not _validate_select_options(description, available_settings_data):
            if (
                description.key in FORCE_CREATE_KEYS
                and (
                    not plenticore.available_modules
                    or description.module_id in plenticore.available_modules
                )
            ):
                _LOGGER.debug(
                    "Force creating select %s despite missing settings data",
                    description.key,
                )
            else:
                continue
        entities.append(
            PlenticoreDataSelect(
                select_data_update_coordinator,
                description,
                entry_id=entry.entry_id,
                platform_name=entry.title,
                device_info=plenticore.device_info,
            )
        )

    from .startup_trace import log_entity_batch

    log_entity_batch(
        entry_title=entry.title,
        platform="select",
        batch="rest_settings",
        entities=entities,
    )
    async_add_entities(entities)

    if entities:
        from .entity_registry_helpers import migrate_select_registry_after_add

        migrate_select_registry_after_add(hass, entry)


class PlenticoreDataSelect(
    CoordinatorEntity[SelectDataUpdateCoordinator], SelectEntity
):
    """Representation of a Plenticore Select."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SelectDataUpdateCoordinator,
        description: PlenticoreSelectEntityDescription,
        entry_id: str,
        platform_name: str,
        device_info: DeviceInfo,
    ) -> None:
        """Create a new Select Entity for Plenticore process data."""
        super().__init__(coordinator)
        self.entity_description = description
        self.entry_id = entry_id
        self.platform_name = platform_name
        self.module_id = description.module_id
        self.data_id = description.key
        self._attr_device_info = device_info
        self._attr_unique_id = f"{entry_id}_{description.module_id}_{description.key}"
        self._attr_has_entity_name = True
        name = description.name if isinstance(description.name, str) else ""
        self._english_name = name
        self._attr_translation_key = _normalize_translation_key(description.key)

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return if entity is available."""
        return (
            super().available
            and self.coordinator.data is not None
            and self.module_id in self.coordinator.data
        )

    async def async_added_to_hass(self) -> None:
        """Register this entity on the Update Coordinator."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.start_fetch_data(
                self.module_id, self.data_id, self.options
            )
        )
        # Ensure we fetch the initial state once the entity is registered.
        try:
            await self.coordinator.async_request_refresh()
        except (
            ApiException,
            ClientError,
            TimeoutError,
            asyncio.TimeoutError,
            UpdateFailed,
            RuntimeError,
        ) as err:
            _LOGGER.debug("Initial select refresh failed: %s", err)

    async def async_will_remove_from_hass(self) -> None:
        """Unregister this entity from the Update Coordinator."""
        self.coordinator.stop_fetch_data(self.module_id, self.data_id, self.options)
        await super().async_will_remove_from_hass()

    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Let HA 2026.11+ rename the entity_id in place; nothing here depends on it."""
        getattr(super(), "async_entity_id_changed", lambda _old: None)(old_entity_id)

    async def async_select_option(self, option: str) -> None:
        """Update the current selected option."""
        # CHANGELOG (Codex, 2026-02-05):
        # Fix review finding #2. Validate service-call input to ensure only
        # declared options can be written (defense-in-depth).
        if option not in self.options:
            raise ValueError(f"Invalid select option for {self.entity_id}: {option}")

        # Snapshot current state for rollback on partial failure.
        previous_option = self.current_option

        try:
            for all_option in self.options:
                if all_option != "None":
                    await self.coordinator.async_write_data(
                        self.module_id, {all_option: "0"}
                    )
            if option != "None":
                await self.coordinator.async_write_data(
                    self.module_id, {option: "1"}
                )
        except Exception:
            _LOGGER.warning(
                "Select write failed for %s, attempting rollback to '%s'",
                self.entity_id, previous_option,
            )
            try:
                if previous_option and previous_option != "None":
                    await self.coordinator.async_write_data(
                        self.module_id, {previous_option: "1"}
                    )
            except Exception as rb_err:
                _LOGGER.error(
                    "Rollback also failed for %s: %s", self.entity_id, rb_err,
                )
            raise
        # current_option reads the coordinator snapshot, which still holds the
        # old mode until the next poll (30-90 s); without a refresh the UI snaps
        # back and the change looks like it failed.
        try:
            await self.coordinator.async_request_refresh()
        except (
            ApiException,
            ClientError,
            TimeoutError,
            asyncio.TimeoutError,
            UpdateFailed,
            RuntimeError,
        ) as err:
            _LOGGER.debug("Select refresh after write failed: %s", err)
        self.async_write_ha_state()

    @property
    def current_option(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the selected entity option to represent the entity state."""
        if self.available:
            return self.coordinator.data[self.module_id].get(
                self.data_id, NONE_OPTION_VALUE
            )

        return None
