"""Regression tests for the findings of the December 2026 code review."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HassJobType, HomeAssistant, get_hassjob_callable_job_type
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

import custom_components.kostal_kore as kore
from custom_components.kostal_kore import battery_soc_controller as soc_mod
from custom_components.kostal_kore import modbus_number, mqtt_bridge
from custom_components.kostal_kore import number as number_mod
from custom_components.kostal_kore import switch as switch_mod
from custom_components.kostal_kore.battery_reg_1038_owner import (
    OWNER_CHARGE_BLOCK,
    acquire_reg_1038_or_raise,
    release_reg_1038,
)
from custom_components.kostal_kore.const import DOMAIN
from custom_components.kostal_kore.helper import PlenticoreDataFormatter
from custom_components.kostal_kore.modbus_client import (
    ModbusConnectionError,
    ModbusTransientError,
)
from custom_components.kostal_kore.modbus_registers import (
    REG_BAT_CHARGE_DC_ABS_POWER,
    REG_BAT_MAX_CHARGE_LIMIT,
    REG_BAT_MAX_SOC,
    REG_BAT_MIN_SOC,
)
from custom_components.kostal_kore.pykoplenti import SettingsData
from Tests.test_wave9_modbus_number_coverage import _coord, _device_info

ENTRY_ID = "review"


@pytest.fixture
def entry_store(hass: HomeAssistant) -> dict:
    return hass.data.setdefault(DOMAIN, {}).setdefault(ENTRY_ID, {})


# ---------------------------------------------------------------------------
# Number entity: REG 1038 belongs to the feature that drives it
# ---------------------------------------------------------------------------


def _limit_entity(hass, coord, register=REG_BAT_MAX_CHARGE_LIMIT):
    entity = modbus_number.ModbusNumberEntity(
        coordinator=coord, register=register, name="Battery Max Charge Limit (Modbus)",
        icon="mdi:battery", min_value=0, max_value=10000, step=100, unit="W",
        device_class=None, entity_category=None, entry_id=ENTRY_ID, device_info=_device_info(),
    )
    entity.hass = hass
    return entity


async def test_charge_limit_entity_respects_the_reg_1038_owner(hass, entry_store) -> None:
    coord = _coord(data={REG_BAT_MAX_CHARGE_LIMIT.name: 9000.0})
    coord.client.read_register = AsyncMock(return_value=9000.0)
    entity = _limit_entity(hass, coord)

    acquire_reg_1038_or_raise(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    with pytest.raises(ServiceValidationError, match="Block Battery Charging"):
        await entity.async_set_native_value(9000)
    coord.async_write_register.assert_not_awaited()

    release_reg_1038(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    await entity.async_set_native_value(9000)
    coord.async_write_register.assert_awaited_once()
    # A client retry is abandoned once a feature has taken the register over.
    precondition = coord.async_write_register.await_args.kwargs["precondition"]
    assert precondition() is True
    acquire_reg_1038_or_raise(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    assert precondition() is False


async def test_other_limits_stay_writable_while_reg_1038_is_owned(hass, entry_store) -> None:
    register = modbus_number.REG_BAT_MAX_DISCHARGE_LIMIT
    coord = _coord(data={register.name: 5000.0})
    coord.client.read_register = AsyncMock(return_value=5000.0)
    acquire_reg_1038_or_raise(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    await _limit_entity(hass, coord, register).async_set_native_value(5000)
    coord.async_write_register.assert_awaited_once()


# ---------------------------------------------------------------------------
# MQTT bridge
# ---------------------------------------------------------------------------


@pytest.fixture
def mqtt(hass: HomeAssistant):
    """The MQTT integration as the bridge sees it; records what is published."""
    module = MagicMock()
    module.is_connected = MagicMock(return_value=True)
    module.async_subscribe = AsyncMock(return_value=MagicMock())
    module.published = []

    async def publish(_hass, topic, payload, *_args, **_kwargs):
        module.published.append((topic, payload))

    module.async_publish = AsyncMock(side_effect=publish)
    hass.config.components.add("mqtt")
    with patch.dict("sys.modules", {"homeassistant.components.mqtt": module}), patch(
        "homeassistant.components.mqtt", module, create=True
    ):
        yield module


def _modbus_coordinator() -> MagicMock:
    coord = MagicMock()
    coord.data = {"battery_soc": 50}
    coord.last_update_success = True
    coord.async_write_register = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord._write_audit = None
    return coord


@pytest.fixture
async def bridge(hass, mqtt, entry_store):
    result = mqtt_bridge.KostalMqttBridge(
        hass, _modbus_coordinator(), "SN", installer_access=True, entry_id=ENTRY_ID,
        soc_controller=SimpleNamespace(active=False, target_soc=None),
    )
    await result.async_start()
    yield result
    await result.async_stop()


def _written(bridge) -> list:
    return [call.args[1] for call in bridge._coordinator.async_write_register.await_args_list]


async def _settle(bridge) -> None:
    async with asyncio.timeout(5):
        while not all(task.done() for task in bridge._deferred_tasks.values()):
            await asyncio.sleep(0.01)


async def test_mqtt_last_command_wins_within_the_rate_limit(bridge, monkeypatch) -> None:
    monkeypatch.setattr(mqtt_bridge, "RATE_LIMIT_SECONDS", 0.1)
    for payload in ("5000", "3000", "0"):
        await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, payload, "test")
    assert _written(bridge) == [5000]
    await _settle(bridge)
    assert _written(bridge) == [5000, 0]
    assert bridge._rate_limited_count == 1  # 3000 was replaced


async def test_mqtt_newer_command_replaces_a_waiting_one_after_the_slot(bridge) -> None:
    """The slot is free again, but the older command has not been written yet."""
    bridge._deferred["bat_charge_dc_abs_power"] = (REG_BAT_CHARGE_DC_ABS_POWER, 5000, "old")
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "0", "new")
    await _settle(bridge)
    assert _written(bridge) == [0]


async def test_mqtt_waiting_command_is_checked_again_before_the_write(bridge, monkeypatch, hass) -> None:
    monkeypatch.setattr(mqtt_bridge, "RATE_LIMIT_SECONDS", 0.05)
    for register in (REG_BAT_CHARGE_DC_ABS_POWER, REG_BAT_MAX_CHARGE_LIMIT):
        await bridge._execute_write(register, "100", "test")
        await bridge._execute_write(register, "200", "test")
    bridge._soc_controller.active = True
    await _settle(bridge)
    assert _written(bridge) == [100, 100]

    bridge._soc_controller.active = False
    await asyncio.sleep(0.06)
    await bridge._execute_write(REG_BAT_MAX_CHARGE_LIMIT, "300", "test")
    await bridge._execute_write(REG_BAT_MAX_CHARGE_LIMIT, "400", "test")
    acquire_reg_1038_or_raise(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    await _settle(bridge)
    assert _written(bridge) == [100, 100, 300]


async def test_mqtt_stop_discards_a_waiting_command(bridge) -> None:
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "5000", "test")
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "4000", "test")
    task = bridge._deferred_tasks["bat_charge_dc_abs_power"]
    await asyncio.sleep(0)
    await bridge.async_stop()
    assert task.done()
    assert _written(bridge) == [5000]


async def test_mqtt_failed_write_does_not_use_up_the_slot(bridge) -> None:
    bridge._coordinator.async_write_register.side_effect = [ModbusTransientError("busy"), None]
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "5000", "test")
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "5000", "test")
    assert _written(bridge) == [5000, 5000]
    assert not bridge._deferred


@pytest.mark.parametrize("register", [REG_BAT_MIN_SOC, REG_BAT_MAX_SOC])
async def test_mqtt_soc_limits_have_a_range(bridge, register) -> None:
    for payload in ("4", "101", "250", "-1"):
        await bridge._execute_write(register, payload, "test")
    assert _written(bridge) == []
    await bridge._execute_write(register, "100", "test")
    assert _written(bridge) == [100]


async def test_mqtt_power_stays_unlimited(bridge) -> None:
    """Documented: the inverter limits power, KORE does not."""
    await bridge._execute_write(REG_BAT_CHARGE_DC_ABS_POWER, "-60000", "test")
    assert _written(bridge) == [-60000]


def _availability(mqtt) -> list[str]:
    return [payload for topic, payload in mqtt.published if topic.endswith("/available")]


async def test_mqtt_available_follows_the_modbus_polls(hass, bridge, mqtt) -> None:
    coord = bridge._coordinator
    assert _availability(mqtt) == ["online"]
    for success in (True, False, False, True):
        coord.last_update_success = success
        bridge._on_coordinator_update()
        await hass.async_block_till_done()
    assert _availability(mqtt) == ["online", "offline", "online"]


async def test_mqtt_bridge_started_during_an_outage_is_offline(hass, mqtt, entry_store) -> None:
    coord = _modbus_coordinator()
    coord.last_update_success = False
    coord.data = None
    bridge = mqtt_bridge.KostalMqttBridge(hass, coord, "SN", entry_id=ENTRY_ID)
    await bridge.async_start()
    await hass.async_block_till_done()
    assert _availability(mqtt)[-1] == "offline"
    await bridge.async_stop()


async def test_mqtt_slow_broker_still_gets_the_proxy_topics(hass, bridge, mqtt) -> None:
    """A poll during a publish must not abort it; the newest data follows."""
    record = mqtt.async_publish.side_effect

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.01)
        await record(*args, **kwargs)

    mqtt.async_publish.side_effect = slow
    for soc in range(51, 61):
        bridge._coordinator.data = {"battery_soc": soc}
        bridge._on_coordinator_update()
        await asyncio.sleep(0.015)
    during = [p for topic, p in mqtt.published if topic.endswith("proxy/battery_soc")]
    assert during
    await hass.async_block_till_done()
    assert [p for t, p in mqtt.published if t.endswith("proxy/battery_soc")][-1] == "60.0"


# ---------------------------------------------------------------------------
# Modbus recovery after a failed setup
# ---------------------------------------------------------------------------


def _modbus_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        entry_id="recovery", title="scb", domain=DOMAIN,
        data={"host": "192.0.2.1", "password": "pw"},
        options={"modbus_enabled": True, "modbus_port": 1502, "modbus_unit_id": 71},
    )
    entry.add_to_hass(hass)
    return entry


async def test_modbus_failure_at_setup_recovers_by_itself(
    hass, mock_plenticore_client, monkeypatch
) -> None:
    monkeypatch.setattr(kore, "MODBUS_RECOVERY_INITIAL_DELAY", 0.01, raising=False)
    entry = _modbus_entry(hass)
    client = "custom_components.kostal_kore.modbus_client.KostalModbusClient"
    with patch(f"{client}.connect", AsyncMock(side_effect=ModbusConnectionError("refused"))) as connect, \
            patch(f"{client}.detect_endianness", AsyncMock()), \
            patch(f"{client}.async_shutdown", AsyncMock()) as shutdown, \
            patch.object(hass.config_entries, "async_schedule_reload") as reload:
        assert await hass.config_entries.async_setup(entry.entry_id)
        shutdown.assert_awaited()  # the half-open client does not stay behind
        async with asyncio.timeout(5):
            while connect.await_count < 3:
                await asyncio.sleep(0.01)
        reload.assert_not_called()  # REST keeps running while Modbus is down
        connect.side_effect = None
        async with asyncio.timeout(5):
            while not reload.called:
                await asyncio.sleep(0.01)
        reload.assert_called_once_with(entry.entry_id)
        # A setup that fails again after a good probe waits longer each time.
        assert hass.data[kore.DATA_MODBUS_RECOVERY][entry.entry_id] > 0.01
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_modbus_recovery_ends_with_the_entry(hass, mock_plenticore_client, monkeypatch) -> None:
    monkeypatch.setattr(kore, "MODBUS_RECOVERY_INITIAL_DELAY", 0.05, raising=False)
    entry = _modbus_entry(hass)
    client = "custom_components.kostal_kore.modbus_client.KostalModbusClient"
    with patch(f"{client}.connect", AsyncMock(side_effect=ModbusConnectionError("refused"))) as connect:
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert await hass.config_entries.async_unload(entry.entry_id)
        count = connect.await_count
        await asyncio.sleep(0.1)
        assert connect.await_count == count


async def test_modbus_reconnect_with_an_unreadable_byte_order_is_a_failed_poll(hass) -> None:
    from custom_components.kostal_kore.modbus_coordinator import ModbusDataUpdateCoordinator

    client = MagicMock(closing=False, connected=False)
    client.connect = AsyncMock()
    client.detect_endianness = AsyncMock(side_effect=ModbusTransientError("busy"))
    coord = ModbusDataUpdateCoordinator(hass, client)
    coord._last_slow_data = {"old": 1}
    with pytest.raises(UpdateFailed, match="busy"):
        await coord._async_poll_data()
    assert coord._last_slow_data == {}


# ---------------------------------------------------------------------------
# SoC controller
# ---------------------------------------------------------------------------


async def test_soc_target_change_in_the_other_direction_continues(monkeypatch) -> None:
    """Charging to 80 % at 50 %, then target 40 %: discharge instead of "reached"."""
    monkeypatch.setattr(soc_mod.asyncio, "sleep", AsyncMock())
    ctrl = soc_mod.BatterySocController(_modbus_coordinator())
    ctrl._target_soc = 80.0
    ctrl._snapshot_limits = AsyncMock()
    ctrl._read_soc = AsyncMock(side_effect=[50.0, 50.0, 40.0])
    ctrl._read_temp = AsyncMock(return_value=20.0)
    ctrl._read_inv_state = AsyncMock(return_value=6)
    ctrl._check_setpoint_divergence = AsyncMock()
    ctrl._write_normal = AsyncMock()
    ctrl._notify = AsyncMock()

    async def charge(_power):
        ctrl._target_soc = 40.0
        return True

    ctrl._write_charge = AsyncMock(side_effect=charge)
    ctrl._write_discharge = AsyncMock(return_value=True)
    await ctrl._run_loop()
    ctrl._write_charge.assert_awaited_once()
    ctrl._write_discharge.assert_awaited_once()


async def test_soc_target_refused_by_the_register_owner_is_not_shown(hass, entry_store) -> None:
    ctrl = soc_mod.BatterySocController(_modbus_coordinator(), hass=hass, entry_id=ENTRY_ID)
    acquire_reg_1038_or_raise(hass, ENTRY_ID, OWNER_CHARGE_BLOCK)
    with pytest.raises(HomeAssistantError):
        await ctrl.set_target(60)
    assert ctrl.target_soc is None


# ---------------------------------------------------------------------------
# REST numbers and switches, energy manager state
# ---------------------------------------------------------------------------


def _setting(data_id: str, minimum: str | None = None, maximum: str | None = None) -> SettingsData:
    return SettingsData(
        min=minimum, max=maximum, default=None, access="readwrite", unit=None, id=data_id, type="byte"
    )


async def _number_entities(hass, monkeypatch, settings) -> dict[str, object]:
    entry = MockConfigEntry(domain=DOMAIN, title="scb", data={"host": "x"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        client=MagicMock(), available_modules=["devices:local"],
        device_info=DeviceInfo(identifiers={(DOMAIN, "x")}),
    )
    monkeypatch.setattr(
        number_mod, "_get_settings_data_safe", AsyncMock(return_value={"devices:local": settings})
    )
    monkeypatch.setattr(number_mod.SettingDataUpdateCoordinator, "start_fetch_data", MagicMock())
    added: list = []
    await number_mod.async_setup_entry(hass, entry, added.extend)
    return {entity.entity_description.key: entity for entity in added}


@pytest.mark.parametrize(
    ("key", "old", "new"),
    [
        ("battery_winter_min_soc", "Battery:Winter:MinSocRel", "Battery:Winter:MinSoC"),
        ("battery_esb_min_soc", "Battery:Esb:MinSocRel", "Battery:Esb:MinSoC"),
        ("battery_esb_start_soc", "Battery:Esb:StartSocRel", "Battery:Esb:StartSoC"),
        ("battery_com_monitor_time", "Battery:ComMonitorTime", "Battery:ComMonitor:Time"),
        ("energy_mgmt_bat_ctrl_power_offset", "EnergyManagement:BatCtrlPowerOffset",
         "EnergyMgmt:BatCtrl:PowerOffset"),
        ("energy_mgmt_limit_grid_supply", "EnergyManagement:LimitGridSupply",
         "EnergyMgmt:LimitGridSupply"),
        ("energy_mgmt_smart_control_fallback_max_time",
         "EnergyManagement:SmartControlFallbackMaxTime", "EnergyMgmt:SmartControl:FallbackMaxTime"),
    ],
)
async def test_renamed_settings_get_an_entity(hass, monkeypatch, key, old, new) -> None:
    from custom_components.kostal_kore.helper import is_allowed_write_target

    entity = (await _number_entities(hass, monkeypatch, [_setting(new, "5", "100")]))[key]
    assert entity.data_id == new
    assert entity.native_min_value == 5
    assert is_allowed_write_target("devices:local", new)
    # Where the original name exists, the entity and its unique ID stay as they were.
    entity = (await _number_entities(hass, monkeypatch, [_setting(old), _setting(new)]))[key]
    assert entity.data_id == old


class _ShadowCoordinator:
    """A shared settings coordinator with an inverter behind it."""

    def __init__(self, polled: str, device: str | None) -> None:
        self.data = {"devices:local": {"Generator:ShadowMgmt:Enable": polled}}
        self.device = device
        self.last_update_success = True
        self.communication_stale = False
        self.read_modify_write_lock = asyncio.Lock()
        self.async_request_refresh = AsyncMock()

    async def async_read_data(self, module_id, data_id):
        value = self.device
        await asyncio.sleep(0)
        return None if value is None else {module_id: {data_id: value}}

    async def async_write_data(self, _module_id, value):
        await asyncio.sleep(0)
        self.device = value["Generator:ShadowMgmt:Enable"]
        return True


def _shadow(coord, dc_string):
    return switch_mod.PlenticoreShadowMgmtSwitch(
        coord, dc_string, ENTRY_ID, "scb", DeviceInfo(identifiers={(DOMAIN, "x")})
    )


async def test_shadow_switches_toggled_together_keep_each_other() -> None:
    coord = _ShadowCoordinator("3", "3")
    await asyncio.gather(_shadow(coord, 0).async_turn_off(), _shadow(coord, 1).async_turn_off())
    assert coord.device == "0"


async def test_shadow_switch_uses_the_inverter_value_not_the_last_poll() -> None:
    coord = _ShadowCoordinator(polled="0", device="2")
    await _shadow(coord, 0).async_turn_on()
    assert coord.device == "3"


async def test_shadow_switch_writes_nothing_while_the_value_is_unknown() -> None:
    coord = _ShadowCoordinator("3", None)
    with pytest.raises(HomeAssistantError, match="could not be read"):
        await _shadow(coord, 0).async_turn_on()
    assert coord.device is None
    coord.communication_stale = True
    assert _shadow(coord, 0).available is False


async def test_arm_switch_expires_in_the_event_loop(hass) -> None:
    """A plain lambda is run in a worker thread, where writing the state raises."""
    plenticore = SimpleNamespace(
        arm_advanced_writes=MagicMock(), disarm_advanced_writes=MagicMock(),
        is_advanced_write_armed=True, advanced_write_arm_seconds_left=60,
    )
    entity = switch_mod.AdvancedWriteArmSwitch.__new__(switch_mod.AdvancedWriteArmSwitch)
    entity.hass = hass
    entity._plenticore = plenticore
    entity._remove_expire_listener = None
    entity.async_write_ha_state = MagicMock()
    with patch.object(switch_mod, "async_call_later") as call_later:
        await entity.async_turn_on()
    action = call_later.call_args.args[2]
    assert get_hassjob_callable_job_type(action) is HassJobType.Callback
    action(None)
    assert entity.async_write_ha_state.call_count == 2
    assert entity._remove_expire_listener is None


@pytest.mark.parametrize("value", [32, 64, 128, 256, 512])
def test_undocumented_energy_manager_states_are_not_named(value) -> None:
    assert PlenticoreDataFormatter.format_em_manager_state(str(value)) == f"Unknown EM State {value}"


def test_documented_energy_manager_states_keep_their_names() -> None:
    names = {v: PlenticoreDataFormatter.format_em_manager_state(str(v)) for v in (0, 2, 8, 16)}
    assert names == {
        0: "Idle", 2: "Emergency Battery Charge", 8: "Winter Mode Step 1", 16: "Winter Mode Step 2",
    }


async def test_a_write_the_inverter_ignored_is_a_warning(caplog) -> None:
    from custom_components.kostal_kore.coordinator import DataUpdateCoordinatorMixin

    client = MagicMock()
    client.get_setting_values = AsyncMock(return_value={"devices:local": {"Battery:MinSoc": "5"}})
    client.set_setting_values = AsyncMock()
    coord = DataUpdateCoordinatorMixin()
    coord.name = "settings"
    coord._plenticore = SimpleNamespace(client=client, hass=None, is_advanced_write_armed=False)
    with caplog.at_level(logging.WARNING):
        assert await coord.async_write_data("devices:local", {"Battery:MinSoc": "20"})
    assert "did not apply it" in caplog.text
