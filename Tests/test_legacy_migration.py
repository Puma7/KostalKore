"""Tests for two-step legacy migration from kostal_plenticore."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kostal_kore.const import (
    CONF_HOST,
    CONF_PASSWORD,
    DOMAIN,
)
from custom_components.kostal_kore.legacy_migration import (
    LEGACY_DOMAIN,
    _merge_entry_data,
    _merge_options,
    _rewrite_unique_id,
    _select_source_entry,
    adopt_legacy_entity_ids,
    discover_legacy_duplicate_entity_pairs,
    finalize_legacy_cleanup,
    migrate_legacy_plenticore_entry,
)


def _config_entry_ids(device):
    """Read actual owners without invoking current HA's deprecated property."""
    if hasattr(device, "config_entry_id"):
        return {device.config_entry_id}
    return device.config_entries


async def test_migrate_legacy_entry_moves_entities_devices_and_data(hass):
    """Migration keeps old entity_id and moves registry bindings to new entry."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={
            CONF_HOST: "10.0.0.22",
            CONF_PASSWORD: "new-password",
            "access_role": "UNKNOWN",
            "installer_access": False,
        },
        options={"modbus_enabled": False},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-source",
        data={
            CONF_HOST: "10.0.0.11",
            CONF_PASSWORD: "legacy-password",
            "service_code": "12345",
        },
        options={"modbus_enabled": True, "mqtt_bridge_enabled": True},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    old_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{source_entry.entry_id}_devices:local_Dc_P",
        config_entry=source_entry,
        suggested_object_id="legacy_dc_power",
    )
    duplicate_target_entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{target_entry.entry_id}_devices:local_Dc_P",
        config_entry=target_entry,
        suggested_object_id="new_dc_power",
    )

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-12345")},
        manufacturer="Kostal",
        name="Legacy inverter",
    )

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ) as mock_reload:
        result = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            remove_source_entry=False,
        )
    await hass.async_block_till_done()

    assert result.source_entry_id == source_entry.entry_id
    assert result.target_entry_id == target_entry.entry_id
    assert result.migrated_entities >= 1
    assert result.migrated_devices >= 1
    assert result.removed_target_duplicates == 1
    assert result.removed_source_entry is False
    mock_reload.assert_awaited_once_with(target_entry.entry_id)

    updated_target = hass.config_entries.async_get_entry(target_entry.entry_id)
    assert updated_target is not None
    assert updated_target.data[CONF_HOST] == "10.0.0.11"
    assert updated_target.data[CONF_PASSWORD] == "legacy-password"
    assert updated_target.options["modbus_enabled"] is True
    assert updated_target.options["mqtt_bridge_enabled"] is True

    migrated_entity = entity_registry.async_get(old_entity.entity_id)
    assert migrated_entity is not None
    assert migrated_entity.config_entry_id == target_entry.entry_id
    assert migrated_entity.unique_id == f"{target_entry.entry_id}_devices:local_Dc_P"
    assert entity_registry.async_get(duplicate_target_entity.entity_id) is None

    migrated_device = device_registry.async_get(old_device.id)
    assert migrated_device is not None
    assert target_entry.entry_id in _config_entry_ids(migrated_device)
    assert (DOMAIN, "SER-12345") in migrated_device.identifiers
    assert result.unloaded_source_entry is True


def test_legacy_helper_functions_cover_rewrite_merge_and_selection(hass):
    """Helper utilities handle rewrite, merge and selection edge cases."""
    assert _rewrite_unique_id("src", "src", "dst") == "dst"
    assert _rewrite_unique_id("src_value", "src", "dst") == "dst_value"
    assert _rewrite_unique_id("plain", "src", "dst") == "plain"

    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="target",
        data={
            CONF_HOST: "10.0.0.22",
            CONF_PASSWORD: "new-password",
            "access_role": "INSTALLER",
            "installer_access": True,
        },
        options={"mqtt_bridge_enabled": False},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="source",
        data={CONF_HOST: "", CONF_PASSWORD: "", "service_code": "12345"},
        options={"mqtt_bridge_enabled": True},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    merged_data = _merge_entry_data(target_entry, source_entry)
    assert merged_data[CONF_HOST] == "10.0.0.22"
    assert merged_data[CONF_PASSWORD] == "new-password"
    assert merged_data["access_role"] == "INSTALLER"
    assert merged_data["installer_access"] is True

    merged_options = _merge_options(target_entry, source_entry)
    assert merged_options["mqtt_bridge_enabled"] is True

    assert _select_source_entry(hass, target_entry, source_entry.entry_id).entry_id == source_entry.entry_id

    with patch.object(hass.config_entries, "async_entries", return_value=[]):
        with pytest.raises(HomeAssistantError, match="No legacy"):
            _select_source_entry(hass, target_entry, None)


async def test_discover_duplicate_pairs_validates_target_and_skips_nonduplicates(hass):
    """Duplicate discovery validates target entry and ignores unmatched entities."""
    with pytest.raises(HomeAssistantError, match="not found"):
        discover_legacy_duplicate_entity_pairs(hass, "missing")

    wrong_target = MockConfigEntry(domain=LEGACY_DOMAIN, title="wrong", data={})
    wrong_target.add_to_hass(hass)
    with pytest.raises(HomeAssistantError, match="is not a 'kostal_kore' entry"):
        discover_legacy_duplicate_entity_pairs(hass, wrong_target.entry_id)

    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="target",
        data={CONF_HOST: "10.0.0.99", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="source",
        data={CONF_HOST: "10.0.0.99", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        "plain_unique_id",
        config_entry=source_entry,
        suggested_object_id="legacy_plain",
    )

    assert (
        discover_legacy_duplicate_entity_pairs(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )
        == []
    )


async def test_migration_and_cleanup_cover_remaining_runtime_branches(hass):
    """Migration paths cover unchanged IDs, source removal and cleanup counting."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="target",
        data={CONF_HOST: "10.0.0.55", CONF_PASSWORD: "new"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="source",
        data={CONF_HOST: "10.0.0.55", CONF_PASSWORD: "old"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    old_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        "plain_unique_id",
        config_entry=source_entry,
        suggested_object_id="legacy_plain_branch",
    )

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-BRANCH-1")},
        manufacturer="Kostal",
        name="Legacy inverter",
    )

    with patch.object(
        device_registry,
        "async_update_device",
        side_effect=device_registry.async_update_device,
    ) as mock_update_device, patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ):
        result = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            remove_source_entry=True,
        )

    assert result.removed_source_entry is True
    assert result.unloaded_source_entry is False
    if hasattr(dr.DeviceEntry, "config_entry_id"):
        assert mock_update_device.call_args.kwargs["new_config_entry_id"] == target_entry.entry_id
    else:
        assert mock_update_device.call_args.kwargs["remove_config_entry_id"] == source_entry.entry_id
    migrated = entity_registry.async_get(old_entity.entity_id)
    assert migrated is not None
    assert migrated.unique_id == "plain_unique_id"
    assert source_entry.entry_id not in _config_entry_ids(device_registry.async_get(old_device.id))

    cleanup_target = MockConfigEntry(domain=DOMAIN, title="cleanup-target", data={})
    cleanup_target.add_to_hass(hass)
    cleanup_source = MockConfigEntry(domain=LEGACY_DOMAIN, title="cleanup-source", data={})
    cleanup_source.add_to_hass(hass)
    cleanup_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{cleanup_source.entry_id}_cleanup",
        config_entry=cleanup_source,
        suggested_object_id="cleanup_legacy",
    )

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ):
        cleanup = await finalize_legacy_cleanup(
            hass,
            target_entry_id=cleanup_target.entry_id,
            source_entry_id=cleanup_source.entry_id,
        )

    assert cleanup.removed_legacy_entities == 1
    assert entity_registry.async_get(cleanup_entity.entity_id) is None


async def test_migrate_legacy_entry_prefers_host_match_when_multiple_sources(hass):
    """When multiple legacy entries exist, matching host is selected automatically."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "new-password"},
    )
    source_match = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-match",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "legacy-password"},
    )
    source_other = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-other",
        data={CONF_HOST: "10.0.0.44", CONF_PASSWORD: "other-password"},
    )
    target_entry.add_to_hass(hass)
    source_match.add_to_hass(hass)
    source_other.add_to_hass(hass)

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ):
        result = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
        )

    assert result.source_entry_id == source_match.entry_id
    assert hass.config_entries.async_get_entry(source_match.entry_id) is not None
    assert hass.config_entries.async_get_entry(source_other.entry_id) is not None


async def test_legacy_migration_validation_and_no_unique_id_paths(hass):
    """Validation branches and no-unique-id entities are handled explicitly."""
    with pytest.raises(HomeAssistantError, match="Target entry 'missing' not found"):
        await adopt_legacy_entity_ids(hass, "missing", dry_run=True)
    with pytest.raises(HomeAssistantError, match="Target entry 'missing' not found"):
        await migrate_legacy_plenticore_entry(hass, "missing")
    with pytest.raises(HomeAssistantError, match="Target entry 'missing' not found"):
        await finalize_legacy_cleanup(hass, "missing")

    wrong_target = MockConfigEntry(domain=LEGACY_DOMAIN, title="wrong", data={})
    wrong_target.add_to_hass(hass)
    with pytest.raises(HomeAssistantError, match="is not a 'kostal_kore' entry"):
        await adopt_legacy_entity_ids(hass, wrong_target.entry_id, dry_run=True)
    with pytest.raises(HomeAssistantError, match="is not a 'kostal_kore' entry"):
        await migrate_legacy_plenticore_entry(hass, wrong_target.entry_id)
    with pytest.raises(HomeAssistantError, match="is not a 'kostal_kore' entry"):
        await finalize_legacy_cleanup(hass, wrong_target.entry_id)

    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="target-no-uid",
        data={CONF_HOST: "10.0.0.77", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="source-no-uid",
        data={CONF_HOST: "10.0.0.77", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    no_uid_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        None,
        config_entry=source_entry,
        suggested_object_id="legacy_without_uid",
    )

    with patch(
        "custom_components.kostal_kore.legacy_migration._select_source_entry",
        return_value=target_entry,
    ):
        with pytest.raises(HomeAssistantError, match="Source and target entry are identical"):
            await adopt_legacy_entity_ids(
                hass,
                target_entry_id=target_entry.entry_id,
                source_entry_id=source_entry.entry_id,
                dry_run=True,
            )
        with pytest.raises(HomeAssistantError, match="Source and target entry are identical"):
            await migrate_legacy_plenticore_entry(
                hass,
                target_entry_id=target_entry.entry_id,
                source_entry_id=source_entry.entry_id,
            )

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ):
        adopt_result = await adopt_legacy_entity_ids(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            dry_run=False,
        )
    assert adopt_result.migrated_entities == 1
    migrated = entity_registry.async_get(no_uid_entity.entity_id)
    assert migrated is not None
    assert migrated.config_entry_id == target_entry.entry_id

    cleanup_target = MockConfigEntry(
        domain=DOMAIN,
        title="cleanup-target",
        data={CONF_HOST: "10.0.0.88", CONF_PASSWORD: "pw"},
    )
    cleanup_source = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="cleanup-source",
        data={CONF_HOST: "10.0.0.88", CONF_PASSWORD: "pw"},
    )
    cleanup_target.add_to_hass(hass)
    cleanup_source.add_to_hass(hass)
    cleanup_device_registry = dr.async_get(hass)
    cleanup_device_registry.async_get_or_create(
        config_entry_id=cleanup_source.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-CLEAN-NONE")},
        manufacturer="Kostal",
        name="Cleanup legacy",
    )

    with (
        patch.object(
            cleanup_device_registry,
            "async_update_device",
            return_value=None,
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            AsyncMock(return_value=True),
        ),
    ):
        cleanup_result = await finalize_legacy_cleanup(
            hass,
            cleanup_target.entry_id,
            source_entry_id=cleanup_source.entry_id,
        )
    # Current HA removes source-only devices directly; the mocked legacy
    # update method is intentionally unused on that runtime.
    expected_detached = 1 if hasattr(dr.DeviceEntry, "config_entry_id") else 0
    assert cleanup_result.detached_legacy_devices == expected_detached


def test_select_source_entry_additional_edge_cases(hass):
    """Source selection handles explicit misses, implicit single-entry fallback and ambiguity."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="target-select",
        data={CONF_HOST: "10.0.0.50", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)

    legacy_only = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-only",
        data={CONF_HOST: "10.0.0.99", CONF_PASSWORD: "pw"},
    )
    legacy_only.add_to_hass(hass)
    assert _select_source_entry(hass, target_entry, None).entry_id == legacy_only.entry_id

    with pytest.raises(HomeAssistantError, match="not found in domain"):
        _select_source_entry(hass, target_entry, "missing-source")

    second_legacy = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-second",
        data={CONF_HOST: "10.0.0.60", CONF_PASSWORD: "pw"},
    )
    second_legacy.add_to_hass(hass)
    with pytest.raises(HomeAssistantError, match="Multiple legacy entries found"):
        _select_source_entry(hass, target_entry, None)

    blank_host_target = MockConfigEntry(
        domain=DOMAIN,
        title="blank-host-target",
        data={CONF_HOST: "", CONF_PASSWORD: "pw"},
    )
    blank_host_target.add_to_hass(hass)
    only_legacy = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-blank-host",
        data={CONF_HOST: "10.0.0.70", CONF_PASSWORD: "pw"},
    )
    only_legacy.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_entries", return_value=[only_legacy]):
        assert _select_source_entry(hass, blank_host_target, None).entry_id == only_legacy.entry_id


async def test_migrate_legacy_entry_errors_when_multiple_sources_ambiguous(hass):
    """Migration requires explicit source entry if multiple legacy entries remain ambiguous."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={CONF_HOST: "10.0.0.99", CONF_PASSWORD: "new-password"},
    )
    source_a = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-a",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "a"},
    )
    source_b = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-b",
        data={CONF_HOST: "10.0.0.44", CONF_PASSWORD: "b"},
    )
    target_entry.add_to_hass(hass)
    source_a.add_to_hass(hass)
    source_b.add_to_hass(hass)

    with pytest.raises(
        HomeAssistantError,
        match="Multiple legacy entries found",
    ):
        await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
        )


def test_select_source_entry_uses_single_legacy_when_target_host_has_no_match(hass):
    """A single legacy entry should still be selected when the target host is set but unmatched."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={CONF_HOST: "10.0.0.77", CONF_PASSWORD: "pw"},
    )
    legacy_only = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-only",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    legacy_only.add_to_hass(hass)

    assert _select_source_entry(hass, target_entry, None).entry_id == legacy_only.entry_id


async def test_discover_duplicate_pairs_and_adopt_entity_ids(hass):
    """Adopt mode should keep old IDs and remove duplicate new entities."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "new"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-source",
        data={CONF_HOST: "10.0.0.11", CONF_PASSWORD: "old"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    old_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{source_entry.entry_id}_devices:local_Ac_P",
        config_entry=source_entry,
        suggested_object_id="legacy_ac_power",
    )
    duplicate_target_entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{target_entry.entry_id}_devices:local_Ac_P",
        config_entry=target_entry,
        suggested_object_id="kore_ac_power",
    )

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-ADOPT-1")},
        manufacturer="Kostal",
        name="Legacy inverter",
    )

    pairs = discover_legacy_duplicate_entity_pairs(
        hass,
        target_entry_id=target_entry.entry_id,
        source_entry_id=source_entry.entry_id,
    )
    assert len(pairs) == 1
    assert pairs[0].old_entity_id == old_entity.entity_id
    assert pairs[0].new_entity_id == duplicate_target_entity.entity_id

    preview = await adopt_legacy_entity_ids(
        hass,
        target_entry_id=target_entry.entry_id,
        source_entry_id=source_entry.entry_id,
        dry_run=True,
    )
    await hass.async_block_till_done()
    assert preview.dry_run is True
    assert preview.migrated_entities == 1
    assert preview.migrated_devices == 1
    assert preview.removed_target_duplicates == 1
    assert entity_registry.async_get(duplicate_target_entity.entity_id) is not None

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ) as mock_reload:
        applied = await adopt_legacy_entity_ids(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            dry_run=False,
        )
    await hass.async_block_till_done()
    assert applied.dry_run is False
    assert applied.migrated_entities == 1
    assert applied.removed_target_duplicates == 1
    mock_reload.assert_awaited_once_with(target_entry.entry_id)

    migrated = entity_registry.async_get(old_entity.entity_id)
    assert migrated is not None
    assert migrated.config_entry_id == target_entry.entry_id
    assert migrated.unique_id == f"{target_entry.entry_id}_devices:local_Ac_P"
    assert entity_registry.async_get(duplicate_target_entity.entity_id) is None

    migrated_device = device_registry.async_get(old_device.id)
    assert migrated_device is not None
    assert target_entry.entry_id in _config_entry_ids(migrated_device)
    assert (DOMAIN, "SER-ADOPT-1") in migrated_device.identifiers
    assert applied.unloaded_source_entry is True


async def test_adopt_entity_ids_keeps_truthy_unique_id_without_duplicate_target(hass):
    """Adopt mode should still migrate entities when rewritten IDs have no duplicate target."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore-target",
        data={CONF_HOST: "10.0.0.21", CONF_PASSWORD: "new"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy-source",
        data={CONF_HOST: "10.0.0.21", CONF_PASSWORD: "old"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    source_entity = entity_registry.async_get_or_create(
        "sensor",
        LEGACY_DOMAIN,
        f"{source_entry.entry_id}_devices:local_Uac",
        config_entry=source_entry,
        suggested_object_id="legacy_uac",
    )

    with patch.object(
        hass.config_entries,
        "async_reload",
        AsyncMock(return_value=True),
    ):
        result = await adopt_legacy_entity_ids(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            dry_run=False,
        )

    migrated = entity_registry.async_get(source_entity.entity_id)
    assert result.removed_target_duplicates == 0
    assert migrated is not None
    assert migrated.config_entry_id == target_entry.entry_id
    assert migrated.unique_id == f"{target_entry.entry_id}_devices:local_Uac"


def test_discover_duplicate_pairs_skips_missing_unique_ids_and_same_entity_id(hass):
    """Duplicate discovery should ignore source rows without unique IDs and self-matches."""
    target_entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.11"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.11"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = MagicMock()
    source_entities = [
        SimpleNamespace(domain="sensor", unique_id=None, entity_id="sensor.no_uid"),
        SimpleNamespace(domain="sensor", unique_id=f"{source_entry.entry_id}_foo", entity_id="sensor.same"),
    ]
    target_entities = [
        SimpleNamespace(domain="sensor", unique_id=f"{target_entry.entry_id}_foo", entity_id="sensor.same"),
    ]

    with (
        patch("custom_components.kostal_kore.legacy_migration.er.async_get", return_value=entity_registry),
        patch(
            "custom_components.kostal_kore.legacy_migration.er.async_entries_for_config_entry",
            side_effect=[source_entities, target_entities],
        ),
    ):
        pairs = discover_legacy_duplicate_entity_pairs(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )

    assert pairs == []


async def test_migration_and_cleanup_cover_remaining_no_unique_and_device_none_paths(hass):
    """Migration helpers should tolerate source rows without unique IDs and devices that do not update."""
    target_entry = MockConfigEntry(domain=DOMAIN, title="target", data={CONF_HOST: "10.0.0.11"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, title="legacy", data={CONF_HOST: "10.0.0.11"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    fake_source_entity = SimpleNamespace(unique_id=None, entity_id="sensor.legacy_no_uid")
    fake_source_device = SimpleNamespace(id="device-1", identifiers=frozenset())
    entity_registry = MagicMock()
    device_registry = MagicMock()
    device_registry.async_update_device.return_value = None

    with (
        patch("custom_components.kostal_kore.legacy_migration.er.async_get", return_value=entity_registry),
        patch(
            "custom_components.kostal_kore.legacy_migration.er.async_entries_for_config_entry",
            side_effect=lambda registry, entry_id: [fake_source_entity] if entry_id == source_entry.entry_id else [],
        ),
        patch("custom_components.kostal_kore.legacy_migration.dr.async_get", return_value=device_registry),
        patch(
            "custom_components.kostal_kore.legacy_migration.dr.async_entries_for_config_entry",
            side_effect=lambda registry, entry_id: [fake_source_device] if entry_id == source_entry.entry_id else [],
        ),
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
    ):
        migrated = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            remove_source_entry=False,
        )
        cleaned = await finalize_legacy_cleanup(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )

    entity_registry.async_update_entity_platform.assert_called_once_with(
        "sensor.legacy_no_uid",
        DOMAIN,
        new_config_entry_id=target_entry.entry_id,
    )
    assert migrated.migrated_entities == 1
    assert migrated.migrated_devices == 0
    entity_registry.async_remove.assert_called_once_with("sensor.legacy_no_uid")
    if hasattr(dr.DeviceEntry, "config_entry_id"):
        device_registry.async_remove_device.assert_called_once_with("device-1")
        assert cleaned.detached_legacy_devices == 1
    else:
        assert cleaned.detached_legacy_devices == 0


async def test_finalize_cleanup_counts_detached_devices_when_registry_updates(hass):
    """Cleanup should count detached legacy devices when the device registry reports success."""
    target_entry = MockConfigEntry(domain=DOMAIN, title="target", data={CONF_HOST: "10.0.0.31"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, title="legacy", data={CONF_HOST: "10.0.0.31"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    entity_registry = MagicMock()
    device_registry = MagicMock()
    fake_device = SimpleNamespace(id="device-detach-1", identifiers=frozenset())
    device_registry.async_update_device.return_value = object()

    with (
        patch("custom_components.kostal_kore.legacy_migration.er.async_get", return_value=entity_registry),
        patch(
            "custom_components.kostal_kore.legacy_migration.er.async_entries_for_config_entry",
            return_value=[],
        ),
        patch("custom_components.kostal_kore.legacy_migration.dr.async_get", return_value=device_registry),
        patch(
            "custom_components.kostal_kore.legacy_migration.dr.async_entries_for_config_entry",
            return_value=[fake_device],
        ),
        patch.object(
            hass.config_entries,
            "async_reload",
            AsyncMock(return_value=True),
        ),
    ):
        cleanup_result = await finalize_legacy_cleanup(
            hass,
            target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )

    assert cleanup_result.detached_legacy_devices == 1


async def test_migrate_legacy_entry_rewrites_device_identifier_to_kore_domain(hass):
    """Migration adds (DOMAIN, serial) identifier so KORE can find the device without creating a duplicate."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        title="kore",
        data={CONF_HOST: "10.0.0.1", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        title="legacy",
        data={CONF_HOST: "10.0.0.1", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-IDENT-1")},
        manufacturer="Kostal",
        name="Legacy",
    )

    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        result = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            remove_source_entry=False,
        )

    updated = device_registry.async_get(old_device.id)
    assert updated is not None
    assert (DOMAIN, "SER-IDENT-1") in updated.identifiers
    assert (LEGACY_DOMAIN, "SER-IDENT-1") in updated.identifiers
    assert result.unloaded_source_entry is True


async def test_migrate_legacy_entry_unloads_source_when_not_removing(hass):
    """Migration calls async_unload on the source entry when remove_source_entry=False."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.1", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_HOST: "10.0.0.1", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    with (
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
        patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)) as mock_unload,
    ):
        result = await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            remove_source_entry=False,
        )

    mock_unload.assert_awaited_once_with(source_entry.entry_id)
    assert result.unloaded_source_entry is True


async def test_adopt_entity_ids_unloads_source_entry(hass):
    """adopt_legacy_entity_ids unloads the source entry after live rebind."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.2", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_HOST: "10.0.0.2", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    with (
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
        patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)) as mock_unload,
    ):
        result = await adopt_legacy_entity_ids(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            dry_run=False,
        )

    mock_unload.assert_awaited_once_with(source_entry.entry_id)
    assert result.unloaded_source_entry is True


async def test_adopt_entity_ids_dry_run_does_not_unload_source(hass):
    """dry_run=True must never touch the source entry state."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.3", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_HOST: "10.0.0.3", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    with patch.object(
        hass.config_entries, "async_unload", AsyncMock(return_value=True)
    ) as mock_unload:
        result = await adopt_legacy_entity_ids(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            dry_run=True,
        )

    mock_unload.assert_not_awaited()
    assert result.unloaded_source_entry is False


async def test_finalize_cleanup_strips_legacy_domain_from_device_identifiers(hass):
    """finalize_legacy_cleanup replaces (LEGACY_DOMAIN, serial) with (DOMAIN, serial)."""
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.4", CONF_PASSWORD: "pw"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_HOST: "10.0.0.4", CONF_PASSWORD: "pw"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, "SER-CLEAN-99"), (DOMAIN, "SER-CLEAN-99")},
        manufacturer="Kostal",
        name="Legacy",
    )
    owner_key = (
        "new_config_entry_id" if hasattr(dr.DeviceEntry, "config_entry_id")
        else "add_config_entry_id"
    )
    device_registry.async_update_device(old_device.id, **{owner_key: target_entry.entry_id})

    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        await finalize_legacy_cleanup(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )

    updated = device_registry.async_get(old_device.id)
    assert updated is not None
    assert (LEGACY_DOMAIN, "SER-CLEAN-99") not in updated.identifiers
    assert (DOMAIN, "SER-CLEAN-99") in updated.identifiers


async def test_full_migration_then_cleanup_is_forward_compatible_2026_8(hass):
    """End-to-end migrate + cleanup leaves only the kostal_kore device identifier.

    HA Core 2026.8 makes device identifiers domain-scoped, so a kostal_kore device
    must not retain a cross-domain ``(kostal_plenticore, serial)`` identifier.
    Unlike ``test_finalize_cleanup_strips_legacy_domain_from_device_identifiers``
    (which pre-seeds both identifiers and tests cleanup in isolation), this drives
    the real pipeline: ``migrate_legacy_plenticore_entry`` merges the kostal_kore
    identifier onto a legacy-only device (interim dual-identifier state), then
    ``finalize_legacy_cleanup`` rewrites it domain-clean. Pins that the two-step
    flow never strands a legacy-domain identifier on the migrated device.
    """
    serial = "SER-FWD-2026-8"
    target_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.7", CONF_PASSWORD: "new"},
    )
    source_entry = MockConfigEntry(
        domain=LEGACY_DOMAIN,
        data={CONF_HOST: "10.0.0.7", CONF_PASSWORD: "old"},
    )
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={(LEGACY_DOMAIN, serial)},
        manufacturer="Kostal",
        name="Legacy inverter",
    )
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get_or_create(
        "sensor", LEGACY_DOMAIN, f"{source_entry.entry_id}_history",
        config_entry=source_entry, device_id=device.id,
        suggested_object_id="preserved_legacy_history",
    )

    with patch.object(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    ), patch.object(
        hass.config_entries, "async_unload", AsyncMock(return_value=True)
    ):
        await migrate_legacy_plenticore_entry(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
            remove_source_entry=False,
        )

    # Interim two-layer state: the device carries BOTH identifiers until cleanup runs.
    interim = device_registry.async_get(device.id)
    assert interim is not None
    assert (DOMAIN, serial) in interim.identifiers
    assert (LEGACY_DOMAIN, serial) in interim.identifiers

    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        await finalize_legacy_cleanup(
            hass,
            target_entry_id=target_entry.entry_id,
            source_entry_id=source_entry.entry_id,
        )

    # Forward-compatible end state: kostal_kore identifier only, no legacy domain.
    cleaned = device_registry.async_get(device.id)
    assert cleaned is not None
    assert (DOMAIN, serial) in cleaned.identifiers
    assert (LEGACY_DOMAIN, serial) not in cleaned.identifiers
    assert all(domain == DOMAIN for domain, _ in cleaned.identifiers)
    assert target_entry.entry_id in _config_entry_ids(cleaned)
    preserved = entity_registry.async_get(entity.entity_id)
    assert preserved is not None
    assert preserved.device_id == device.id
    assert preserved.config_entry_id == target_entry.entry_id


@pytest.mark.parametrize("operation", ["migrate", "adopt"])
async def test_migration_reuses_existing_target_device_without_losing_entities(hass, operation):
    """An already loaded KORE device must not collide with the legacy device."""
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.7"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.7"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    devices = dr.async_get(hass)
    old_device = devices.async_get_or_create(
        config_entry_id=source.entry_id, identifiers={(LEGACY_DOMAIN, "SAME-INVERTER")},
    )
    target_device = devices.async_get_or_create(
        config_entry_id=target.entry_id, identifiers={(DOMAIN, "SAME-INVERTER")},
    )
    entities = er.async_get(hass)
    old_entity = entities.async_get_or_create(
        "sensor", LEGACY_DOMAIN, f"{source.entry_id}_power",
        config_entry=source, device_id=old_device.id,
        suggested_object_id="original_power_with_history",
        disabled_by=er.RegistryEntryDisabler.USER if operation == "adopt" else None,
    )
    target_entity = entities.async_get_or_create(
        "sensor", DOMAIN, "target_only_diagnostic",
        config_entry=target, device_id=target_device.id,
    )
    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        if operation == "migrate":
            await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
        else:
            await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=False)
        await finalize_legacy_cleanup(hass, target.entry_id, source.entry_id)
    await hass.async_block_till_done()
    preserved = entities.async_get(old_entity.entity_id)
    assert preserved is not None
    assert preserved.config_entry_id == target.entry_id
    assert preserved.device_id == target_device.id
    assert preserved.disabled_by == old_entity.disabled_by
    assert entities.async_get(target_entity.entity_id) is not None
    assert devices.async_get(target_device.id) is not None
    assert devices.async_get(old_device.id) is None


@pytest.mark.parametrize("operation", ["migrate", "adopt", "cleanup"])
async def test_ambiguous_devices_are_rejected_before_any_mutation(hass, operation):
    from homeassistant.exceptions import HomeAssistantError
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.7"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.7"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    old = devices.async_get_or_create(config_entry_id=source.entry_id,
        identifiers={(LEGACY_DOMAIN,"A"),(LEGACY_DOMAIN,"B")})
    for serial in ("A","B"):
        devices.async_get_or_create(config_entry_id=target.entry_id,identifiers={(DOMAIN,serial)})
    entity = entities.async_get_or_create("sensor",LEGACY_DOMAIN,f"{source.entry_id}_power",
        config_entry=source,device_id=old.id)
    original_data, original_options = dict(target.data),dict(target.options)
    with pytest.raises(HomeAssistantError,match="multiple target devices"):
        if operation == "migrate":
            await migrate_legacy_plenticore_entry(hass,target.entry_id,source.entry_id)
        elif operation == "adopt":
            await adopt_legacy_entity_ids(hass,target.entry_id,source.entry_id,dry_run=False)
        else:
            await finalize_legacy_cleanup(hass,target.entry_id,source.entry_id)
    assert dict(target.data) == original_data and dict(target.options) == original_options
    assert entities.async_get(entity.entity_id) == entity
    assert devices.async_get(old.id) == old


@pytest.mark.parametrize("existing_target",[False,True])
async def test_cleanup_reconciles_previous_partial_device_migration(hass,existing_target):
    if not hasattr(dr.DeviceEntry,"config_entry_id"):
        pytest.skip("Regression for single-owner device registries")
    target = MockConfigEntry(domain=DOMAIN,data={CONF_HOST:"10.0.0.7"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN,data={CONF_HOST:"10.0.0.7"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    devices,entities = dr.async_get(hass),er.async_get(hass)
    old=devices.async_get_or_create(config_entry_id=source.entry_id,identifiers={(LEGACY_DOMAIN,"PARTIAL")})
    target_device=devices.async_get_or_create(config_entry_id=target.entry_id,identifiers={(DOMAIN,"PARTIAL")}) if existing_target else None
    entity=entities.async_get_or_create("sensor",LEGACY_DOMAIN,f"{source.entry_id}_power",config_entry=source,device_id=old.id)
    entities.async_update_entity(entity.entity_id,config_entry_id=target.entry_id)
    with patch.object(hass.config_entries,"async_reload",AsyncMock(return_value=True)):
        await finalize_legacy_cleanup(hass,target.entry_id,source.entry_id)
    preserved=entities.async_get(entity.entity_id)
    assert preserved is not None
    assert preserved.config_entry_id == target.entry_id
    assert preserved.device_id == (target_device.id if target_device else old.id)
    assert devices.async_get(preserved.device_id) is not None


async def _async_setup_live_legacy_sensor(hass, source, unique_id, object_id):
    """Load a stand-in legacy integration that provides one live sensor."""
    from homeassistant.components.sensor import SensorEntity
    from homeassistant.config_entries import ConfigFlow
    from pytest_homeassistant_custom_component.common import (
        MockModule,
        MockPlatform,
        mock_config_flow,
        mock_integration,
        mock_platform,
    )

    class LegacySensor(SensorEntity):
        _attr_unique_id = unique_id
        _attr_native_value = 1234

    async def async_setup_entry(hass, entry):
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
        return True

    async def async_unload_entry(hass, entry):
        return await hass.config_entries.async_unload_platforms(entry, ["sensor"])

    async def async_setup_sensor(hass, entry, async_add_entities):
        async_add_entities([LegacySensor()])

    mock_integration(
        hass,
        MockModule(
            LEGACY_DOMAIN,
            async_setup_entry=async_setup_entry,
            async_unload_entry=async_unload_entry,
        ),
        # From 2026.12 on, a core stand-in may no longer return a boolean
        built_in=False,
    )
    mock_platform(hass, f"{LEGACY_DOMAIN}.config_flow", None)
    mock_platform(hass, f"{LEGACY_DOMAIN}.sensor", MockPlatform(async_setup_entry=async_setup_sensor))
    entity = er.async_get(hass).async_get_or_create(
        "sensor", LEGACY_DOMAIN, unique_id, config_entry=source, suggested_object_id=object_id,
    )
    with mock_config_flow(LEGACY_DOMAIN, ConfigFlow):
        assert await hass.config_entries.async_setup(source.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(entity.entity_id).state == "1234"
    return entity


@pytest.mark.parametrize("operation", ["migrate", "adopt"])
async def test_rebind_moves_live_legacy_entity_onto_kore_platform(hass, operation):
    """KORE must find the legacy row by (domain, kostal_kore, unique_id) after a rebind.

    Before the fix the row kept ``platform="kostal_plenticore"``: KORE's reload
    registered a fresh ``sensor.new_dc_power`` and orphaned the legacy entity_id.
    """
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.8"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.8"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    old_entity = await _async_setup_live_legacy_sensor(
        hass, source, f"{source.entry_id}_devices:local_Dc_P", "legacy_dc_power"
    )
    rewritten_uid = f"{target.entry_id}_devices:local_Dc_P"
    entities = er.async_get(hass)
    duplicate = entities.async_get_or_create(
        "sensor", DOMAIN, rewritten_uid, config_entry=target, suggested_object_id="new_dc_power",
    )

    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        if operation == "migrate":
            result = await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
        else:
            result = await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=False)
    await hass.async_block_till_done()

    assert result.migrated_entities == 1
    assert result.removed_target_duplicates == 1
    assert result.unloaded_source_entry is True
    assert er.async_get(hass).async_get_entity_id("sensor", "kostal_kore", rewritten_uid) == old_entity.entity_id
    assert entities.async_get_entity_id("sensor", LEGACY_DOMAIN, old_entity.unique_id) is None
    rebound = entities.async_get(old_entity.entity_id)
    assert rebound.platform == DOMAIN
    assert rebound.config_entry_id == target.entry_id
    assert entities.async_get(duplicate.entity_id) is None
    # The unloaded legacy placeholder state is gone, so KORE can write its own.
    assert hass.states.get(old_entity.entity_id) is None
    # What KORE's entity platform does on reload: it must get the legacy entity_id back.
    assert entities.async_get_or_create(
        "sensor", DOMAIN, rewritten_uid, config_entry=target, suggested_object_id="new_dc_power",
    ).entity_id == old_entity.entity_id


async def test_adopt_dry_run_keeps_live_legacy_entity_untouched(hass):
    """The adopt preview must leave the loaded legacy entry, its row and state alone."""
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.9"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.9"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    old_entity = await _async_setup_live_legacy_sensor(
        hass, source, f"{source.entry_id}_power", "legacy_power_preview"
    )

    preview = await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=True)

    assert preview.migrated_entities == 1
    assert preview.unloaded_source_entry is False
    assert source.state is ConfigEntryState.LOADED
    unchanged = er.async_get(hass).async_get(old_entity.entity_id)
    assert (unchanged.platform, unchanged.config_entry_id, unchanged.unique_id) == (
        LEGACY_DOMAIN, source.entry_id, old_entity.unique_id,
    )
    assert hass.states.get(old_entity.entity_id).state == "1234"


@pytest.mark.parametrize("operation", ["migrate", "adopt"])
@pytest.mark.parametrize("failure", ["unload_failed", "still_live"])
async def test_rebind_refuses_when_legacy_entity_cannot_be_released(hass, operation, failure):
    """A failed unload or a still-live entity stops before any registry or entry change."""
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.10"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, title="legacy", data={CONF_HOST: "10.0.0.10"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    entities = er.async_get(hass)
    old_entity = entities.async_get_or_create(
        "sensor", LEGACY_DOMAIN, f"{source.entry_id}_power", config_entry=source,
    )
    duplicate = entities.async_get_or_create(
        "sensor", DOMAIN, f"{target.entry_id}_power", config_entry=target,
    )
    # A state the unload left behind that is neither unknown nor a placeholder.
    hass.states.async_set(old_entity.entity_id, "42")
    original_data = dict(target.data)

    with (
        patch.object(
            hass.config_entries, "async_unload", AsyncMock(return_value=failure == "still_live"),
        ),
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)) as reload,
        pytest.raises(HomeAssistantError, match="no entities were migrated"),
    ):
        if operation == "migrate":
            await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
        else:
            await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=False)

    reload.assert_not_awaited()
    assert entities.async_get(old_entity.entity_id) == old_entity
    assert entities.async_get(duplicate.entity_id) is not None
    assert dict(target.data) == original_data
    assert target.title != "legacy"


async def test_rebind_releases_entities_whose_state_is_unknown(hass):
    """An ``unknown`` state is accepted by HA's platform move and kept as is."""
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.11"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.11"})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    entities = er.async_get(hass)
    old_entity = entities.async_get_or_create(
        "sensor", LEGACY_DOMAIN, f"{source.entry_id}_power", config_entry=source,
    )
    hass.states.async_set(old_entity.entity_id, STATE_UNKNOWN)

    with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
        await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=False)

    assert entities.async_get_entity_id(
        "sensor", DOMAIN, f"{target.entry_id}_power"
    ) == old_entity.entity_id
    assert hass.states.get(old_entity.entity_id).state == STATE_UNKNOWN


@pytest.mark.parametrize("operation", ["migrate", "adopt", "preview"])
async def test_rebind_rejects_unique_id_owned_outside_target_entry(hass, operation):
    """A KORE row with the rewritten unique_id under another entry is never shadowed."""
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.12"})
    other_kore = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.13"})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: "10.0.0.12"})
    for entry in (target, other_kore, source):
        entry.add_to_hass(hass)
    entities = er.async_get(hass)
    old_entity = entities.async_get_or_create(
        "sensor", LEGACY_DOMAIN, "shared_serial_power", config_entry=source,
    )
    foreign = entities.async_get_or_create(
        "sensor", DOMAIN, "shared_serial_power", config_entry=other_kore,
    )

    with (
        patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)) as unload,
        pytest.raises(HomeAssistantError, match="already used by"),
    ):
        if operation == "migrate":
            await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
        else:
            await adopt_legacy_entity_ids(
                hass, target.entry_id, source.entry_id, dry_run=operation == "preview",
            )

    unload.assert_not_awaited()
    assert entities.async_get(old_entity.entity_id) == old_entity
    assert entities.async_get(foreign.entity_id) == foreign


def _legacy_pair(hass, host):
    target = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: host})
    source = MockConfigEntry(domain=LEGACY_DOMAIN, data={CONF_HOST: host})
    target.add_to_hass(hass)
    source.add_to_hass(hass)
    return target, source


async def test_rebind_only_replaces_a_duplicate_of_the_same_domain(hass):
    """A KORE number that shares the unique_id of a sensor is not its duplicate."""
    target, source = _legacy_pair(hass, "10.0.0.14")
    entities = er.async_get(hass)
    uid = f"{target.entry_id}_devices:local_Battery:MinSoc"
    legacy = entities.async_get_or_create(
        "sensor", LEGACY_DOMAIN, f"{source.entry_id}_devices:local_Battery:MinSoc",
        config_entry=source, suggested_object_id="legacy_min_soc",
    )
    sensor = entities.async_get_or_create("sensor", DOMAIN, uid, config_entry=target)
    number = entities.async_get_or_create("number", DOMAIN, uid, config_entry=target)

    pairs = discover_legacy_duplicate_entity_pairs(hass, target.entry_id, source.entry_id)
    assert [pair.new_entity_id for pair in pairs] == [sensor.entity_id]

    with (
        patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)),
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
    ):
        result = await adopt_legacy_entity_ids(
            hass, target.entry_id, source.entry_id, dry_run=False
        )

    assert result.removed_target_duplicates == 1
    assert entities.async_get(number.entity_id) == number
    assert entities.async_get(sensor.entity_id) is None
    assert entities.async_get_entity_id("sensor", DOMAIN, uid) == legacy.entity_id


async def test_rebind_rejects_two_rows_with_the_same_new_unique_id(hass):
    """Two legacy rows that end on one unique_id stop before the unload."""
    target, source = _legacy_pair(hass, "10.0.0.15")
    entities = er.async_get(hass)
    for uid in (f"{source.entry_id}_power", f"{target.entry_id}_power"):
        entities.async_get_or_create("sensor", LEGACY_DOMAIN, uid, config_entry=source)

    with (
        patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)) as unload,
        pytest.raises(HomeAssistantError, match="would both get"),
    ):
        await adopt_legacy_entity_ids(hass, target.entry_id, source.entry_id, dry_run=False)
    unload.assert_not_awaited()


@pytest.mark.parametrize("operation", ["migrate", "adopt"])
async def test_conflict_during_the_unload_loads_the_legacy_entry_again(hass, operation):
    """The plan is checked again after the unload; an abort leaves no stopped entry."""
    target, source = _legacy_pair(hass, "10.0.0.16")
    other_kore = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.17"})
    other_kore.add_to_hass(hass)
    legacy = await _async_setup_live_legacy_sensor(
        hass, source, "shared_serial_power", "legacy_shared_power"
    )
    from homeassistant.config_entries import ConfigFlow
    from pytest_homeassistant_custom_component.common import mock_config_flow

    entities = er.async_get(hass)
    original_data = dict(target.data)
    real_unload = hass.config_entries.async_unload

    async def _unload_while_kore_registers(entry_id):
        unloaded = await real_unload(entry_id)
        entities.async_get_or_create(
            "sensor", DOMAIN, "shared_serial_power", config_entry=other_kore
        )
        return unloaded

    with (
        mock_config_flow(LEGACY_DOMAIN, ConfigFlow),
        patch.object(hass.config_entries, "async_unload", _unload_while_kore_registers),
        pytest.raises(HomeAssistantError, match="already used by"),
    ):
        if operation == "migrate":
            await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
        else:
            await adopt_legacy_entity_ids(
                hass, target.entry_id, source.entry_id, dry_run=False
            )
    await hass.async_block_till_done()

    assert source.state is ConfigEntryState.LOADED
    assert hass.states.get(legacy.entity_id).state == "1234"
    assert entities.async_get(legacy.entity_id).platform == LEGACY_DOMAIN
    assert dict(target.data) == original_data


@pytest.mark.parametrize("operation", ["migrate", "adopt", "finalize"])
async def test_migration_reports_a_failed_kore_reload(hass, operation, caplog):
    """A KORE entry that stays down is an error; one that HA retries is a warning."""
    async def _run(host, state):
        target, source = _legacy_pair(hass, host)
        target.mock_state(hass, state)
        with (
            patch.object(hass.config_entries, "async_unload", AsyncMock(return_value=True)),
            patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=False)),
        ):
            if operation == "migrate":
                await migrate_legacy_plenticore_entry(hass, target.entry_id, source.entry_id)
            elif operation == "adopt":
                await adopt_legacy_entity_ids(
                    hass, target.entry_id, source.entry_id, dry_run=False
                )
            else:
                await finalize_legacy_cleanup(hass, target.entry_id, source.entry_id)

    await _run("10.0.0.18", ConfigEntryState.SETUP_RETRY)
    assert "does not answer yet" in caplog.text
    with pytest.raises(HomeAssistantError, match="could not be loaded again"):
        await _run("10.0.0.19", ConfigEntryState.FAILED_UNLOAD)
