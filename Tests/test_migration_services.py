"""Tests for guarded migration service helpers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.kostal_kore import migration_services as migration_services_mod
from custom_components.kostal_kore.const import (
    DOMAIN,
    SERVICE_ADOPT_LEGACY_ENTITY_IDS,
    SERVICE_COPY_LEGACY_HISTORY,
)
from custom_components.kostal_kore.legacy_migration import LEGACY_DOMAIN, LegacyAdoptResult
from custom_components.kostal_kore.migration_services import (
    _build_auto_mapping,
    _copy_legacy_history,
    _copy_legacy_history_sync,
    _CopyLegacyHistoryTask,
    _detect_recorder_backend,
    _ensure_guard_confirmed,
    _get_or_init_guard,
    _get_recorder_instance,
    _handle_adopt_service,
    _handle_copy_history_service,
    _HistoryCopySummary,
    _merge_states_metadata,
    _merge_statistics_metadata,
    _merge_statistics_table,
    _normalise_mapping_rows,
    _notify,
    _resolve_target_entry_id,
    async_register_migration_services,
    async_unregister_migration_services_if_unused,
)


async def test_register_unregister_migration_services(hass: HomeAssistant) -> None:
    """Services are registered once and removable when no entries exist."""
    async_register_migration_services(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)

    async_unregister_migration_services_if_unused(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert not hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


async def test_unregister_migration_services_ignores_unloading_entry_id(
    hass: HomeAssistant,
) -> None:
    """Services should be removable even if unloading entry still exists in domain store."""
    async_register_migration_services(hass)
    hass.data.setdefault(DOMAIN, {})["entry-a"] = {"mock": True}

    async_unregister_migration_services_if_unused(hass, unloading_entry_id="entry-a")
    assert not hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert not hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


async def test_unregister_migration_services_ignores_bookkeeping_keys(
    hass: HomeAssistant,
) -> None:
    """The last unload removes the services although "_entry_lifecycle" stays."""
    async_register_migration_services(hass)
    hass.data.setdefault(DOMAIN, {})["_entry_lifecycle"] = {"entry-a": {}}
    hass.data[DOMAIN]["entry-a"] = {"mock": True}

    async_unregister_migration_services_if_unused(hass, unloading_entry_id="entry-a")
    assert not hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert not hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


async def test_unregister_migration_services_keeps_services_with_other_entries(
    hass: HomeAssistant,
) -> None:
    """Services must stay registered while other KORE runtime entries are active."""
    async_register_migration_services(hass)
    hass.data.setdefault(DOMAIN, {})["entry-a"] = {"mock": True}
    hass.data.setdefault(DOMAIN, {})["entry-b"] = {"mock": True}

    async_unregister_migration_services_if_unused(hass, unloading_entry_id="entry-a")
    assert hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


async def test_adopt_service_dry_run_calls_adopt(hass: HomeAssistant) -> None:
    """Dry-run adopt should execute immediately without confirmation challenge."""
    target_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.11"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, data={"host": "10.0.0.11"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)
    async_register_migration_services(hass)

    with (
        patch(
            "custom_components.kostal_kore.migration_services.adopt_legacy_entity_ids",
            AsyncMock(
                return_value=LegacyAdoptResult(
                    source_entry_id=source_entry.entry_id,
                    target_entry_id=target_entry.entry_id,
                    dry_run=True,
                    migrated_entities=3,
                    migrated_devices=1,
                    removed_target_duplicates=2,
                )
            ),
        ) as mock_adopt,
        patch(
            "custom_components.kostal_kore.migration_services._notify",
            AsyncMock(),
        ) as mock_notify,
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_ADOPT_LEGACY_ENTITY_IDS,
            {
                "target_entry_id": target_entry.entry_id,
                "source_entry_id": source_entry.entry_id,
                "dry_run": True,
            },
            blocking=True,
        )

    mock_adopt.assert_awaited_once()
    mock_notify.assert_awaited()


async def test_copy_service_apply_requires_guard_challenge(hass: HomeAssistant) -> None:
    """First non-dry-run copy call should only arm challenge and stop."""
    target_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.11"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, data={"host": "10.0.0.11"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)
    async_register_migration_services(hass)

    with (
        patch(
            "custom_components.kostal_kore.migration_services._copy_legacy_history",
            AsyncMock(),
        ) as mock_copy,
        patch(
            "custom_components.kostal_kore.migration_services._notify",
            AsyncMock(),
        ) as mock_notify,
    ):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_COPY_LEGACY_HISTORY,
            {
                "target_entry_id": target_entry.entry_id,
                "source_entry_id": source_entry.entry_id,
                "dry_run": False,
                "include_auto_map": False,
                "entity_map": [
                    {
                        "old_entity_id": "sensor.kostal_old_grid_power",
                        "new_entity_id": "sensor.kostal_new_grid_power",
                    }
                ],
            },
            blocking=True,
        )

    mock_copy.assert_not_awaited()
    mock_notify.assert_awaited()


def test_mapping_and_target_resolution_helpers(hass: HomeAssistant) -> None:
    """Mapping normalization and target resolution handle edge cases."""
    only_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.10"})
    only_entry.add_to_hass(hass)

    assert _resolve_target_entry_id(hass, SimpleNamespace(data={})) == only_entry.entry_id
    assert _resolve_target_entry_id(
        hass,
        SimpleNamespace(data={"target_entry_id": f"  {only_entry.entry_id}  "}),
    ) == only_entry.entry_id

    second_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.11"})
    second_entry.add_to_hass(hass)
    with pytest.raises(vol.Invalid, match="target_entry_id is required"):
        _resolve_target_entry_id(hass, SimpleNamespace(data={}))

    rows = [
        {"old_entity_id": "sensor.a", "new_entity_id": "sensor.b"},
        {"old_entity_id": "sensor.a", "new_entity_id": "sensor.b"},
        {"old_entity_id": "", "new_entity_id": "sensor.c"},
        {"old_entity_id": "sensor.same", "new_entity_id": "sensor.same"},
    ]
    assert _normalise_mapping_rows(rows) == [("sensor.a", "sensor.b")]

    with pytest.raises(vol.Invalid, match="Conflicting mapping"):
        _normalise_mapping_rows(
            [
                {"old_entity_id": "sensor.a", "new_entity_id": "sensor.x"},
                {"old_entity_id": "sensor.b", "new_entity_id": "sensor.x"},
            ]
        )

    pairs = [
        SimpleNamespace(old_entity_id="sensor.old", new_entity_id="sensor.new"),
    ]
    assert _build_auto_mapping(pairs) == [("sensor.old", "sensor.new")]


async def test_guard_confirmation_state_machine_and_payload_binding(
    hass: HomeAssistant,
) -> None:
    """The destructive-action guard covers issue, expiry, mismatch and success paths."""
    entry_id = "entry-guard"
    action = "copy_legacy_history"
    hass.data.setdefault(DOMAIN, {})[entry_id] = {}

    with (
        patch.object(migration_services_mod, "_notify", AsyncMock()) as notify_mock,
        patch.object(
            migration_services_mod,
            "generate_confirmation_code",
            return_value="ABC123",
        ),
    ):
        assert await _ensure_guard_confirmed(
            hass,
            entry_id=entry_id,
            action=action,
            dry_run=True,
            confirmation_code=None,
            final_confirm=False,
            payload_fingerprint="dry",
        )
        assert _get_or_init_guard(hass, entry_id, action)["phase"] == 0

        with patch.object(migration_services_mod.time, "monotonic", return_value=10.0):
            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code=None,
                final_confirm=False,
                payload_fingerprint="fp-1",
            )
            guard = _get_or_init_guard(hass, entry_id, action)
            assert guard["phase"] == 1
            assert guard["code"] == "ABC123"

            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="WRONG",
                final_confirm=False,
                payload_fingerprint="fp-1",
            )

            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="ABC123",
                final_confirm=False,
                payload_fingerprint="fp-1",
            )
            assert _get_or_init_guard(hass, entry_id, action)["phase"] == 2

            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="ABC123",
                final_confirm=False,
                payload_fingerprint="fp-1",
            )
            assert await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="ABC123",
                final_confirm=True,
                payload_fingerprint="fp-1",
            )
            assert _get_or_init_guard(hass, entry_id, action)["phase"] == 0

        with patch.object(migration_services_mod.time, "monotonic", return_value=20.0):
            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code=None,
                final_confirm=False,
                payload_fingerprint="fp-2",
            )
            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="ABC123",
                final_confirm=False,
                payload_fingerprint="fp-changed",
            )
            assert _get_or_init_guard(hass, entry_id, action)["phase"] == 0

        guard = _get_or_init_guard(hass, entry_id, action)
        guard.update({"phase": 1, "code": "ABC123", "expires_at": 1.0})
        with patch.object(migration_services_mod.time, "monotonic", return_value=99.0):
            assert not await _ensure_guard_confirmed(
                hass,
                entry_id=entry_id,
                action=action,
                dry_run=False,
                confirmation_code="ABC123",
                final_confirm=False,
                payload_fingerprint="fp-3",
            )
            assert _get_or_init_guard(hass, entry_id, action)["phase"] == 0

    assert notify_mock.await_count >= 1


def test_recorder_backend_and_instance_helpers(hass: HomeAssistant) -> None:
    """Recorder helper functions distinguish backend types and instance states."""
    assert _detect_recorder_backend(SimpleNamespace(db_url="sqlite:///db.sqlite")) == "sqlite"
    assert _detect_recorder_backend(SimpleNamespace(db_url="mysql://db")) == "mariadb"
    assert _detect_recorder_backend(SimpleNamespace(db_url="postgresql://db")) == "postgresql"
    assert _detect_recorder_backend(SimpleNamespace(db_url="custom://db")) == "unknown"

    hass.data.pop("recorder_instance", None)
    with pytest.raises(HomeAssistantError, match="Recorder integration is not loaded"):
        _get_recorder_instance(hass)

    hass.data["recorder_instance"] = object()
    with pytest.raises(HomeAssistantError, match="Recorder instance is not available yet"):
        _get_recorder_instance(hass)

    class DummyRecorder:
        pass

    recorder = DummyRecorder()
    hass.data["recorder_instance"] = recorder
    with patch.object(migration_services_mod, "Recorder", DummyRecorder):
        assert _get_recorder_instance(hass) is recorder


def test_history_merge_helpers_and_sync_copy_paths() -> None:
    """History merge helpers cover no-op, merge and rollback scenarios."""

    class ScalarOne:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    class Scalars:
        def __init__(self, values):
            self._values = values

        def scalars(self):
            return self._values

    session = MagicMock()
    session.execute.return_value = ScalarOne(None)
    assert _merge_states_metadata(session, old_entity_id="sensor.old", new_entity_id="sensor.new") == (0, False)

    old_meta = SimpleNamespace(metadata_id=7, entity_id="sensor.old")
    new_meta = SimpleNamespace(metadata_id=9, entity_id="sensor.new")
    query_new = MagicMock()
    query_new.filter.return_value.update.return_value = 4
    query_old = MagicMock()
    query_old.filter.return_value.update.return_value = 0
    session = MagicMock()
    session.execute.side_effect = [ScalarOne(old_meta), ScalarOne(new_meta)]
    session.query.side_effect = [query_new, query_old]
    assert _merge_states_metadata(session, old_entity_id="sensor.old", new_entity_id="sensor.new") == (4, True)
    assert old_meta.entity_id == "sensor.new"
    session.delete.assert_called_once_with(new_meta)

    session = MagicMock()
    session.execute.return_value = Scalars([])
    assert _merge_statistics_metadata(session, old_entity_id="sensor.old", new_entity_id="sensor.new") == (0, 0, False)

    old_stat = SimpleNamespace(id=1, source="rec", statistic_id="sensor.old")
    new_stat = SimpleNamespace(id=2, source="rec", statistic_id="sensor.new")
    session = MagicMock()
    session.execute.side_effect = [Scalars([old_stat]), Scalars([new_stat])]
    with patch.object(migration_services_mod, "_merge_statistics_table", side_effect=[2, 3]):
        assert _merge_statistics_metadata(
            session,
            old_entity_id="sensor.old",
            new_entity_id="sensor.new",
        ) == (2, 3, True)
    assert old_stat.statistic_id == "sensor.new"
    session.delete.assert_called_once_with(new_stat)

    recorder = MagicMock()
    session = MagicMock()
    recorder.get_session.return_value = session
    with patch.object(
        migration_services_mod,
        "_merge_states_metadata",
        side_effect=[(0, False), (1, True)],
    ), patch.object(
        migration_services_mod,
        "_merge_statistics_metadata",
        side_effect=[(0, 0, False), (2, 3, True)],
    ):
        summary = _copy_legacy_history_sync(
            recorder,
            [("sensor.a", "sensor.b"), ("sensor.c", "sensor.d")],
        )
    assert summary.applied_mappings == 1
    assert summary.statistics_rows_moved == 2
    assert summary.short_term_rows_moved == 3
    session.commit.assert_called_once()
    session.close.assert_called_once()

    recorder = MagicMock()
    session = MagicMock()
    recorder.get_session.return_value = session
    with patch.object(
        migration_services_mod,
        "_merge_states_metadata",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            _copy_legacy_history_sync(recorder, [("sensor.a", "sensor.b")])
    session.rollback.assert_called_once()
    session.close.assert_called_once()


async def test_copy_history_async_and_service_handlers_cover_remaining_paths(
    hass: HomeAssistant,
) -> None:
    """Copy/adopt service helpers cover preview, apply and fallback branches."""
    target_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.11"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, data={"host": "10.0.0.11"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    summary = _HistoryCopySummary(
        backend="sqlite",
        total_mappings=1,
        applied_mappings=1,
        states_rows_moved=2,
        statistics_rows_moved=3,
        short_term_rows_moved=4,
        meta_pairs_rebound=1,
    )

    class DummyRecorder:
        def __init__(self, db_url: str, recording: bool = True) -> None:
            self.db_url = db_url
            self.recording = recording
            self.queue_task = MagicMock(
                side_effect=lambda task: task.future.set_result(summary)
            )

    with patch.object(migration_services_mod, "Recorder", DummyRecorder):
        hass.data["recorder_instance"] = DummyRecorder("sqlite:///db.sqlite")
        assert await _copy_legacy_history(hass, mappings=[("sensor.a", "sensor.b")]) == summary
        queued = hass.data["recorder_instance"].queue_task.call_args.args[0]
        assert isinstance(queued, _CopyLegacyHistoryTask)
        assert queued.mappings == [("sensor.a", "sensor.b")]

        hass.data["recorder_instance"] = DummyRecorder("custom://db.sqlite")
        with pytest.raises(HomeAssistantError, match="Unsupported recorder backend"):
            await _copy_legacy_history(hass, mappings=[("sensor.a", "sensor.b")])

        hass.data["recorder_instance"] = DummyRecorder("sqlite:///db.sqlite", recording=False)
        with pytest.raises(HomeAssistantError, match="Recorder is not active"):
            await _copy_legacy_history(hass, mappings=[("sensor.a", "sensor.b")])

    with (
        patch.object(migration_services_mod, "_ensure_guard_confirmed", AsyncMock(return_value=True)),
        patch.object(
            migration_services_mod,
            "adopt_legacy_entity_ids",
            AsyncMock(
                return_value=LegacyAdoptResult(
                    source_entry_id=source_entry.entry_id,
                    target_entry_id=target_entry.entry_id,
                    dry_run=False,
                    migrated_entities=2,
                    migrated_devices=1,
                    removed_target_duplicates=1,
                )
            ),
        ) as adopt_mock,
        patch.object(migration_services_mod, "_notify", AsyncMock()) as notify_mock,
    ):
        await _handle_adopt_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": False,
                    "confirmation_code": "ABC123",
                    "final_confirm": True,
                }
            ),
        )
    adopt_mock.assert_awaited_once()
    notify_mock.assert_awaited()

    with patch.object(migration_services_mod, "_notify", AsyncMock()) as notify_mock:
        await _handle_copy_history_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": True,
                    "confirmation_code": None,
                    "final_confirm": False,
                    "include_auto_map": False,
                    "entity_map": [],
                }
            ),
        )
    notify_mock.assert_awaited_once()

    with (
        patch.object(migration_services_mod, "_ensure_guard_confirmed", AsyncMock(return_value=True)),
        patch.object(
            migration_services_mod,
            "discover_legacy_duplicate_entity_pairs",
            side_effect=HomeAssistantError("auto-map-failed"),
        ),
        patch.object(migration_services_mod, "Recorder", DummyRecorder),
        patch.object(migration_services_mod, "_notify", AsyncMock()) as notify_mock,
    ):
        hass.data["recorder_instance"] = DummyRecorder("sqlite:///db.sqlite")
        await _handle_copy_history_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": True,
                    "confirmation_code": None,
                    "final_confirm": False,
                    "include_auto_map": True,
                    "entity_map": [
                        {
                            "old_entity_id": "sensor.old_a",
                            "new_entity_id": "sensor.new_a",
                        }
                    ],
                }
            ),
        )
    notify_mock.assert_awaited_once()

    with (
        patch.object(migration_services_mod, "_ensure_guard_confirmed", AsyncMock(return_value=True)),
        patch.object(
            migration_services_mod,
            "_copy_legacy_history",
            AsyncMock(return_value=summary),
        ) as copy_mock,
        patch.object(migration_services_mod, "_notify", AsyncMock()) as notify_mock,
    ):
        await _handle_copy_history_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": False,
                    "confirmation_code": None,
                    "final_confirm": False,
                    "include_auto_map": False,
                    "entity_map": [
                        {
                            "old_entity_id": "sensor.old_a",
                            "new_entity_id": "sensor.new_a",
                        }
                    ],
                }
            ),
        )
    copy_mock.assert_awaited_once()
    notify_mock.assert_awaited()


def test_unregister_services_handles_non_dict_domain_store(hass: HomeAssistant) -> None:
    """Service cleanup tolerates unexpected domain-store shapes."""
    async_register_migration_services(hass)
    hass.data[DOMAIN] = "not-a-dict"
    async_unregister_migration_services_if_unused(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert not hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


def test_unregister_services_handles_missing_registrations(hass: HomeAssistant) -> None:
    """Unregister should also tolerate the case where no migration services are registered."""
    hass.data[DOMAIN] = {}
    async_unregister_migration_services_if_unused(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert not hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


async def test_remaining_helper_and_service_branches(hass: HomeAssistant) -> None:
    """Smaller helper branches cover remaining notify/merge/service registration paths."""
    with patch("homeassistant.core.ServiceRegistry.async_call", AsyncMock()) as async_call_mock:
        await _notify(hass, "notif", "Title", "Body")
    async_call_mock.assert_awaited_once()

    class ScalarOne:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    class Scalars:
        def __init__(self, values):
            self._values = values

        def scalars(self):
            return self._values

    old_meta = SimpleNamespace(metadata_id=7, entity_id="sensor.old")
    session = MagicMock()
    query_old = MagicMock()
    query_old.filter.return_value.update.return_value = 0
    session.execute.side_effect = [ScalarOne(old_meta), ScalarOne(None)]
    session.query.side_effect = [query_old]
    assert _merge_states_metadata(session, old_entity_id="sensor.old", new_entity_id="sensor.new") == (0, True)

    session = MagicMock()
    delete_query = MagicMock()
    delete_query.filter.return_value.delete.return_value = 1
    update_query = MagicMock()
    update_query.filter.return_value.update.return_value = 2
    session.execute.return_value = Scalars([1, 2])
    session.query.side_effect = [delete_query, update_query]
    assert _merge_statistics_table(
        session,
        migration_services_mod.Statistics,
        old_metadata_id=1,
        new_metadata_id=2,
    ) == 2
    session = MagicMock()
    update_only_query = MagicMock()
    update_only_query.filter.return_value.update.return_value = 3
    session.execute.return_value = Scalars([])
    session.query.return_value = update_only_query
    assert _merge_statistics_table(
        session,
        migration_services_mod.StatisticsShortTerm,
        old_metadata_id=10,
        new_metadata_id=11,
    ) == 3

    old_stat = SimpleNamespace(id=1, source="old", statistic_id="sensor.old")
    session = MagicMock()
    session.execute.side_effect = [Scalars([old_stat]), Scalars([])]
    assert _merge_statistics_metadata(session, old_entity_id="sensor.old", new_entity_id="sensor.new") == (0, 0, True)
    assert old_stat.statistic_id == "sensor.new"

    target_entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.21"})
    source_entry = MockConfigEntry(domain=LEGACY_DOMAIN, data={"host": "10.0.0.21"})
    target_entry.add_to_hass(hass)
    source_entry.add_to_hass(hass)

    with (
        patch.object(migration_services_mod, "_ensure_guard_confirmed", AsyncMock(return_value=False)),
        patch.object(migration_services_mod, "adopt_legacy_entity_ids", AsyncMock()) as adopt_mock,
    ):
        await _handle_adopt_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": False,
                    "confirmation_code": "ABC123",
                    "final_confirm": True,
                }
            ),
        )
    adopt_mock.assert_not_awaited()

    with pytest.raises(HomeAssistantError, match="auto-map failed"):
        with patch.object(
            migration_services_mod,
            "discover_legacy_duplicate_entity_pairs",
            side_effect=HomeAssistantError("auto-map failed"),
        ):
            await _handle_copy_history_service(
                hass,
                SimpleNamespace(
                    data={
                        "target_entry_id": target_entry.entry_id,
                        "source_entry_id": source_entry.entry_id,
                        "dry_run": True,
                        "confirmation_code": None,
                        "final_confirm": False,
                        "include_auto_map": True,
                        "entity_map": [],
                    }
                ),
            )

    pairs = [SimpleNamespace(old_entity_id="sensor.old", new_entity_id="sensor.new")]
    with (
        patch.object(migration_services_mod, "_ensure_guard_confirmed", AsyncMock(return_value=False)),
        patch.object(
            migration_services_mod,
            "discover_legacy_duplicate_entity_pairs",
            return_value=pairs,
        ),
    ):
        await _handle_copy_history_service(
            hass,
            SimpleNamespace(
                data={
                    "target_entry_id": target_entry.entry_id,
                    "source_entry_id": source_entry.entry_id,
                    "dry_run": False,
                    "confirmation_code": "ABC123",
                    "final_confirm": False,
                    "include_auto_map": True,
                    "entity_map": [],
                }
            ),
        )

    async_register_migration_services(hass)
    hass.services.async_remove(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)
    async_register_migration_services(hass)
    async_register_migration_services(hass)
    assert hass.services.has_service(DOMAIN, SERVICE_ADOPT_LEGACY_ENTITY_IDS)
    assert hass.services.has_service(DOMAIN, SERVICE_COPY_LEGACY_HISTORY)


# ---------------------------------------------------------------------------
# Real SQLite recorder tests — exercise the actual SQL merge logic
# ---------------------------------------------------------------------------

def _make_sqlite_session():
    """Return a (engine, Session class) pair backed by an in-memory SQLite DB."""
    from homeassistant.components.recorder.db_schema import Base
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return engine, Session


def test_merge_states_metadata_merges_old_history_into_new_entity():
    """Old StatesMeta row is renamed and its States rows all end up under new entity_id."""
    from homeassistant.components.recorder.db_schema import States, StatesMeta
    from sqlalchemy import select as sa_select

    engine, Session = _make_sqlite_session()

    with Session(engine) as session:
        old_meta = StatesMeta(entity_id="sensor.old_entity")
        new_meta = StatesMeta(entity_id="sensor.new_entity")
        session.add_all([old_meta, new_meta])
        session.flush()
        old_meta_id = old_meta.metadata_id

        session.add_all([
            States(metadata_id=old_meta_id, entity_id="sensor.old_entity"),
            States(metadata_id=new_meta.metadata_id, entity_id="sensor.new_entity"),
        ])
        session.commit()

    with Session(engine) as session:
        moved, rebound = _merge_states_metadata(
            session, old_entity_id="sensor.old_entity", new_entity_id="sensor.new_entity"
        )
        session.commit()

    with Session(engine) as session:
        metas = session.execute(sa_select(StatesMeta)).scalars().all()
        assert len(metas) == 1
        assert metas[0].entity_id == "sensor.new_entity"
        assert metas[0].metadata_id == old_meta_id

        states = session.execute(sa_select(States)).scalars().all()
        assert len(states) == 2
        assert all(s.entity_id == "sensor.new_entity" for s in states)
        assert all(s.metadata_id == old_meta_id for s in states)

    assert moved == 1
    assert rebound is True


def test_merge_states_metadata_returns_false_when_old_meta_absent():
    """Returns (0, False) immediately when the old entity has no States history at all."""
    from homeassistant.components.recorder.db_schema import States, StatesMeta
    from sqlalchemy import select as sa_select

    engine, Session = _make_sqlite_session()

    with Session(engine) as session:
        new_meta = StatesMeta(entity_id="sensor.new_entity")
        session.add(new_meta)
        session.flush()
        session.add(States(metadata_id=new_meta.metadata_id, entity_id="sensor.new_entity"))
        session.commit()

    with Session(engine) as session:
        moved, rebound = _merge_states_metadata(
            session, old_entity_id="sensor.missing", new_entity_id="sensor.new_entity"
        )
        session.commit()

    assert moved == 0
    assert rebound is False

    # new entity's history must be untouched
    with Session(engine) as session:
        assert session.execute(sa_select(StatesMeta)).scalars().one().entity_id == "sensor.new_entity"


def test_merge_statistics_metadata_merges_rows_into_new_entity():
    """Statistics rows from old metadata_id are reassigned to new entity after merge."""
    from homeassistant.components.recorder.db_schema import (
        Statistics,
        StatisticsMeta,
        StatisticsShortTerm,  # noqa: F401
    )
    from sqlalchemy import select as sa_select

    engine, Session = _make_sqlite_session()

    with Session(engine) as session:
        old_meta = StatisticsMeta(
            source="recorder",
            statistic_id="sensor.old_entity",
            unit_of_measurement="W",
            has_mean=True,
            has_sum=False,
        )
        new_meta = StatisticsMeta(
            source="recorder",
            statistic_id="sensor.new_entity",
            unit_of_measurement="W",
            has_mean=True,
            has_sum=False,
        )
        session.add_all([old_meta, new_meta])
        session.flush()
        old_meta_id = old_meta.id

        session.add_all([
            Statistics(metadata_id=old_meta_id, start_ts=1000.0),
            Statistics(metadata_id=new_meta.id, start_ts=2000.0),
        ])
        session.commit()

    with Session(engine) as session:
        stats_moved, short_term_moved, rebound = _merge_statistics_metadata(
            session, old_entity_id="sensor.old_entity", new_entity_id="sensor.new_entity"
        )
        session.commit()

    with Session(engine) as session:
        metas = session.execute(sa_select(StatisticsMeta)).scalars().all()
        assert len(metas) == 1
        assert metas[0].statistic_id == "sensor.new_entity"
        assert metas[0].id == old_meta_id

        all_stats = session.execute(sa_select(Statistics)).scalars().all()
        assert len(all_stats) == 2
        assert all(s.metadata_id == old_meta_id for s in all_stats)

    assert stats_moved == 1
    assert short_term_moved == 0
    assert rebound is True


def test_merge_statistics_metadata_skips_on_unit_mismatch():
    """Merge is skipped without corrupting either row when units differ between old and new."""
    from homeassistant.components.recorder.db_schema import StatisticsMeta
    from sqlalchemy import select as sa_select

    engine, Session = _make_sqlite_session()

    with Session(engine) as session:
        session.add_all([
            StatisticsMeta(
                source="recorder",
                statistic_id="sensor.old_entity",
                unit_of_measurement="Wh",
                has_mean=False,
                has_sum=True,
            ),
            StatisticsMeta(
                source="recorder",
                statistic_id="sensor.new_entity",
                unit_of_measurement="kWh",
                has_mean=False,
                has_sum=True,
            ),
        ])
        session.commit()

    with Session(engine) as session:
        stats_moved, short_term_moved, rebound = _merge_statistics_metadata(
            session, old_entity_id="sensor.old_entity", new_entity_id="sensor.new_entity"
        )
        session.commit()

    assert stats_moved == 0
    assert short_term_moved == 0
    assert rebound is False

    # Both metadata rows must survive intact
    with Session(engine) as session:
        ids = {m.statistic_id for m in session.execute(sa_select(StatisticsMeta)).scalars()}
    assert ids == {"sensor.old_entity", "sensor.new_entity"}


def test_merge_statistics_metadata_deduplicates_overlapping_timestamps():
    """When old and new rows share a start_ts, old row wins (new duplicate deleted)."""
    from homeassistant.components.recorder.db_schema import Statistics, StatisticsMeta
    from sqlalchemy import select as sa_select

    engine, Session = _make_sqlite_session()

    with Session(engine) as session:
        old_meta = StatisticsMeta(
            source="recorder",
            statistic_id="sensor.old_entity",
            unit_of_measurement="W",
            has_mean=True,
            has_sum=False,
        )
        new_meta = StatisticsMeta(
            source="recorder",
            statistic_id="sensor.new_entity",
            unit_of_measurement="W",
            has_mean=True,
            has_sum=False,
        )
        session.add_all([old_meta, new_meta])
        session.flush()

        # Both have a row at start_ts=1000 — old row takes priority
        session.add_all([
            Statistics(metadata_id=old_meta.id, start_ts=1000.0),
            Statistics(metadata_id=new_meta.id, start_ts=1000.0),
            Statistics(metadata_id=new_meta.id, start_ts=2000.0),
        ])
        session.commit()

    with Session(engine) as session:
        stats_moved, _, _ = _merge_statistics_metadata(
            session, old_entity_id="sensor.old_entity", new_entity_id="sensor.new_entity"
        )
        session.commit()

    with Session(engine) as session:
        remaining = session.execute(sa_select(Statistics)).scalars().all()
        # 3 inserted, 1 deleted (new's start_ts=1000 collides), 1 moved (start_ts=2000) = 2 rows
        assert len(remaining) == 2
        start_ts_values = {r.start_ts for r in remaining}
        assert start_ts_values == {1000.0, 2000.0}

    assert stats_moved == 1


def _fake_recorder_with_caches() -> SimpleNamespace:
    return SimpleNamespace(
        states_meta_manager=MagicMock(),
        states_manager=MagicMock(),
        statistics_meta_manager=MagicMock(),
    )


def _assert_caches_evicted(recorder: SimpleNamespace) -> None:
    recorder.states_meta_manager.evict_purged.assert_called_once_with(
        {"sensor.old", "sensor.new"}
    )
    recorder.states_manager.evict_purged_entity_ids.assert_called_once_with({"sensor.old"})
    recorder.statistics_meta_manager.reset.assert_called_once_with()


def test_copy_task_success_sets_result_and_evicts_caches() -> None:
    """The recorder job reports the summary and drops stale metadata ids."""
    import concurrent.futures

    recorder = _fake_recorder_with_caches()
    summary = _HistoryCopySummary(backend="sqlite", total_mappings=1)
    future: concurrent.futures.Future[_HistoryCopySummary] = concurrent.futures.Future()
    task = _CopyLegacyHistoryTask(mappings=[("sensor.old", "sensor.new")], future=future)

    with patch.object(
        migration_services_mod, "_copy_legacy_history_sync", return_value=summary
    ) as copy_mock:
        task.run(recorder)  # type: ignore[arg-type]

    copy_mock.assert_called_once_with(recorder, [("sensor.old", "sensor.new")])
    assert future.result(timeout=0) is summary
    _assert_caches_evicted(recorder)


def test_copy_task_failure_is_handed_to_caller_and_still_evicts() -> None:
    """A failed merge reaches the awaiting caller instead of the recorder loop."""
    import concurrent.futures

    recorder = _fake_recorder_with_caches()
    future: concurrent.futures.Future[_HistoryCopySummary] = concurrent.futures.Future()
    task = _CopyLegacyHistoryTask(mappings=[("sensor.old", "sensor.new")], future=future)

    with patch.object(
        migration_services_mod,
        "_copy_legacy_history_sync",
        side_effect=RuntimeError("db gone"),
    ):
        task.run(recorder)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="db gone"):
        future.result(timeout=0)
    _assert_caches_evicted(recorder)


def test_copy_task_skips_work_when_caller_cancelled() -> None:
    """A cancelled caller must not have the merge run behind its back later."""
    import concurrent.futures

    recorder = _fake_recorder_with_caches()
    future: concurrent.futures.Future[_HistoryCopySummary] = concurrent.futures.Future()
    future.cancel()
    task = _CopyLegacyHistoryTask(mappings=[("sensor.old", "sensor.new")], future=future)

    with patch.object(migration_services_mod, "_copy_legacy_history_sync") as copy_mock:
        task.run(recorder)  # type: ignore[arg-type]

    copy_mock.assert_not_called()
    recorder.statistics_meta_manager.reset.assert_not_called()
