"""The Kostal Plenticore Solar Inverter integration.

This integration provides monitoring and control capabilities for Kostal Plenticore
solar inverters through Home Assistant. It supports real-time data collection,
settings control, and calculated sensors.

Key Features:
- Real-time monitoring of power generation, consumption, and battery status
- Control of inverter settings and operating modes
- Calculated sensors for derived metrics (e.g., PV sum power, battery efficiency)
- Request deduplication and caching to reduce API load
- Comprehensive diagnostic support
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections.abc import Awaitable
from datetime import timedelta
from typing import Any, Final

from aiohttp.client_exceptions import ClientError
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .battery_chemistry import detect_chemistry
from .const import (
    CONF_ACCESS_ROLE,
    CONF_INSTALLER_ACCESS,
    CONF_KSEM_ENABLED,
    CONF_KSEM_HOST,
    CONF_KSEM_PORT,
    CONF_KSEM_UNIT_ID,
    CONF_MODBUS_ENABLED,
    CONF_MODBUS_ENDIANNESS,
    CONF_MODBUS_PORT,
    CONF_MODBUS_PROXY_BIND,
    CONF_MODBUS_PROXY_ENABLED,
    CONF_MODBUS_PROXY_PORT,
    CONF_MODBUS_UNIT_ID,
    CONF_MQTT_BRIDGE_ENABLED,
    DEFAULT_KSEM_PORT,
    DEFAULT_KSEM_UNIT_ID,
    DEFAULT_MODBUS_PORT,
    DEFAULT_MODBUS_UNIT_ID,
    DOMAIN,
)
from .coordinator import EventDataUpdateCoordinator, Plenticore, PlenticoreConfigEntry
from .degradation_tracker import DegradationTracker
from .diagnostics_engine import DiagnosticsEngine
from .fire_safety import FireSafetyMonitor
from .health_monitor import InverterHealthMonitor
from .helper import device_info_as_dict, parse_modbus_exception
from .ksem_coordinator import KsemDataUpdateCoordinator
from .longevity_advisor import LongevityAdvisor
from .migration_services import (
    async_register_migration_services,
    async_unregister_migration_services_if_unused,
)
from .modbus_client import KostalModbusClient, ModbusClientError
from .modbus_coordinator import ModbusDataUpdateCoordinator
from .mqtt_bridge import KostalMqttBridge
from .orphan_history import (
    async_register_orphan_history_services,
    async_unregister_orphan_history_services_if_unused,
)
from .pykoplenti import ApiException
from .repairs import clear_issue, create_battery_capacity_unit_migration_issue  # GEÄNDERT
from .request_scheduler import RequestScheduler
from .startup_trace import (
    SetupTrace,
    log_setup_entry_lifecycle,
    log_unload_entry_lifecycle,
)
from .write_audit import WriteAuditLog

_LOGGER = logging.getLogger(__name__)

# Platform constants
PLATFORMS: Final[list[Platform]] = [
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]

MODBUS_PLATFORMS: Final[list[Platform]] = [
    Platform.BINARY_SENSOR,
]

# Platforms that completed async_forward_entry_setups for this entry.
KEY_LOADED_PLATFORMS: Final[str] = "_loaded_platforms"

# Performance constants
SETUP_TIMEOUT_SECONDS: Final[float] = 90.0
UNLOAD_TIMEOUT_SECONDS: Final[float] = 5.0
EVENT_POLL_INTERVAL_SECONDS: Final[int] = 30

# Wait before Modbus is probed again after a failed setup, per entry ID. Kept
# outside the entry store because it must survive the reload.
DATA_MODBUS_RECOVERY: Final[str] = "kostal_kore_modbus_recovery"
MODBUS_RECOVERY_INITIAL_DELAY: Final[float] = 30.0
MODBUS_RECOVERY_MAX_DELAY: Final[float] = 1800.0

# Performance metrics constants
MEMORY_CLEANUP_MAX_MS: Final[int] = 3000


def _handle_init_error(err: Exception, operation: str) -> bool:
    """
    Handle initialization errors with appropriate logging.

    Args:
        err: Exception that occurred
        operation: Description of the operation being performed

    Returns:
        False to indicate failure
    """
    if isinstance(err, ApiException):
        modbus_err = parse_modbus_exception(err)
        _LOGGER.error("API error during %s: %s", operation, modbus_err.message)
    elif isinstance(err, TimeoutError):
        _LOGGER.warning("Timeout during %s", operation)
    elif isinstance(err, (ClientError, asyncio.TimeoutError)):
        _LOGGER.error("Network error during %s: %s", operation, err)
    else:
        _LOGGER.error("Unexpected error during %s: %s", operation, err)

    return False


def _log_setup_metrics(
    start_time: float,
    setup_success: bool,
    trace: SetupTrace | None = None,
) -> None:
    """
    Log setup performance metrics.

    Args:
        start_time: Setup start time
        setup_success: Whether setup was successful
        trace: Optional structured trace for correlated log lines
    """
    setup_time = time.time() - start_time
    if setup_success:
        if trace is not None:
            trace.info("setup completed in %.2fs", setup_time)
        else:
            _LOGGER.info("Kostal Plenticore setup completed in %.2fs", setup_time)
    else:
        if trace is not None:
            trace.warning("setup failed after %.2fs", setup_time)
        else:
            _LOGGER.warning("Kostal Plenticore setup failed after %.2fs", setup_time)


async def _async_forward_platforms_traced(
    hass: HomeAssistant,
    entry: PlenticoreConfigEntry,
    platforms: list[Platform],
    trace: SetupTrace,
    *,
    label: str,
) -> None:
    """Forward platforms one at a time so logs show which platform is slow."""
    for platform in platforms:
        trace.current_platform = platform
        platform_t0 = time.monotonic()
        trace.phase_begin(f"platform:{platform.value}", group=label)
        try:
            await hass.config_entries.async_forward_entry_setups(entry, [platform])
        except Exception:
            trace.warning(
                "platform %s failed after %.2fs (phase=%s)",
                platform.value,
                time.monotonic() - platform_t0,
                trace.current_phase,
            )
            raise
        trace.phase_end(
            f"platform:{platform.value}",
            duration_s=round(time.monotonic() - platform_t0, 2),
        )
        trace.current_platform = None


async def async_setup_entry(hass: HomeAssistant, entry: PlenticoreConfigEntry) -> bool:
    """Set up the Kostal Plenticore integration.

    Initializes the API client, authenticates with the inverter,
    and forwards platform setup (sensors, switches, numbers, selects).
    """
    start_time = time.time()
    log_setup_entry_lifecycle(
        hass,
        entry_id=entry.entry_id,
        title=entry.title,
        entry_state=entry.state,
    )
    trace = SetupTrace(entry.entry_id, entry.title)
    trace.phase_begin("setup_entry")

    request_scheduler = RequestScheduler()
    plenticore = Plenticore(hass, entry)
    plenticore._request_scheduler = request_scheduler

    trace.phase_begin("login")
    try:
        setup_success = await asyncio.wait_for(
            plenticore.async_setup(), timeout=SETUP_TIMEOUT_SECONDS
        )
    except ConfigEntryAuthFailed:
        # Wrong password: HA marks the entry SETUP_ERROR, stops retrying and
        # starts the reauth flow, which reloads the entry with the new password.
        trace.phase_end("login", success=False)
        await plenticore.async_unload()
        trace.phase_end("setup_entry", success=False, reason="ConfigEntryAuthFailed")
        _log_setup_metrics(start_time, False, trace)
        raise
    except (ConfigEntryNotReady, TimeoutError, ClientError) as err:
        # The inverter is unreachable or slow to answer (e.g. it is still booting
        # after a power cut): let Home Assistant retry instead of failing for good.
        trace.phase_end("login", success=False)
        await plenticore.async_unload()
        trace.phase_end("setup_entry", success=False, reason="ConfigEntryNotReady")
        _log_setup_metrics(start_time, False, trace)
        if isinstance(err, ConfigEntryNotReady):
            raise
        if isinstance(err, TimeoutError):
            raise ConfigEntryNotReady(
                f"Inverter did not answer within {SETUP_TIMEOUT_SECONDS:.0f}s"
            ) from err
        raise ConfigEntryNotReady(f"Inverter not reachable: {err}") from err
    except Exception as err:
        setup_success = _handle_init_error(err, "setup")
    trace.phase_end("login", success=setup_success)

    if not setup_success:
        await plenticore.async_unload()
        trace.phase_end("setup_entry", success=False)
        _log_setup_metrics(start_time, False, trace)
        return False

    # Clear both legacy (unscoped) and new (entry-scoped) issue IDs so that
    # issues created by a previous version are also dismissed after upgrade.
    for _suffix in ("auth_failed", "api_unreachable", "inverter_busy", "installer_required"):
        clear_issue(hass, _suffix)  # legacy unscoped ID
        clear_issue(hass, _suffix, entry_id=entry.entry_id)  # new scoped ID

    # One-shot migration notice for Battery Work Capacity unit (Ah -> Wh).
    # Triggered only when the entity registry still records the old "Ah" unit.
    from homeassistant.helpers import entity_registry as er
    _ent_reg = er.async_get(hass)
    _existing_id = _ent_reg.async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_devices:local:battery_WorkCapacity",
    )
    if _existing_id is not None:
        _entry_reg = _ent_reg.async_get(_existing_id)
        _effective_unit = (
            _entry_reg.unit_of_measurement if _entry_reg is not None else None
        )
        if _effective_unit == "Ah":
            create_battery_capacity_unit_migration_issue(hass, entry_id=entry.entry_id)
        else:
            clear_issue(hass, "battery_capacity_unit_migration", entry_id=entry.entry_id)
    else:
        clear_issue(hass, "battery_capacity_unit_migration", entry_id=entry.entry_id)

    entry.runtime_data = plenticore

    # Event intelligence coordinator (REST /events/latest), independent from
    # process/settings coordinators so transient event API failures don't impact
    # regular entity updates.
    event_coordinator = EventDataUpdateCoordinator(
        hass=hass,
        config_entry=entry,
        logger=_LOGGER,
        name="Event Data",
        update_interval=timedelta(seconds=EVENT_POLL_INTERVAL_SECONDS),
        plenticore=plenticore,
    )
    trace.phase_begin("event_coordinator_first_refresh")
    try:
        await event_coordinator.async_config_entry_first_refresh()
    except ConfigEntryAuthFailed:
        # The first refresh re-raises instead of starting reauth itself, and
        # this coordinator stops polling after an auth failure.
        entry.async_start_reauth(hass)
    except Exception as event_err:
        _LOGGER.debug("Initial event refresh failed (non-fatal): %s", event_err)
    trace.phase_end("event_coordinator_first_refresh")

    # Optional Modbus TCP setup
    modbus_coordinator = None
    ksem_coordinator = None
    mqtt_bridge = None
    modbus_proxy = None
    soc_controller = None
    # Default to False when the persisted flag is missing. The config flow
    # already evaluates _installer_access_from_role() and stores the result;
    # the legacy "service code present ⇒ installer access" fallback would
    # bypass that role check (e.g. USER + service code, which the wizard
    # explicitly denies). Safer to be locked out than to silently unlock
    # writes for an unknown role.
    installer_access = bool(entry.data.get(CONF_INSTALLER_ACCESS, False))
    access_role = str(entry.data.get(CONF_ACCESS_ROLE, "UNKNOWN"))
    _LOGGER.info(
        "Authenticated inverter access role: %s (installer writes: %s)",
        access_role,
        installer_access,
    )
    if entry.options.get(CONF_MODBUS_ENABLED, False):
        trace.phase_begin("modbus")
        host = entry.data[CONF_HOST]
        port = entry.options.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT)
        unit_id = entry.options.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID)
        endianness = entry.options.get(CONF_MODBUS_ENDIANNESS, "auto")

        modbus_client = KostalModbusClient(
            host=host,
            port=port,
            unit_id=unit_id,
            endianness="little" if endianness == "auto" else endianness,
            request_scheduler=request_scheduler,
        )
        modbus_coordinator = ModbusDataUpdateCoordinator(hass, modbus_client, entry_id=entry.entry_id)
        try:
            await modbus_coordinator.async_setup()
            # detect_endianness() is already called inside async_setup(),
            # no need to call it again here.
            _LOGGER.info("Modbus TCP connected to %s:%s", host, port)
        except Exception as err:
            _LOGGER.warning(
                "Modbus TCP setup failed: %s (REST API still active, "
                "retrying in the background)", err
            )
            await _await_cleanup_step(
                "Modbus coordinator shutdown", modbus_coordinator.async_shutdown()
            )
            modbus_coordinator = None
            _schedule_modbus_recovery(hass, entry, request_scheduler)
        else:
            hass.data.get(DATA_MODBUS_RECOVERY, {}).pop(entry.entry_id, None)
        trace.phase_end(
            "modbus",
            connected=modbus_coordinator is not None,
        )

        # SoC Controller (must be created before MQTT bridge + proxy for arbitration)
        if modbus_coordinator is not None:  # pragma: no cover
            from .battery_soc_controller import BatterySocController
            soc_controller = BatterySocController(modbus_coordinator, hass=hass, entry_id=entry.entry_id)

        if modbus_coordinator and entry.options.get(
            CONF_MQTT_BRIDGE_ENABLED, False
        ):
            # Extract device identifier from DeviceInfo identifiers set.
            device_id: str = str(entry.entry_id)
            for _domain, _ident in device_info_as_dict(plenticore.device_info).get("identifiers", set()):
                if _domain == DOMAIN and _ident != "unknown":
                    device_id = str(_ident)
                    break
            mqtt_bridge = KostalMqttBridge(
                hass, modbus_coordinator, str(device_id),
                soc_controller=soc_controller,
                installer_access=installer_access,
                entry_id=entry.entry_id,
            )

        if modbus_coordinator and entry.options.get(  # pragma: no cover
            CONF_MODBUS_PROXY_ENABLED, False
        ):
            from .modbus_proxy import (
                DEFAULT_PROXY_BIND,
                DEFAULT_PROXY_PORT,
                ModbusTcpProxyServer,
            )

            proxy_port = entry.options.get(CONF_MODBUS_PROXY_PORT, DEFAULT_PROXY_PORT)
            proxy_bind = str(entry.options.get(CONF_MODBUS_PROXY_BIND, DEFAULT_PROXY_BIND))
            endianness = entry.options.get(CONF_MODBUS_ENDIANNESS, "auto")
            if endianness == "auto":
                endianness = modbus_client.endianness if hasattr(modbus_client, "endianness") else "little"
            modbus_proxy = ModbusTcpProxyServer(
                modbus_coordinator,
                port=int(proxy_port),
                bind_host=proxy_bind,
                unit_id=int(entry.options.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID)),
                endianness=endianness,
                soc_controller=soc_controller,
                installer_access=installer_access,
                hass=hass,
                entry_id=entry.entry_id,
                client_timeout_s=float(entry.options.get("modbus_proxy_client_timeout_s", 0)),
            )
            try:
                await modbus_proxy.start()
            except (OSError, OverflowError) as proxy_err:
                # OverflowError: a port outside 0-65535 stored by an older
                # options flow, which did not check the range.
                _LOGGER.warning("Modbus proxy failed to start on port %s: %s", proxy_port, proxy_err)
                modbus_proxy = None

    # Optional standalone KSEM source (separate failure domain).
    if entry.options.get(CONF_KSEM_ENABLED, False):  # pragma: no cover
        trace.phase_begin("ksem")
        ksem_host = str(entry.options.get(CONF_KSEM_HOST, "")).strip() or str(
            entry.data[CONF_HOST]
        )
        ksem_port = int(entry.options.get(CONF_KSEM_PORT, DEFAULT_KSEM_PORT))
        ksem_unit_id = int(
            entry.options.get(CONF_KSEM_UNIT_ID, DEFAULT_KSEM_UNIT_ID)
        )
        ksem_coordinator = KsemDataUpdateCoordinator(
            hass=hass,
            config_entry=entry,
            host=ksem_host,
            port=ksem_port,
            unit_id=ksem_unit_id,
        )
        try:
            await ksem_coordinator.async_setup()
            await ksem_coordinator.async_config_entry_first_refresh()
            _LOGGER.info(
                "KSEM source active on %s:%s (unit %s)",
                ksem_host,
                ksem_port,
                ksem_unit_id,
            )
        except Exception as ksem_err:
            if ksem_coordinator is not None:
                try:
                    await ksem_coordinator.async_shutdown()
                except Exception as shutdown_err:
                    _LOGGER.debug(
                        "KSEM cleanup after setup failure also failed: %s", shutdown_err
                    )
            _LOGGER.warning(
                "KSEM setup failed (%s:%s, unit %s): %s",
                ksem_host,
                ksem_port,
                ksem_unit_id,
                ksem_err,
            )
            ksem_coordinator = None
        trace.phase_end("ksem", active=ksem_coordinator is not None)

    # Health + Fire Safety + Degradation monitors
    health_monitor = None
    fire_safety = None
    degradation_tracker = None
    battery_soh_calc = None
    if modbus_coordinator is not None:
        num_bi = 0
        _bi_raw = modbus_coordinator.device_info_data.get("num_bidirectional")
        if _bi_raw is not None:  # pragma: no cover
            try:
                num_bi = int(_bi_raw)
            except (TypeError, ValueError):
                pass
        health_monitor = InverterHealthMonitor(num_bidirectional=num_bi)
        fire_safety = FireSafetyMonitor(num_bidirectional=num_bi)
        degradation_tracker = DegradationTracker()
        from .battery_soh_calculator import BatterySohCalculator
        battery_soh_calc = BatterySohCalculator(
            hass,
            f"kostal_kore_battery_soh_{entry.entry_id}",
        )
        await battery_soh_calc.async_load()
        _clear_sent: dict[str, bool] = {"value": False}

        modbus_coordinator._health_monitor = health_monitor
        # Await restore synchronously so the listener registered below cannot
        # observe a partially-restored isolation deque. The task-based form
        # had a race where the first coordinator update arrived before the
        # restore coroutine ran.
        await modbus_coordinator._restore_isolation_sample()

        @callback
        def _feed_health_data() -> None:  # pragma: no cover
            data = modbus_coordinator.data
            if not data:
                health_monitor.invalidate_isolation_measurement()
            else:
                from .modbus_registers import REG_ISOLATION_RESISTANCE
                health_monitor.update_from_modbus(
                    data,
                    isolation_current=(modbus_coordinator.last_update_success
                                       and REG_ISOLATION_RESISTANCE.address not in getattr(
                                           modbus_coordinator.client, "retained_quality_addresses", ()
                                       )),
                )
                degradation_tracker.update_from_modbus(data)
                if battery_soh_calc.update_from_modbus(data):
                    battery_soh_calc.schedule_save()
                iso_current = health_monitor.get_isolation_resistance_ohm()
                if iso_current is not None:
                    hass.async_create_task(
                        modbus_coordinator._save_isolation_sample(iso_current)
                    )
                new_alerts = fire_safety.analyze(data)
                if new_alerts:
                    _clear_sent["value"] = False
                    from .notifications import notify_safety_alert, notify_safety_clear
                    for alert in new_alerts:
                        hass.async_create_task(
                            notify_safety_alert(
                                hass, alert.risk_level, alert.title,
                                alert.detail, alert.action,
                                entry_id=entry.entry_id,
                                category=getattr(alert, "category", ""),
                            )
                        )
                elif fire_safety.alert_count == 0 and fire_safety._total_polls > 0:
                    if not _clear_sent["value"]:
                        _clear_sent["value"] = True
                        from .notifications import notify_safety_clear
                        hass.async_create_task(notify_safety_clear(hass, entry_id=entry.entry_id))

        # Defer subscription until platform setup succeeds (below) so a
        # ConfigEntryNotReady rollback does not leave a listener firing on a
        # coordinator that is being shut down.
        _feed_health_listener = _feed_health_data
        fire_safety._total_polls = 0
    else:
        _feed_health_listener = None

    diagnostics_engine = None
    longevity_advisor = None
    if health_monitor is not None and fire_safety is not None:
        diagnostics_engine = DiagnosticsEngine(health_monitor, fire_safety)
        bat_type = modbus_coordinator.device_info_data.get("battery_type") if modbus_coordinator else None
        bat_type_int = None  # pragma: no cover
        if bat_type is not None:  # pragma: no cover
            try:
                bat_type_int = int(bat_type)
            except (TypeError, ValueError):
                pass
        bat_thresholds = detect_chemistry(bat_type_int)
        longevity_advisor = LongevityAdvisor(health_monitor, bat_thresholds)
        _LOGGER.info("Battery chemistry: %s (%s)", bat_thresholds.chemistry, bat_thresholds.chemistry_full)

    write_audit = WriteAuditLog()
    if modbus_coordinator is not None:
        modbus_coordinator._write_audit = write_audit

    # Pre-instantiate the Grid Feed-In Limiter switch BEFORE forwarding platform
    # setup. number.py and switch.py both reach for this object, and platform
    # setup runs them concurrently — without pre-instantiation the number
    # platform raced ahead of the switch platform and found "grid_feedin_limiter"
    # missing, silently dropping the FeedInLimitNumber entity.
    grid_feedin_limiter = None
    if modbus_coordinator is not None and entry.options.get(CONF_MODBUS_ENABLED, False):
        try:
            from .grid_charge_limiter import GridFeedInLimiterSwitch
            grid_feedin_limiter = GridFeedInLimiterSwitch(
                modbus_coordinator, entry.entry_id, plenticore.device_info, hass=hass,
            )
        except Exception as err:  # pragma: no cover
            _LOGGER.error("Could not pre-instantiate Grid Feed-In Limiter: %s", err)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        KEY_LOADED_PLATFORMS: [],
        "_setup_trace": trace,
        "modbus_coordinator": modbus_coordinator,
        "ksem_coordinator": ksem_coordinator,
        "event_coordinator": event_coordinator,
        "mqtt_bridge": mqtt_bridge,
        "modbus_proxy": modbus_proxy if modbus_coordinator is not None else None,
        "health_monitor": health_monitor,
        "fire_safety": fire_safety,
        "degradation_tracker": degradation_tracker,
        "battery_soh_calc": battery_soh_calc,
        "grid_feedin_limiter": grid_feedin_limiter,
        "diagnostics_engine": diagnostics_engine,
        "longevity_advisor": longevity_advisor,
        "request_scheduler": request_scheduler,
        "soc_controller": soc_controller,
        "num_bidirectional": num_bi if modbus_coordinator is not None else 0,
        "write_audit": write_audit,
    }
    entry_store = hass.data[DOMAIN][entry.entry_id]
    if battery_soh_calc is not None:
        battery_soh_calc.register_stop_listener()
        entry.async_on_unload(battery_soh_calc.cancel_pending_save)

    # Start the optional MQTT bridge only after it is registered in entry_store,
    # so a failure in any later setup step — or an unload while the bridge is in
    # its self-healing retry loop — can always reach and cancel its background
    # retry task via _rollback_setup() / async_unload_entry(). async_start()
    # itself self-heals broker errors in the background; this guard additionally
    # swallows any unexpected error so the integration setup still proceeds
    # without the optional bridge.
    if mqtt_bridge is not None:
        try:
            await mqtt_bridge.async_start()
        except Exception:  # noqa: BLE001 - optional bridge must not break setup
            _LOGGER.exception("MQTT bridge failed to start; continuing without it.")

    trace.phase_begin("platform_forward", platforms=[p.value for p in PLATFORMS])
    try:
        await _async_forward_platforms_traced(
            hass, entry, list(PLATFORMS), trace, label="main"
        )
        entry_store[KEY_LOADED_PLATFORMS].extend(PLATFORMS)
        if modbus_coordinator is not None:
            # Modbus platforms expose fire-safety and health binary sensors,
            # so a silent skip would hide critical safety entities. Surface
            # the failure as ConfigEntryNotReady so HA can retry, instead of
            # returning True with the binary-sensor platform missing.
            try:
                await _async_forward_platforms_traced(
                    hass, entry, list(MODBUS_PLATFORMS), trace, label="modbus"
                )
                entry_store[KEY_LOADED_PLATFORMS].extend(MODBUS_PLATFORMS)
            except Exception as modbus_err:
                trace.warning(
                    "Modbus platform setup failed - safety binary sensors missing: %s",
                    modbus_err,
                )
                _LOGGER.error(
                    "Modbus platform setup failed - safety binary sensors will be missing: %s",
                    modbus_err,
                )
                raise ConfigEntryNotReady(
                    f"Modbus platform setup failed: {modbus_err}"
                ) from modbus_err
        await plenticore.async_finish_rest_setup()
        trace.phase_end("platform_forward")
    except ConfigEntryNotReady:
        trace.warning(
            "ConfigEntryNotReady during platform forward (last_platform=%s, phase=%s)",
            trace.current_platform,
            trace.current_phase,
        )
        # Let HA retry; still roll back the runtime objects we started.
        await _rollback_setup(hass, entry, plenticore)
        trace.phase_end("setup_entry", success=False, reason="ConfigEntryNotReady")
        _log_setup_metrics(start_time, False, trace)
        raise
    except Exception as err:
        trace.warning(
            "platform forward failed (last_platform=%s): %s",
            trace.current_platform,
            err,
        )
        _handle_init_error(err, "platform setup")
        # Rollback runtime objects that were started before platform forwarding
        await _rollback_setup(hass, entry, plenticore)
        trace.phase_end("setup_entry", success=False)
        _log_setup_metrics(start_time, False, trace)
        return False

    if _feed_health_listener is not None and modbus_coordinator is not None:
        _unsub_health = modbus_coordinator.async_add_listener(_feed_health_listener)
        entry.async_on_unload(_unsub_health)

    async_register_migration_services(hass)
    async_register_orphan_history_services(hass)
    from .diagnostics import async_register_debug_bundle_service
    async_register_debug_bundle_service(hass)
    from .entity_registry_helpers import run_post_setup_entity_registry_maintenance

    run_post_setup_entity_registry_maintenance(hass, entry)
    trace.phase_end("setup_entry", success=True)
    _log_setup_metrics(start_time, True, trace)
    return True


def _platforms_to_unload(entry_data: dict[str, object]) -> list[Platform]:
    """Return platforms that completed setup; tolerate missing tracking in tests."""
    loaded = entry_data.get(KEY_LOADED_PLATFORMS)
    if isinstance(loaded, list):
        return loaded
    # Legacy / test path: no tracking present. Assume PLATFORMS were forwarded
    # and include MODBUS_PLATFORMS only when a modbus coordinator exists.
    platforms: list[Platform] = list(PLATFORMS)
    if entry_data.get("modbus_coordinator") is not None:
        platforms = list(MODBUS_PLATFORMS) + platforms
    return platforms


async def _async_unload_loaded_platforms(
    hass: HomeAssistant,
    entry: PlenticoreConfigEntry,
    loaded: list[Platform],
) -> bool:
    """Unload only platforms that were forwarded; skip HA 'never loaded' races."""
    if not loaded:
        return True
    modbus_loaded = [p for p in MODBUS_PLATFORMS if p in loaded]
    main_loaded = [p for p in PLATFORMS if p in loaded]
    unload_ok = True
    for platforms in (modbus_loaded, main_loaded):
        if not platforms:
            continue
        try:
            unload_ok = (
                await hass.config_entries.async_unload_platforms(entry, platforms)
                and unload_ok
            )
        except ValueError as err:
            # HA can race "Config entry was never loaded!" during reload cycles
            # where the platform was forwarded earlier but already torn down by
            # HA's own machinery. Tolerate that exact message and keep going.
            if "never loaded" not in str(err).lower():
                raise
            _LOGGER.debug(
                "Skipped unload of %s for %s (platform not registered with HA)",
                platforms,
                entry.title,
            )
    return unload_ok


async def _release_reg_1038_features(entry_data: dict[str, Any]) -> None:
    """Let the switches that hold REG 1038 restore it while Modbus is open.

    Their own removal runs only after the coordinator has closed the client,
    so a restore written there never reaches the inverter.
    """
    for key, label in (
        ("charge_block_switch", "Charge block restore"),
        ("grid_feedin_limiter", "Grid feed-in limiter restore"),
    ):
        feature = entry_data.get(key)
        release = getattr(feature, "async_release_for_unload", None)
        if release is not None:
            await _await_cleanup_step(label, release())


async def _rollback_setup(
    hass: HomeAssistant,
    entry: PlenticoreConfigEntry,
    plenticore: Plenticore,
) -> None:
    """Clean up runtime objects after a failed platform-forwarding attempt."""
    plenticore._rest_setup_complete = False
    entry_data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, {})
    loaded = _platforms_to_unload(entry_data)
    proxy = entry_data.get("modbus_proxy")
    if proxy:
        await _await_cleanup_step("Modbus proxy stop", proxy.stop())
    mqtt = entry_data.get("mqtt_bridge")
    if mqtt:
        await _await_cleanup_step("MQTT bridge stop", mqtt.async_stop())
    # Coordinators that may have started background polling / TCP connections
    # before the platform forward failed must be shut down too — leaving them
    # running creates zombie tasks that keep talking to the inverter until
    # HA is restarted.
    soc_ctrl = entry_data.get("soc_controller")
    if soc_ctrl:
        await _await_cleanup_step("SoC controller stop", soc_ctrl.stop())
    modbus_coordinator = entry_data.get("modbus_coordinator")
    if modbus_coordinator is not None:
        await _await_cleanup_step(
            "Modbus coordinator shutdown", modbus_coordinator.async_shutdown()
        )
    ksem_coordinator = entry_data.get("ksem_coordinator")
    if ksem_coordinator is not None:
        await _await_cleanup_step(
            "KSEM coordinator shutdown", ksem_coordinator.async_shutdown()
        )
    event_coordinator = entry_data.get("event_coordinator")
    if event_coordinator is not None:
        await _await_cleanup_step(
            "Event coordinator shutdown", event_coordinator.async_shutdown()
        )
    battery_soh_calc = entry_data.get("battery_soh_calc")
    if battery_soh_calc is not None:
        await _await_cleanup_step("Battery SoH persistence", battery_soh_calc.async_shutdown())
    if loaded:
        await _async_unload_loaded_platforms(hass, entry, loaded)
    await plenticore.async_unload()
    _LOGGER.warning("Rolled back partial setup for %s", entry.title)


def _log_unload_caller(
    hass: HomeAssistant, trace: SetupTrace, entry: PlenticoreConfigEntry
) -> None:
    """Log who triggered async_unload_entry so reload loops can be diagnosed.

    HA does not log who calls async_unload internally — by the time we land
    here, the only signal is "unload starts". This dumps the asyncio task
    name and the most recent non-stdlib frames so an external caller (options
    update, entity-registry change, HACS, foreign integration) is identifiable
    from the log alone.
    """
    try:
        task = asyncio.current_task()
        task_name = task.get_name() if task is not None else "?"
    except RuntimeError:  # pragma: no cover - no running loop
        task_name = "?"
    frames: list[traceback.FrameSummary] = []
    try:
        frames = list(traceback.extract_stack())
    except Exception:  # pragma: no cover - defensive
        pass
    # Skip our own frame and frames inside this module; keep the next ~10 outer
    # frames so HA's call-chain (config_entries.async_unload → reload → …) is
    # visible. Skip stdlib asyncio internals to keep the log readable.
    interesting: list[str] = []
    for frame in reversed(frames[:-1]):
        if frame.filename.endswith("/__init__.py") and "kostal_kore" in frame.filename:
            continue
        if "/asyncio/" in frame.filename and frame.name in {"_run", "run", "_step", "__step"}:
            continue
        interesting.append(f"{frame.filename}:{frame.lineno} in {frame.name}")
        if len(interesting) >= 10:
            break
    stack_text = " <- ".join(interesting) if interesting else "<empty>"
    if "_async_handle_reload" in stack_text or "async_schedule_reload" in stack_text:
        from .startup_trace import _lifecycle_stats, mark_lifecycle_reload_source

        stats = _lifecycle_stats(hass, entry.entry_id)
        kore_source = stats.get("last_reload_source")
        if kore_source is None:
            mark_lifecycle_reload_source(
                hass,
                entry.entry_id,
                "ha_core:entity_registry_disabled_by",
            )
            trace.warning(
                "unload triggered by HA Core reload (not KORE): task=%s, "
                "entry_state=%s — likely entity_registry disabled_by change "
                "(30s debounce). caller_stack=%s",
                task_name,
                entry.state,
                stack_text,
            )
        else:
            trace.info(
                "unload via HA Core reload chain (KORE source already set): "
                "task=%s, entry_state=%s, reload_source=%r, caller_stack=%s",
                task_name,
                entry.state,
                kore_source,
                stack_text,
            )
    else:
        trace.info(
            "unload triggered (task=%s, entry_state=%s, caller_stack=%s)",
            task_name,
            entry.state,
            stack_text,
        )


async def _await_cleanup_step(
    label: str,
    step: Awaitable[object],
    *,
    timeout: float = UNLOAD_TIMEOUT_SECONDS,
) -> None:
    """Await a cleanup coroutine with timeout protection."""
    try:
        await asyncio.wait_for(step, timeout=timeout)
    except asyncio.TimeoutError:
        _LOGGER.warning("%s timed out after %.1fs during unload", label, timeout)
    except Exception as err:  # pragma: no cover - defensive logging
        _LOGGER.debug("%s failed during unload: %s", label, err)


def _schedule_modbus_recovery(
    hass: HomeAssistant,
    entry: PlenticoreConfigEntry,
    request_scheduler: RequestScheduler,
) -> None:
    """Reload the entry once Modbus answers after a failed setup.

    Everything built on Modbus (entities, MQTT bridge, proxy) is created during
    setup, so it takes a reload to bring it back. The wait survives that reload
    in ``hass.data`` and keeps growing, so an inverter that answers the probe but
    fails the setup again does not cause a reload loop.
    """
    delays: dict[str, float] = hass.data.setdefault(DATA_MODBUS_RECOVERY, {})

    async def _recover() -> None:
        while True:
            delay = delays.get(entry.entry_id, MODBUS_RECOVERY_INITIAL_DELAY)
            delays[entry.entry_id] = min(delay * 2, MODBUS_RECOVERY_MAX_DELAY)
            await asyncio.sleep(delay)
            probe = KostalModbusClient(
                host=entry.data[CONF_HOST],
                port=entry.options.get(CONF_MODBUS_PORT, DEFAULT_MODBUS_PORT),
                unit_id=entry.options.get(CONF_MODBUS_UNIT_ID, DEFAULT_MODBUS_UNIT_ID),
                request_scheduler=request_scheduler,
            )
            try:
                await probe.connect()
                await probe.detect_endianness()
            except Exception as err:
                _LOGGER.debug("Modbus TCP still not available: %s", err)
                continue
            finally:
                await probe.async_shutdown()
            _LOGGER.info("Modbus TCP answers again, reloading the integration")
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return

    entry.async_create_background_task(
        hass, _recover(), "kostal_kore_modbus_recovery"
    )


async def async_unload_entry(hass: HomeAssistant, entry: PlenticoreConfigEntry) -> bool:
    """Unload the Kostal Plenticore integration with graceful cleanup."""
    start_time = time.time()

    # Read entry_data WITHOUT popping. The platform unload below uses these
    # references (entities call coordinator.async_remove_listener etc.), and
    # if platform unload fails HA will retry — leaving the store intact lets
    # the retry find the same coordinator instances instead of building new
    # zombies on top of half-stopped ones.
    log_unload_entry_lifecycle(
        hass,
        entry_id=entry.entry_id,
        title=entry.title,
        entry_state=entry.state,
    )
    domain_store = hass.data.get(DOMAIN, {})
    entry_data = domain_store.get(entry.entry_id, {})
    trace_obj = entry_data.get("_setup_trace")
    trace = trace_obj if isinstance(trace_obj, SetupTrace) else SetupTrace(
        entry.entry_id, entry.title
    )
    # Capture caller context so the reload loop can be traced back to its
    # actual trigger (options update, entity-registry change, service call,
    # external reload) instead of just seeing "unload begins" every cycle.
    _log_unload_caller(hass, trace, entry)
    trace.phase_begin("unload_entry")
    loaded = _platforms_to_unload(entry_data)
    trace.info("unload platforms: %s", [p.value for p in loaded])
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        runtime._rest_setup_complete = False

    # Stop Modbus consumers before tearing down the shared client/coordinator.
    # SoC/grid limiter may still write registers; stopping them first prevents
    # write attempts against a half-closed client. Then shut the coordinator
    # down (closes TCP) so HA does not log "refresh did not complete in time"
    # while platform entities unload.
    soc_ctrl = entry_data.get("soc_controller")
    if soc_ctrl:  # pragma: no cover
        await _await_cleanup_step("SoC controller stop", soc_ctrl.stop())
    await _release_reg_1038_features(entry_data)
    modbus_proxy = entry_data.get("modbus_proxy")
    if modbus_proxy:  # pragma: no cover
        await _await_cleanup_step("Modbus proxy stop", modbus_proxy.stop())
    mqtt_bridge = entry_data.get("mqtt_bridge")
    if mqtt_bridge:
        await _await_cleanup_step("MQTT bridge stop", mqtt_bridge.async_stop())
    modbus_coordinator = entry_data.get("modbus_coordinator")
    if modbus_coordinator:
        modbus_coordinator._shutting_down = True
        await _await_cleanup_step(
            "Modbus coordinator shutdown", modbus_coordinator.async_shutdown()
        )

    battery_soh_calc = entry_data.get("battery_soh_calc")
    if battery_soh_calc is not None:
        await _await_cleanup_step("Battery SoH persistence", battery_soh_calc.async_shutdown())

    # Tear down entity platforms while coordinators are stopped or idle -
    # entities call coordinator.async_remove_listener during their teardown.
    trace.log_unload_phase("entity_platforms")
    unload_ok = await _async_unload_loaded_platforms(hass, entry, loaded)
    trace.log_unload_phase("entity_platforms", ok=unload_ok)
    ksem_coordinator = entry_data.get("ksem_coordinator")
    if ksem_coordinator:  # pragma: no cover
        await _await_cleanup_step(
            "KSEM coordinator shutdown", ksem_coordinator.async_shutdown()
        )
    # Mirror _rollback_setup: explicitly stop the event coordinator's polling
    # so a reload race cannot leave a zombie task talking to the inverter
    # while platform entities are torn down.
    event_coordinator = entry_data.get("event_coordinator")
    if event_coordinator is not None:
        await _await_cleanup_step(
            "Event coordinator shutdown", event_coordinator.async_shutdown()
        )

    if unload_ok:
        # Only drop the entry store once every platform has unloaded; on
        # failure HA can retry and find the same in-flight objects.
        domain_store.pop(entry.entry_id, None)
        try:
            await asyncio.wait_for(
                entry.runtime_data.async_unload(), timeout=UNLOAD_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            _LOGGER.warning("Timeout during inverter logout")
        except ApiException as err:
            _LOGGER.error("Error logging out from inverter: %s", err)
        except Exception as err:
            _LOGGER.error("Unexpected error during inverter logout: %s", err)

    cleanup_time = time.time() - start_time
    if cleanup_time > MEMORY_CLEANUP_MAX_MS / 1000:
        _LOGGER.warning(
            "Cleanup took %.2fs (expected < %.1fs)",
            cleanup_time,
            MEMORY_CLEANUP_MAX_MS / 1000,
        )

    async_unregister_migration_services_if_unused(
        hass,
        unloading_entry_id=entry.entry_id,
    )
    async_unregister_orphan_history_services_if_unused(
        hass,
        unloading_entry_id=entry.entry_id,
    )
    from .diagnostics import async_unregister_debug_bundle_service_if_unused
    async_unregister_debug_bundle_service_if_unused(hass)
    trace.phase_end("unload_entry", success=unload_ok, duration_s=round(time.time() - start_time, 2))
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: PlenticoreConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Refuse to remove the primary inverter device while the entry is active.

    HA exposes a "Delete device" button on every device tile. For this
    integration, the primary device IS the config entry's representation —
    removing it while the entry is loaded leaves orphan entities and a
    confusing UI. Stale auxiliary devices (e.g. legacy duplicates from older
    versions) remain removable.
    """
    plenticore = getattr(config_entry, "runtime_data", None)
    if plenticore is None:
        # Entry unloaded or never set up — let HA clean up.
        return True

    primary_id: str | None = None
    try:
        primary_id = plenticore._get_persistent_device_id()  # noqa: SLF001
    except Exception:  # noqa: BLE001 – defensive; do not block UI on lookup
        primary_id = None

    if primary_id is None:
        # The entry is loaded (runtime_data is set) but we cannot identify
        # the primary device. Refuse the deletion: allowing it here would
        # let a transient registry / lookup hiccup wipe the user's main
        # inverter tile and leave orphan entities behind. The user can
        # still remove the integration via "Delete config entry".
        _LOGGER.warning(
            "Refusing device removal for active entry %s: primary device id lookup failed",
            config_entry.entry_id,
        )
        return False

    for domain, identifier in device_entry.identifiers:
        if domain == DOMAIN and identifier == primary_id:
            return False
    return True
