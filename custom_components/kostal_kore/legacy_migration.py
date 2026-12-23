"""Legacy config-entry migration helpers for KOSTAL KORE.

This module migrates a legacy ``kostal_plenticore`` config entry to an
existing ``kostal_kore`` entry while preserving entity IDs/history by moving
entity-registry entries to the new config entry.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_RESTORED, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import UNDEFINED

from .const import (
    CONF_ACCESS_ROLE,
    CONF_HOST,
    CONF_INSTALLER_ACCESS,
    CONF_PASSWORD,
    DOMAIN,
)

_LOGGER: Final = logging.getLogger(__name__)
LEGACY_DOMAIN: Final[str] = "kostal_plenticore"


def _preflight_devices(hass: HomeAssistant, source_entry_id: str, target_entry_id: str) -> None:
    """Reject ambiguous ownership before changing entries or either registry."""
    registry = dr.async_get(hass)
    targets = dr.async_entries_for_config_entry(registry, target_entry_id)
    for device in dr.async_entries_for_config_entry(registry, source_entry_id):
        identifiers = device.identifiers | {
            (DOMAIN, value) for domain, value in device.identifiers if domain == LEGACY_DOMAIN
        }
        matches = [target for target in targets if target.id != device.id and (
            identifiers & target.identifiers or device.connections & target.connections
        )]
        if len(matches) > 1:
            raise HomeAssistantError("Legacy device matches multiple target devices; resolve duplicates first.")


def _async_transfer_device(
    hass: HomeAssistant,
    registry: dr.DeviceRegistry,
    device: dr.DeviceEntry,
    target_entry_id: str,
    remove_source_entry_id: str | None = None,
) -> dr.DeviceEntry | None:
    """Move ownership on single-owner HA; retain shared ownership on older HA."""
    kore_ids = {(DOMAIN, value) for domain, value in device.identifiers if domain == LEGACY_DOMAIN}
    identifiers = device.identifiers | kore_ids
    # Setup may already have registered the same inverter under the target.
    # Rebind migrated entities to it before removing any legacy device; moving
    # the old device would collide with the target's identifiers/connections.
    matches = [
        target for target in dr.async_entries_for_config_entry(registry, target_entry_id)
        if target.id != device.id and (
            identifiers & target.identifiers or device.connections & target.connections
        )
    ]
    if len(matches) > 1:
        raise HomeAssistantError("Legacy device matches multiple target devices; resolve duplicates first.")
    if matches:
        target = matches[0]
        entities = er.async_get(hass)
        for entity in er.async_entries_for_device(entities, device.id, include_disabled_entities=True):
            if entity.config_entry_id == target_entry_id:
                entities.async_update_entity(entity.entity_id, device_id=target.id)
        return target
    # This attribute was introduced with the single-owner device registry.
    # Keep the version-specific keyword at this compatibility boundary.
    ownership: dict[str, Any]
    if hasattr(dr.DeviceEntry, "config_entry_id"):
        ownership = {"new_config_entry_id": target_entry_id}
    else:
        ownership = {"add_config_entry_id": target_entry_id}
        if remove_source_entry_id is not None:
            ownership["remove_config_entry_id"] = remove_source_entry_id
    if kore_ids:
        # Publish identity and ownership together. HA's registry listeners may
        # run immediately and remove entities if the device still has its old
        # owner after their config-entry binding has already been migrated.
        ownership["new_identifiers"] = identifiers
    return registry.async_update_device(device.id, **ownership)


@dataclass(slots=True)
class LegacyMigrationResult:
    """Summary for a legacy-to-kore migration run."""

    source_entry_id: str
    target_entry_id: str
    migrated_entities: int = 0
    migrated_devices: int = 0
    removed_target_duplicates: int = 0
    removed_source_entry: bool = False
    unloaded_source_entry: bool = False


@dataclass(slots=True)
class LegacyCleanupResult:
    """Summary for legacy cleanup after a prior migration."""

    source_entry_id: str
    target_entry_id: str
    removed_legacy_entities: int = 0
    detached_legacy_devices: int = 0
    removed_source_entry: bool = False


@dataclass(slots=True)
class LegacyAdoptResult:
    """Summary for safe entity-ID adoption from legacy to KORE entry."""

    source_entry_id: str
    target_entry_id: str
    dry_run: bool
    migrated_entities: int = 0
    migrated_devices: int = 0
    removed_target_duplicates: int = 0
    unloaded_source_entry: bool = False


@dataclass(slots=True, frozen=True)
class LegacyEntityPair:
    """A detected old/new duplicate entity pair for migration actions."""

    source_entry_id: str
    target_entry_id: str
    old_entity_id: str
    new_entity_id: str
    rewritten_unique_id: str


def _rewrite_unique_id(
    unique_id: str,
    source_entry_id: str,
    target_entry_id: str,
) -> str:
    """Rewrite unique_id prefix from old config entry id to new config entry id."""
    if unique_id == source_entry_id:
        return target_entry_id
    source_prefix = f"{source_entry_id}_"
    if unique_id.startswith(source_prefix):
        return f"{target_entry_id}{unique_id[len(source_entry_id):]}"
    return unique_id


@dataclass(slots=True, frozen=True)
class _EntityRebind:
    """One legacy registry row to move onto the KORE platform and entry."""

    entity_id: str
    new_unique_id: str | None
    duplicate_entity_id: str | None


def _plan_entity_rebinds(
    hass: HomeAssistant,
    source_entry_id: str,
    target_entry_id: str,
) -> list[_EntityRebind]:
    """Work out every rebind and reject unique_id clashes before any change."""
    registry = er.async_get(hass)
    # unique_ids are only unique per domain: a sensor and a number may share one.
    target_by_unique_id = {
        (entity_entry.domain, entity_entry.unique_id): entity_entry
        for entity_entry in er.async_entries_for_config_entry(registry, target_entry_id)
        if entity_entry.unique_id
    }
    plan: list[_EntityRebind] = []
    planned: dict[tuple[str, str], str] = {}
    for source_entity in er.async_entries_for_config_entry(registry, source_entry_id):
        new_unique_id: str | None = None
        duplicate_entity_id: str | None = None
        if source_entity.unique_id:
            unique_id = _rewrite_unique_id(
                source_entity.unique_id, source_entry_id, target_entry_id
            )
            if unique_id != source_entity.unique_id:
                new_unique_id = unique_id
            key = (source_entity.domain, unique_id)
            if key in planned:
                raise HomeAssistantError(
                    f"'{planned[key]}' and '{source_entity.entity_id}' would both get "
                    f"unique id '{unique_id}'. Nothing was changed."
                )
            planned[key] = source_entity.entity_id
            duplicate = target_by_unique_id.get(key)
            if duplicate is not None and duplicate.entity_id != source_entity.entity_id:
                duplicate_entity_id = duplicate.entity_id
            # HA indexes entities by (domain, platform, unique_id). A KORE row
            # outside the target entry would share that key with the rebound
            # row, so neither could be found reliably afterwards.
            owner = registry.async_get_entity_id(source_entity.domain, DOMAIN, unique_id)
            if owner not in (None, source_entity.entity_id, duplicate_entity_id):
                raise HomeAssistantError(
                    f"Unique id '{unique_id}' is already used by '{owner}'; "
                    f"cannot rebind '{source_entity.entity_id}'. Nothing was changed."
                )
        plan.append(
            _EntityRebind(source_entity.entity_id, new_unique_id, duplicate_entity_id)
        )
    return plan


async def _async_release_source_entities(
    hass: HomeAssistant,
    source_entry_id: str,
    target_entry_id: str,
) -> list[_EntityRebind]:
    """Unload the legacy entry so HA lets its entities change platform.

    ``async_update_entity_platform`` refuses entities that have a state other
    than ``unknown``. Unloading leaves an ``unavailable`` placeholder flagged
    ``restored`` for each enabled entity; drop those so the rebind can run.
    The KORE reload afterwards writes the real state under the same entity_id.

    Returns the plan to apply. It is worked out again after the unload, because
    the registry may have changed while that was awaited; callers apply it
    without awaiting anything in between. If the migration cannot go on, the
    legacy entry is loaded again.
    """
    source_entry = hass.config_entries.async_get_entry(source_entry_id)
    was_loaded = (
        source_entry is not None and source_entry.state is ConfigEntryState.LOADED
    )
    if not await hass.config_entries.async_unload(source_entry_id):
        raise HomeAssistantError(
            "The legacy entry could not be unloaded; no entities were migrated."
        )
    try:
        plan = _plan_entity_rebinds(hass, source_entry_id, target_entry_id)
        placeholders = _restored_placeholders(hass, plan)
    except HomeAssistantError:
        if was_loaded:
            await hass.config_entries.async_setup(source_entry_id)
        raise
    for entity_id in placeholders:
        hass.states.async_remove(entity_id)
    return plan


def _restored_placeholders(
    hass: HomeAssistant, plan: list[_EntityRebind]
) -> list[str]:
    """Return the placeholder states to drop; raise if an entity is still live."""
    placeholders: list[str] = []
    for step in plan:
        state = hass.states.get(step.entity_id)
        if state is None or state.state == STATE_UNKNOWN:
            continue
        if not state.attributes.get(ATTR_RESTORED):
            raise HomeAssistantError(
                f"Entity '{step.entity_id}' is still provided after unloading the "
                "legacy entry; no entities were migrated."
            )
        placeholders.append(step.entity_id)
    return placeholders


def _async_apply_entity_rebinds(
    hass: HomeAssistant,
    plan: list[_EntityRebind],
    target_entry_id: str,
) -> None:
    """Remove KORE duplicates, then move each legacy row to the KORE platform."""
    registry = er.async_get(hass)
    for step in plan:
        if step.duplicate_entity_id is not None:
            registry.async_remove(step.duplicate_entity_id)
    for step in plan:
        # ``async_update_entity`` cannot change the platform, and HA looks
        # entities up by (domain, platform, unique_id): a row left on
        # ``kostal_plenticore`` is invisible to KORE, which then registers a
        # fresh entity and orphans the legacy entity_id.
        registry.async_update_entity_platform(
            step.entity_id,
            DOMAIN,
            new_config_entry_id=target_entry_id,
            new_unique_id=(
                UNDEFINED if step.new_unique_id is None else step.new_unique_id
            ),
        )


async def _async_reload_target(
    hass: HomeAssistant, target_entry: ConfigEntry, *, source: str
) -> None:
    """Reload KORE after registry changes; do not report success if it stays down."""
    from .startup_trace import async_request_config_reload

    if await async_request_config_reload(
        hass,
        target_entry.entry_id,
        source=f"legacy_migration:{source}",
        title=target_entry.title,
    ):
        return
    if target_entry.state is ConfigEntryState.SETUP_RETRY:
        _LOGGER.warning(
            "The migration is complete, but the inverter does not answer yet; "
            "Home Assistant retries the KORE setup by itself."
        )
        return
    raise HomeAssistantError(
        "The migration is complete, but KORE could not be loaded again. "
        "Restart Home Assistant and check the log."
    )


def _select_source_entry(
    hass: HomeAssistant,
    target_entry: ConfigEntry,
    source_entry_id: str | None,
) -> ConfigEntry:
    """Select the legacy source entry to migrate from."""
    legacy_entries = list(hass.config_entries.async_entries(LEGACY_DOMAIN))
    if not legacy_entries:
        raise HomeAssistantError(
            "No legacy 'kostal_plenticore' config entry found to import."
        )

    if source_entry_id:
        source_entry = next(
            (entry for entry in legacy_entries if entry.entry_id == source_entry_id),
            None,
        )
        if source_entry is None:
            raise HomeAssistantError(
                f"Legacy entry '{source_entry_id}' not found in domain '{LEGACY_DOMAIN}'."
            )
        return source_entry

    target_host = str(target_entry.data.get(CONF_HOST, "")).strip()
    if target_host:
        host_matches = [
            entry
            for entry in legacy_entries
            if str(entry.data.get(CONF_HOST, "")).strip() == target_host
        ]
        if len(host_matches) == 1:
            return host_matches[0]

    if len(legacy_entries) == 1:
        return legacy_entries[0]

    raise HomeAssistantError(
        "Multiple legacy entries found. Re-run migration with an explicit source_entry_id."
    )


def _merge_entry_data(target_entry: ConfigEntry, source_entry: ConfigEntry) -> dict[str, object]:
    """Merge source data into target data while preserving new access metadata."""
    merged_data: dict[str, object] = dict(source_entry.data)
    target_data = dict(target_entry.data)

    # Keep target role metadata when already available.
    merged_data[CONF_ACCESS_ROLE] = str(
        target_data.get(
            CONF_ACCESS_ROLE,
            merged_data.get(CONF_ACCESS_ROLE, "UNKNOWN"),
        )
    )
    # The target entry has already been authenticated by the new wizard
    # (which writes CONF_INSTALLER_ACCESS via _installer_access_from_role).
    # Do NOT fall back to the legacy "service code present ⇒ installer
    # access" rule here — that bypasses the role check.
    merged_data[CONF_INSTALLER_ACCESS] = bool(
        target_data.get(CONF_INSTALLER_ACCESS, False)
    )

    # Guard rails when source entry has incomplete credentials.
    if not merged_data.get(CONF_HOST) and target_data.get(CONF_HOST):
        merged_data[CONF_HOST] = target_data[CONF_HOST]
    if not merged_data.get(CONF_PASSWORD) and target_data.get(CONF_PASSWORD):
        merged_data[CONF_PASSWORD] = target_data[CONF_PASSWORD]

    return merged_data


def _merge_options(target_entry: ConfigEntry, source_entry: ConfigEntry) -> dict[str, object]:
    """Merge source options into target options (source takes precedence)."""
    merged_options: dict[str, object] = dict(target_entry.options)
    merged_options.update(dict(source_entry.options))
    return merged_options


def discover_legacy_duplicate_entity_pairs(
    hass: HomeAssistant,
    target_entry_id: str,
    source_entry_id: str | None = None,
) -> list[LegacyEntityPair]:
    """Discover old/new entity pairs linked by rewritten legacy unique_id."""
    target_entry = hass.config_entries.async_get_entry(target_entry_id)
    if target_entry is None:
        raise HomeAssistantError(f"Target entry '{target_entry_id}' not found.")
    if target_entry.domain != DOMAIN:
        raise HomeAssistantError(
            f"Target entry '{target_entry_id}' is not a '{DOMAIN}' entry."
        )

    source_entry = _select_source_entry(hass, target_entry, source_entry_id)

    entity_registry = er.async_get(hass)
    source_entities = list(
        er.async_entries_for_config_entry(entity_registry, source_entry.entry_id)
    )
    target_entities = list(
        er.async_entries_for_config_entry(entity_registry, target_entry.entry_id)
    )
    target_by_unique_id = {
        (entity_entry.domain, entity_entry.unique_id): entity_entry
        for entity_entry in target_entities
        if entity_entry.unique_id
    }

    pairs: list[LegacyEntityPair] = []
    for source_entity in source_entities:
        if not source_entity.unique_id:
            continue
        rewritten_unique_id = _rewrite_unique_id(
            source_entity.unique_id,
            source_entry.entry_id,
            target_entry.entry_id,
        )
        duplicate_target_entity = target_by_unique_id.get(
            (source_entity.domain, rewritten_unique_id)
        )
        if (
            duplicate_target_entity is None
            or duplicate_target_entity.entity_id == source_entity.entity_id
        ):
            continue
        pairs.append(
            LegacyEntityPair(
                source_entry_id=source_entry.entry_id,
                target_entry_id=target_entry.entry_id,
                old_entity_id=source_entity.entity_id,
                new_entity_id=duplicate_target_entity.entity_id,
                rewritten_unique_id=rewritten_unique_id,
            )
        )

    return pairs


async def adopt_legacy_entity_ids(
    hass: HomeAssistant,
    target_entry_id: str,
    source_entry_id: str | None = None,
    *,
    dry_run: bool = True,
) -> LegacyAdoptResult:
    """Adopt legacy entity IDs while preserving old historical continuity.

    This operation only touches registry bindings (entities/devices) and does not
    merge config-entry credentials/options. It is safe to re-run.
    """
    target_entry = hass.config_entries.async_get_entry(target_entry_id)
    if target_entry is None:
        raise HomeAssistantError(f"Target entry '{target_entry_id}' not found.")
    if target_entry.domain != DOMAIN:
        raise HomeAssistantError(
            f"Target entry '{target_entry_id}' is not a '{DOMAIN}' entry."
        )

    source_entry = _select_source_entry(hass, target_entry, source_entry_id)
    if source_entry.entry_id == target_entry.entry_id:
        raise HomeAssistantError("Source and target entry are identical.")

    result = LegacyAdoptResult(
        source_entry_id=source_entry.entry_id,
        target_entry_id=target_entry.entry_id,
        dry_run=dry_run,
    )
    _preflight_devices(hass, source_entry.entry_id, target_entry.entry_id)
    plan = _plan_entity_rebinds(hass, source_entry.entry_id, target_entry.entry_id)
    result.migrated_entities = len(plan)
    result.removed_target_duplicates = sum(
        1 for step in plan if step.duplicate_entity_id is not None
    )

    device_registry = dr.async_get(hass)
    source_devices = list(
        dr.async_entries_for_config_entry(device_registry, source_entry.entry_id)
    )
    result.migrated_devices = len(source_devices)

    if not dry_run:
        plan = await _async_release_source_entities(
            hass, source_entry.entry_id, target_entry.entry_id
        )
        result.unloaded_source_entry = True
        _async_apply_entity_rebinds(hass, plan, target_entry.entry_id)
        for source_device in source_devices:
            _async_transfer_device(
                hass,
                device_registry,
                source_device,
                target_entry.entry_id,
            )

    _LOGGER.info(
        "Legacy entity-id adopt %s: source=%s target=%s entities=%d devices=%d duplicates_removed=%d",
        "preview" if dry_run else "applied",
        result.source_entry_id,
        result.target_entry_id,
        result.migrated_entities,
        result.migrated_devices,
        result.removed_target_duplicates,
    )
    if not dry_run:
        await _async_reload_target(hass, target_entry, source="adopt_legacy_entity_ids")
    return result


async def migrate_legacy_plenticore_entry(
    hass: HomeAssistant,
    target_entry_id: str,
    source_entry_id: str | None = None,
    remove_source_entry: bool = False,
) -> LegacyMigrationResult:
    """Migrate a legacy ``kostal_plenticore`` entry to an existing ``kostal_kore`` entry."""
    target_entry = hass.config_entries.async_get_entry(target_entry_id)
    if target_entry is None:
        raise HomeAssistantError(f"Target entry '{target_entry_id}' not found.")
    if target_entry.domain != DOMAIN:
        raise HomeAssistantError(
            f"Target entry '{target_entry_id}' is not a '{DOMAIN}' entry."
        )

    source_entry = _select_source_entry(hass, target_entry, source_entry_id)
    if source_entry.entry_id == target_entry.entry_id:
        raise HomeAssistantError("Source and target entry are identical.")

    result = LegacyMigrationResult(
        source_entry_id=source_entry.entry_id,
        target_entry_id=target_entry.entry_id,
    )

    merged_data = _merge_entry_data(target_entry, source_entry)
    merged_options = _merge_options(target_entry, source_entry)
    _preflight_devices(hass, source_entry.entry_id, target_entry.entry_id)
    # Reject a clash before the legacy entry is unloaded.
    _plan_entity_rebinds(hass, source_entry.entry_id, target_entry.entry_id)
    # Unload before touching anything: HA only moves entities between
    # platforms while they are not loaded.
    plan = await _async_release_source_entities(
        hass, source_entry.entry_id, target_entry.entry_id
    )
    hass.config_entries.async_update_entry(
        target_entry,
        title=source_entry.title,
        data=merged_data,
        options=merged_options,
    )

    _async_apply_entity_rebinds(hass, plan, target_entry.entry_id)
    result.migrated_entities = len(plan)
    result.removed_target_duplicates = sum(
        1 for step in plan if step.duplicate_entity_id is not None
    )

    device_registry = dr.async_get(hass)
    source_devices = list(
        dr.async_entries_for_config_entry(device_registry, source_entry.entry_id)
    )
    for source_device in source_devices:
        updated = _async_transfer_device(
            hass,
            device_registry,
            source_device,
            target_entry.entry_id,
            source_entry.entry_id if remove_source_entry else None,
        )
        if updated is not None:
            result.migrated_devices += 1

    if remove_source_entry:
        await hass.config_entries.async_remove(source_entry.entry_id)
        result.removed_source_entry = (
            hass.config_entries.async_get_entry(source_entry.entry_id) is None
        )
    else:
        result.unloaded_source_entry = True

    if result.migrated_entities == 0:
        _LOGGER.warning(
            "Legacy migration found 0 entities to migrate from %s. "
            "Verify the legacy integration is still installed and has entities registered. "
            "If unique-id format differs from '{entry_id}_*', rebinding will silently skip entities.",
            source_entry.entry_id,
        )

    _LOGGER.info(
        "Legacy migration complete: source=%s target=%s entities=%d devices=%d "
        "duplicates_removed=%d removed_source=%s unloaded_source=%s",
        result.source_entry_id,
        result.target_entry_id,
        result.migrated_entities,
        result.migrated_devices,
        result.removed_target_duplicates,
        result.removed_source_entry,
        result.unloaded_source_entry,
    )
    await _async_reload_target(hass, target_entry, source="migrate_legacy_plenticore_entry")
    return result


async def finalize_legacy_cleanup(
    hass: HomeAssistant,
    target_entry_id: str,
    source_entry_id: str | None = None,
) -> LegacyCleanupResult:
    """Delete leftover legacy config entry and any remaining legacy registry artifacts."""
    target_entry = hass.config_entries.async_get_entry(target_entry_id)
    if target_entry is None:
        raise HomeAssistantError(f"Target entry '{target_entry_id}' not found.")
    if target_entry.domain != DOMAIN:
        raise HomeAssistantError(
            f"Target entry '{target_entry_id}' is not a '{DOMAIN}' entry."
        )

    source_entry = _select_source_entry(hass, target_entry, source_entry_id)
    result = LegacyCleanupResult(
        source_entry_id=source_entry.entry_id,
        target_entry_id=target_entry.entry_id,
    )
    _preflight_devices(hass, source_entry.entry_id, target_entry.entry_id)

    entity_registry = er.async_get(hass)
    source_entities = list(
        er.async_entries_for_config_entry(entity_registry, source_entry.entry_id)
    )
    for source_entity in source_entities:
        entity_registry.async_remove(source_entity.entity_id)
        result.removed_legacy_entities += 1

    device_registry = dr.async_get(hass)
    source_devices = list(
        dr.async_entries_for_config_entry(device_registry, source_entry.entry_id)
    )
    # On single-owner HA transferred devices no longer appear under the source.
    # Remove their legacy identifiers without deleting their entities/history.
    if hasattr(dr.DeviceEntry, "config_entry_id"):
        for device in dr.async_entries_for_config_entry(device_registry, target_entry.entry_id):
            if any(domain == LEGACY_DOMAIN for domain, _ in device.identifiers):
                device_registry.async_update_device(
                    device.id,
                    new_identifiers={
                        (DOMAIN if domain == LEGACY_DOMAIN else domain, value)
                        for domain, value in device.identifiers
                    },
                )
    for source_device in source_devices:
        cleaned_ids = {
            (DOMAIN if d == LEGACY_DOMAIN else d, val)
            for d, val in source_device.identifiers
        }
        # Only shared devices survive detaching the source on older HA. A
        # source-only device is deleted; renaming it first could collide with
        # an already registered target device for the same physical inverter.
        if (
            cleaned_ids and not hasattr(dr.DeviceEntry, "config_entry_id")
            and target_entry.entry_id in source_device.config_entries
        ):
            device_registry.async_update_device(source_device.id, new_identifiers=cleaned_ids)
        if hasattr(dr.DeviceEntry, "config_entry_id"):
            preserved = any(entity.config_entry_id == target_entry.entry_id for entity in
                            er.async_entries_for_device(entity_registry, source_device.id, include_disabled_entities=True))
            if preserved:
                target_device = _async_transfer_device(hass, device_registry, source_device, target_entry.entry_id)
                if target_device is not None and target_device.id == source_device.id:
                    device_registry.async_update_device(target_device.id, new_identifiers=cleaned_ids)
                else:
                    device_registry.async_remove_device(source_device.id)
            else:
                device_registry.async_remove_device(source_device.id)
            result.detached_legacy_devices += 1
        else:
            updated = device_registry.async_update_device(
                source_device.id,
                remove_config_entry_id=source_entry.entry_id,
            )
            if updated is not None:
                result.detached_legacy_devices += 1

    await hass.config_entries.async_remove(source_entry.entry_id)
    result.removed_source_entry = (
        hass.config_entries.async_get_entry(source_entry.entry_id) is None
    )

    _LOGGER.info(
        "Legacy cleanup complete: source=%s target=%s removed_entities=%d detached_devices=%d removed_source=%s",
        result.source_entry_id,
        result.target_entry_id,
        result.removed_legacy_entities,
        result.detached_legacy_devices,
        result.removed_source_entry,
    )
    await _async_reload_target(hass, target_entry, source="finalize_legacy_cleanup")
    return result
