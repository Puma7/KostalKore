"""DataUpdateCoordinator for Kostal Plenticore Modbus polling.

Periodically reads monitoring registers from the inverter via Modbus TCP
and provides the data to HA entities and the optional MQTT bridge.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Final

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .communication import CommunicationState
from .modbus_client import (
    KostalModbusClient,
    ModbusClientError,
    ModbusConnectionError,
    ModbusPermanentError,  # noqa: F401
    ModbusShutdownAbort,
    ModbusTransientError,  # noqa: F401
    is_transient_failure,
)
from .modbus_registers import (
    ALL_REGISTERS,  # noqa: F401
    CONTROL_READBACK_REGISTERS,
    MONITORING_REGISTERS,
    REG_BATTERY_MGMT_MODE,
    REG_BATTERY_TYPE,
    REG_INVERTER_MAX_POWER,
    REG_INVERTER_STATE,
    REG_NUM_BIDIRECTIONAL,
    REG_NUM_PV_STRINGS,
    REG_PRODUCT_NAME,
    REG_SERIAL_NUMBER,
    REG_SW_VERSION,
    REGISTER_BY_ADDRESS,
    REGISTER_BY_NAME,
    Access,
    DataType,
    ModbusRegister,
    RegisterGroup,
)

_LOGGER: Final = logging.getLogger(__name__)

FAST_POLL_INTERVAL: Final[timedelta] = timedelta(seconds=5)
SLOW_POLL_INTERVAL: Final[timedelta] = timedelta(seconds=30)
DEVICE_INFO_POLL_INTERVAL: Final[timedelta] = timedelta(minutes=5)
CAPABILITY_STORE_VERSION: Final[int] = 1

FAST_GROUPS: Final[frozenset[RegisterGroup]] = frozenset({
    RegisterGroup.POWER,
    RegisterGroup.PHASE,
    RegisterGroup.BATTERY,
    RegisterGroup.POWERMETER,
})

SLOW_GROUPS: Final[frozenset[RegisterGroup]] = frozenset({
    RegisterGroup.ENERGY,
    RegisterGroup.CONTROL,
    RegisterGroup.BATTERY_MGMT,
    RegisterGroup.BATTERY_LIMIT_G3,
    RegisterGroup.IO_BOARD,
})

# Readings that cannot be 0 while a grid-tied inverter keeps answering. A 0 in
# a poll that also saw "Server device failure" is a read fault, not a value.
IMPLAUSIBLE_ZERO_ON_DEVICE_FAILURE: Final[tuple[str, ...]] = (
    "grid_frequency", "phase1_voltage", "phase2_voltage", "phase3_voltage", "battery_soc",
)
# A 0 that persists across more device-failure polls than this is passed on:
# a real grid outage can coincide with 0x04 answers and must still be seen.
MAX_CONSECUTIVE_ZERO_DROPS: Final[int] = 2

# Data types the Modbus client encodes via int() (truncation). A commanded
# value is normalized the same way before caching so the reported value can
# never differ from what the inverter actually received.
_INTEGER_WRITE_DATA_TYPES: Final[frozenset[DataType]] = frozenset({
    DataType.UINT16,
    DataType.SINT16,
    DataType.UINT32,
    DataType.SINT32,
    DataType.UINT8,
})


class ModbusDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that polls Kostal Plenticore registers via Modbus TCP.

    Data is returned as a flat dict mapping register name → decoded value.
    Write operations are exposed for control registers.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        client: KostalModbusClient,
        update_interval: timedelta = FAST_POLL_INTERVAL,
        *,
        entry_id: str = "",
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Kostal Modbus",
            update_interval=update_interval,
        )
        self._client = client
        self._slow_tick = 5  # Read the inverter's settings on the first refresh.
        self._device_info_tick = 0
        self._device_info: dict[str, Any] = {}
        self._last_slow_data: dict[str, Any] = {}
        self._slow_poll_stale: bool = False
        self._update_count: int = 0
        self._fast_error_count: int = 0
        self._last_slow_ts: float = 0.0
        self._write_audit: Any | None = None  # injected after init (WriteAuditLog)
        self._capability_store = Store[dict[str, Any]](
            hass,
            CAPABILITY_STORE_VERSION,
            f"kostal_kore_modbus_caps_{client.host}_{client.port}",
        )
        self._last_saved_capability_state: str = ""
        self._isolation_store = Store[dict[str, Any]](
            hass,
            1,
            f"kostal_kore_isolation_{client.host}_{client.port}",
        )
        self._health_monitor: Any | None = None  # injected after init if available
        self._last_persisted_isolation_ohm: float | None = None
        self._shutting_down = False
        # Last value commanded to each control register, across ALL write paths
        # (entity, MQTT bridge, proxy), tagged with the client connection
        # generation it was written on: name -> (value, connection_generation).
        # Write-only control registers such as the active-power setpoint (533)
        # are never polled back into ``data``, so this is the only record of the
        # active setpoint. A value is trusted only while the connection
        # generation is unchanged — a reconnect may mean the inverter reset and
        # discarded its volatile setpoints (see last_commanded()).
        self._last_commanded: dict[str, tuple[float, int]] = {}
        self._command_revision: dict[str, int] = {}
        # Observations are separate from optimistic command/entity state. A
        # retained slow value or successful write never refreshes this cache.
        self._proxy_observations: dict[str, tuple[Any, float, int]] = {}
        self._zero_drop_streak: dict[str, int] = {}
        self.communication = CommunicationState()
        self._communication_entry_id = entry_id
        self._communication_store = (Store[dict[str, Any]](
            hass, 1, f"kostal_kore_communication_{entry_id}",
        ) if entry_id else None)

    async def _report_communication(self, faults: list[str]) -> None:
        """One scoped notification per transition, with a retained recovery receipt."""
        if not self.communication.observe(faults, dt_util.now()):
            return
        if not self._communication_entry_id:
            return
        persistent_notification.async_create(
            self.hass, self.communication.message(),
            title="Kostal KORE: " + ("Kommunikation gestört" if faults else "Verbindung wiederhergestellt"),
            notification_id=f"kostal_kore_{self._communication_entry_id}_modbus_communication",
        )
        if self._communication_store is not None:
            try:
                await self._communication_store.async_save(self.communication.snapshot())
            except Exception:
                _LOGGER.exception("Cannot persist communication incident history")

    @property
    def proxy_cache_data(self) -> dict[str, Any]:
        """Only recently observed values from the current connection epoch."""
        if (self._shutting_down or not self._client.connected
                or not self.last_update_success):
            return {}
        now = time.monotonic()
        interval = (self.update_interval or FAST_POLL_INTERVAL).total_seconds()
        fresh: dict[str, Any] = {}
        for name, (value, observed, generation) in self._proxy_observations.items():
            register = REGISTER_BY_NAME[name]
            ttl = max(15.0, interval * 3) * (6 if register.group in SLOW_GROUPS else 1)
            if generation == self._client.connection_generation and 0 <= now - observed <= ttl:
                fresh[name] = value
        return fresh

    def _observe_for_proxy(self, registers: list[ModbusRegister], values: dict[str, Any]) -> None:
        """Invalidate each attempted register before accepting a fresh result."""
        now = time.monotonic()
        for register in registers:
            self._proxy_observations.pop(register.name, None)
            value = values.get(register.name)
            retained: set[int] = getattr(self._client, "retained_quality_addresses", set())
            if register.address not in retained and isinstance(value, (float, int)) and math.isfinite(value):
                generations = getattr(self._client, "observation_generations", {})
                generation = generations.get(register.address, self._client.connection_generation)
                self._proxy_observations[register.name] = (
                    value, now, generation,
                )

    def invalidate_proxy_cache(self, address: int, quantity: int) -> None:
        """Raw writes may overlap a known observation without naming it."""
        for name in list(self._proxy_observations):
            reg = REGISTER_BY_NAME[name]
            if reg.address < address + quantity and address < reg.address + reg.count:
                self._proxy_observations.pop(name, None)

    @property
    def client(self) -> KostalModbusClient:
        return self._client

    @property
    def device_info_data(self) -> dict[str, Any]:
        return self._device_info

    @property
    def poll_phase(self) -> int:
        """Current slow-poll phase (0 = slow poll just ran, 1–5 = fast-only cycles)."""
        return self._slow_tick

    @property
    def slow_data_age_s(self) -> float | None:
        """Seconds since the last successful slow poll, or None if none yet."""
        if self._last_slow_ts == 0.0:
            return None
        return time.monotonic() - self._last_slow_ts

    @property
    def slow_poll_stale(self) -> bool:
        """True when merged slow-register values are from a failed refresh."""
        return self._slow_poll_stale

    @property
    def update_count(self) -> int:
        return self._update_count

    def last_commanded(self, name: str) -> float | None:
        """Return the last value written to a register via any write path.

        Write-only control registers (e.g. the active-power setpoint 533) are
        never polled back into ``data``; this is the only record of the active
        setpoint. Returns ``None`` when nothing was commanded, or when the
        Modbus link has been re-established since the value was written: a
        reconnect (performed by the coordinator OR internally inside the client
        read/write retry loop) may mean the inverter reset and discarded its
        volatile setpoints, so a value is trusted only while the connection
        generation is unchanged. Because the generation is stored per value, a
        command re-issued on the new connection survives while a stale one from
        the previous connection does not.
        """
        entry = self._last_commanded.get(name)
        if entry is None:
            return None
        value, gen = entry
        if gen != self._client.connection_generation:
            return None
        return value

    def command_revision(self, name: str) -> int:
        """Count of commands recorded for a register on any write path.

        Two writes of the same value are different commands; this tells them
        apart where ``last_commanded`` cannot.
        """
        return self._command_revision.get(name, 0)

    def _record_commanded(self, name: str, value: Any) -> None:
        """Cache a successfully-written value tagged with the current connection
        generation; non-numeric writes are dropped.

        The value is normalized to what the register actually encodes: the
        client truncates integer registers via ``int()`` (e.g. UINT16 533
        receives ``int(80.5) == 80``), so a fractional command must not be
        reported back as the un-truncated value the inverter never applied.
        """
        self._command_revision[name] = self._command_revision.get(name, 0) + 1
        try:
            fval = float(value)
        except (TypeError, ValueError):
            self._last_commanded.pop(name, None)
            return
        reg = REGISTER_BY_NAME.get(name)
        if reg is not None and reg.data_type in _INTEGER_WRITE_DATA_TYPES:
            fval = float(int(fval))
        self._last_commanded[name] = (fval, self._client.connection_generation)

    async def async_setup(self) -> None:
        """Connect to the inverter and read initial device info."""
        if self._communication_store is not None:
            try:
                self.communication = CommunicationState(await self._communication_store.async_load())
            except Exception:
                _LOGGER.exception("Cannot restore communication incident history")
        await self._client.connect()
        await self._client.detect_endianness()
        await self._read_device_info()
        await self._load_register_capability_state()
        # NOTE: _restore_isolation_sample() is called from __init__.py
        # AFTER _health_monitor is injected, not here.

    async def async_shutdown(self) -> None:
        """Stop polling and permanently close the Modbus client.

        Client shutdown runs FIRST so that any in-progress TCP read sees a
        closed transport immediately when HA cancels the refresh task.
        Without this ordering, the pending asyncio.wait_for() inside
        _handle_refresh_interval can outlive HA's unload timeout, causing
        repeated FAILED_UNLOAD → setup-retry loops.
        """
        self._shutting_down = True
        await self._client.async_shutdown()
        await super().async_shutdown()

    def _cached_poll_data(self) -> dict[str, Any]:
        """Return last good poll data for graceful shutdown (no UpdateFailed)."""
        cached: dict[str, Any] = {}
        if self.data:
            cached.update(self.data)
        cached.update(self._last_slow_data)
        return cached

    async def _async_update_data(self) -> dict[str, Any]:
        """Report failed/partial polls without disguising retained data as fresh."""
        errors_before = self._fast_error_count
        try:
            data = await self._async_poll_data()
        except UpdateFailed:
            await self._report_communication(["modbus"])
            raise
        if not self._shutting_down and not self._client.closing:
            partial = self._fast_error_count > errors_before or self._slow_poll_stale
            await self._report_communication(["modbus_partial"] if partial else [])
        return data

    async def _async_poll_data(self) -> dict[str, Any]:
        """Poll monitoring registers with per-register error handling.

        - Connection lost → reconnect + re-detect endianness
        - Transient errors (busy/timeout) → already retried in client
        - Permanent errors (illegal address) → register skipped permanently
        - If ALL fast-poll registers fail → raise UpdateFailed
        """
        if self._shutting_down or self._client.closing:
            return self._cached_poll_data()
        if not self._client.connected:
            try:
                await self._client.connect()
                # Before the read below, which can fail on the open connection:
                # the next poll then no longer passes through here.
                self._slow_tick = 5
                self._last_slow_data = {}
                self._proxy_observations.clear()
                await self._client.detect_endianness()
                _LOGGER.info("Modbus reconnected to %s", self._client.host)
            except ModbusClientError as err:
                # Not only a refused connection: the inverter can accept it and
                # then answer the byte-order read with "busy".
                raise UpdateFailed(f"Modbus connection lost: {err}") from err

        self._update_count += 1
        device_failures_before = self._device_failure_count()
        # Suspect zeros reach the proxy only after the device-failure filter
        # below, so proxy readers never see a zero this poll rejects.
        staged: list[tuple[list[ModbusRegister], dict[str, Any]]] = []
        data: dict[str, Any] = {}
        fast_total = 0
        fast_errors = 0
        permanent_skip = 0

        fast_regs = [r for r in MONITORING_REGISTERS if r.group in FAST_GROUPS]
        fast_total = len(fast_regs)
        generation_before = self._client.connection_generation

        try:
            batch_result = await self._client.read_registers_batch(fast_regs)
            if self._client.connection_generation != generation_before:
                self._last_slow_data = {}
                self._slow_tick = 5
                self._proxy_observations.clear()
            rejected = {r.name for r in fast_regs if r.address in getattr(self._client, "retained_quality_addresses", set())}
            batch_result = {name: value for name, value in batch_result.items() if name not in rejected}
            self._observe_or_stage(fast_regs, batch_result, staged)
            data.update(batch_result)
            # QA-3: take a single snapshot of the suppressed-address set via the
            # public `unavailable_registers` property (returns a frozenset and has
            # no side effects). Calling `_is_suppressed()` here would mutate the
            # client's internal strike map between consecutive `sum()` calls.
            suppressed_snapshot = self._client.unavailable_registers
            fast_errors = sum(
                1 for r in fast_regs
                if r.name not in batch_result and r.address not in suppressed_snapshot
            )
            permanent_skip = sum(
                1 for r in fast_regs if r.address in suppressed_snapshot
            )
        except ModbusShutdownAbort:
            return self._cached_poll_data()
        except ModbusConnectionError as err:
            if self._shutting_down or self._client.closing:
                return self._cached_poll_data()
            raise UpdateFailed(f"Modbus connection lost: {err}") from err

        if fast_errors > 0:
            self._fast_error_count += fast_errors

        if fast_total > 0 and fast_errors >= fast_total:
            self._publish_proxy_observations(staged, set())
            raise UpdateFailed(
                f"All {fast_total} fast-poll registers failed – inverter may be unreachable"
            )
        if fast_total > 0 and permanent_skip >= fast_total and not data:
            _LOGGER.debug(
                "All %d fast-poll registers permanently unavailable on this model",
                fast_total,
            )

        # Always merge last known slow values so entities that depend on
        # ENERGY/CONTROL/BATTERY_MGMT registers are not unavailable on the
        # 5 out of 6 ticks where we skip the slow poll.
        data.update(self._last_slow_data)

        self._slow_tick += 1
        if self._slow_tick >= 6:
            self._slow_tick = 0
            slow_regs = [r for r in MONITORING_REGISTERS if r.group in SLOW_GROUPS]
            try:
                slow_result = await self._client.read_registers_batch(slow_regs)
                if self._client.connection_generation != generation_before:
                    self._proxy_observations.clear()
                    staged.clear()
                    for register in slow_regs:
                        data.pop(register.name, None)
                rejected = {r.name for r in slow_regs if r.address in getattr(self._client, "retained_quality_addresses", set())}
                slow_result = {name: value for name, value in slow_result.items() if name not in rejected}
                self._observe_or_stage(slow_regs, slow_result, staged)
                self._last_slow_data = slow_result
                self._last_slow_ts = time.monotonic()
                suppressed = self._client.unavailable_registers
                self._slow_poll_stale = any(r.name not in slow_result and r.address not in suppressed for r in slow_regs)
                data.update(slow_result)
            except ModbusConnectionError as err:
                self._slow_poll_stale = True
                self._observe_for_proxy(slow_regs, {})
                _LOGGER.debug("Slow-poll connection lost: %s", err)
            except ModbusClientError as err:
                self._slow_poll_stale = True
                self._observe_for_proxy(slow_regs, {})
                _LOGGER.debug("Slow-poll batch failed: %s", err)

        self._device_info_tick += 1
        if self._device_info_tick >= 60:
            self._device_info_tick = 0
            await self._read_device_info()

        # Checked after every Modbus read of this poll, device info included.
        dropped = self._drop_implausible_zeros(
            data, device_failure=self._device_failure_count() > device_failures_before,
        )
        self._publish_proxy_observations(staged, dropped)

        await self._save_register_capability_state_if_changed()
        return data

    def _observe_or_stage(
        self,
        registers: list[ModbusRegister],
        values: dict[str, Any],
        staged: list[tuple[list[ModbusRegister], dict[str, Any]]],
    ) -> None:
        """Publish a batch to the proxy now, except zeros the filter may reject.

        A suspect register keeps its previous observation until the filter has
        run, so the proxy neither serves the zero nor forwards a raw read.
        """
        suspect = [
            r for r in registers
            if r.name in IMPLAUSIBLE_ZERO_ON_DEVICE_FAILURE and values.get(r.name) == 0
        ]
        self._observe_for_proxy([r for r in registers if r not in suspect], values)
        if suspect:
            staged.append((suspect, {r.name: values[r.name] for r in suspect}))

    def _publish_proxy_observations(
        self,
        staged: list[tuple[list[ModbusRegister], dict[str, Any]]],
        dropped: set[str],
    ) -> None:
        for registers, values in staged:
            self._observe_for_proxy(
                registers, {name: v for name, v in values.items() if name not in dropped},
            )

    def _device_failure_count(self) -> int:
        """Server-device-failure answers the client has seen so far."""
        count = getattr(self._client, "device_failure_count", 0)
        return count if isinstance(count, int) else 0

    def _drop_implausible_zeros(
        self, data: dict[str, Any], *, device_failure: bool = True,
    ) -> set[str]:
        """Drop 0 readings taken while the inverter reported an internal error.

        During the G3 "Server device failure" (0x04) episode around 03:10 some
        reads fail and others return a well-formed 0. A grid-tied inverter
        cannot see 0 Hz or 0 V on a phase while it keeps answering, so those
        samples are read faults: leave the entity without a value for this
        poll instead of publishing 0 (and feeding it to fire safety/proxy).
        A zero that outlasts MAX_CONSECUTIVE_ZERO_DROPS such polls is passed on,
        so a real outage that coincides with 0x04 answers is not hidden.
        """
        dropped: list[str] = []
        for name in IMPLAUSIBLE_ZERO_ON_DEVICE_FAILURE:
            if name not in data:
                continue
            if not device_failure or data[name] != 0:
                self._zero_drop_streak.pop(name, None)
                continue
            streak = self._zero_drop_streak.get(name, 0) + 1
            self._zero_drop_streak[name] = streak
            if streak <= MAX_CONSECUTIVE_ZERO_DROPS:
                dropped.append(name)
                data.pop(name)
            elif streak == MAX_CONSECUTIVE_ZERO_DROPS + 1:
                _LOGGER.warning(
                    "%s stayed 0 across %d polls with Server device failure "
                    "answers; passing it on as a real reading",
                    name, streak,
                )
        if dropped:
            _LOGGER.info(
                "Inverter reported an internal error (Server device failure) during "
                "this poll; dropped implausible zero readings: %s",
                ", ".join(dropped),
            )
        return set(dropped)

    def _capability_signature(self) -> str:
        sw_version = str(self._device_info.get("sw_version", "unknown"))
        return (
            f"{self._client.host}:{self._client.port}:{self._client.unit_id}:{sw_version}"
        )

    async def _load_register_capability_state(self) -> None:
        """Load persisted unavailable-register state if signature still matches."""
        try:
            stored = await self._capability_store.async_load()
        except Exception as err:
            _LOGGER.debug("Could not load Modbus capability cache: %s", err)
            return
        if not stored:
            return
        if stored.get("signature") != self._capability_signature():
            _LOGGER.debug("Ignoring stale Modbus capability cache (signature mismatch)")
            return
        raw_state = stored.get("state")
        if isinstance(raw_state, dict):
            try:
                self._client.import_unavailable_state(raw_state)
                self._last_saved_capability_state = json.dumps(raw_state, sort_keys=True)
                _LOGGER.debug("Loaded persisted Modbus capability state")
            except Exception as err:
                _LOGGER.debug("Invalid persisted Modbus capability state: %s", err)

    async def _save_register_capability_state_if_changed(self) -> None:
        """Persist unavailable-register state if it changed."""
        raw_state = self._client.export_unavailable_state()
        encoded_state = json.dumps(raw_state, sort_keys=True)
        if encoded_state == self._last_saved_capability_state:
            return
        payload = {
            "signature": self._capability_signature(),
            "state": raw_state,
        }
        try:
            await self._capability_store.async_save(payload)
            self._last_saved_capability_state = encoded_state
        except Exception as err:
            _LOGGER.debug("Could not persist Modbus capability state: %s", err)

    async def _restore_isolation_sample(self) -> None:
        """Seed the health-monitor deque with the last persisted isolation value."""
        import time

        from .helper import (
            ISOLATION_PERSIST_MAX_AGE_SECONDS,
            is_isolation_sentinel_ohm,
        )

        try:
            stored = await self._isolation_store.async_load()
        except Exception:
            return
        if not stored:
            return
        iso_ohm = stored.get("isolation_ohm")
        if iso_ohm is None:
            return
        saved_at = stored.get("saved_at")
        if saved_at is not None:
            try:
                age = time.time() - float(saved_at)
            except (TypeError, ValueError):
                age = ISOLATION_PERSIST_MAX_AGE_SECONDS + 1.0
            if age > ISOLATION_PERSIST_MAX_AGE_SECONDS:
                _LOGGER.debug(
                    "Skipping stale persisted isolation sample (age %.0fs)",
                    age,
                )
                return
        try:
            iso_float = float(iso_ohm)
        except (TypeError, ValueError):
            return
        if is_isolation_sentinel_ohm(iso_float):
            _LOGGER.debug(
                "Skipping persisted isolation sentinel on restore (%.0f Ω)",
                iso_float,
            )
            return
        if self._health_monitor is not None and hasattr(self._health_monitor, "isolation"):
            self._health_monitor.isolation.record(iso_float)
            self._health_monitor._isolation_sample_origin = "restored"
            self._health_monitor.invalidate_isolation_measurement()
            _LOGGER.debug(
                "Restored last isolation resistance: %.0f Ω", iso_float
            )

    async def _save_isolation_sample(self, iso_ohm: float) -> None:
        """Persist the most recent isolation resistance value."""
        import time

        from .helper import is_isolation_sentinel_ohm

        if is_isolation_sentinel_ohm(iso_ohm):
            return

        if self._last_persisted_isolation_ohm == iso_ohm:
            return
        try:
            await self._isolation_store.async_save(
                {"isolation_ohm": iso_ohm, "saved_at": time.time()}
            )
            self._last_persisted_isolation_ohm = iso_ohm
        except Exception as err:
            _LOGGER.debug("Could not persist isolation resistance: %s", err)

    async def _read_device_info(self) -> None:
        """Read static device information registers."""
        info_regs = [
            REG_SERIAL_NUMBER, REG_PRODUCT_NAME, REG_SW_VERSION,
            REG_NUM_PV_STRINGS, REG_NUM_BIDIRECTIONAL,
            REG_INVERTER_STATE, REG_BATTERY_TYPE,
            REG_INVERTER_MAX_POWER, REG_BATTERY_MGMT_MODE,
        ]
        for reg in info_regs:
            try:
                self._device_info[reg.name] = await self._client.read_register(reg)
            except ModbusClientError:
                _LOGGER.debug("Could not read device info register %s", reg.name)

    async def async_write_register(
        self,
        register: ModbusRegister,
        value: Any,
        *,
        audit_source: str = "modbus_coord",
        precondition: Callable[[], bool] | None = None,
        record_command: bool = True,
    ) -> None:
        """Write a value to a control register with safety validation.

        audit_source lets callers (MQTT bridge, proxy) tag the event so the
        write-audit log distinguishes origin paths. precondition is checked
        before every client retry (see KostalModbusClient.write_register).
        record_command=False is for a re-write of the command already
        recorded (the G3 keepalive): it is not a new command.
        """
        if register.access != Access.RW:
            raise ValueError(f"Register {register.name} is read-only")

        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            raise ValueError(
                f"Refusing to write NaN/Infinity to register {register.name}"
            )

        previous = self.last_commanded(register.name)
        generation = self._client.connection_generation
        try:
            self._proxy_observations.pop(register.name, None)
            if precondition is None:
                await self._client.write_register(register, value)
            else:
                await self._client.write_register(register, value, precondition=precondition)
            if register in CONTROL_READBACK_REGISTERS:
                # The next refresh must read the device, not retain the old limit.
                self._slow_tick = 5
            if record_command:
                self._record_commanded(register.name, value)
            # A keepalive or a controller re-writing the same command on the same
            # connection is not a new command; keep INFO for a change.
            repeat = not record_command or (
                previous is not None
                and generation == self._client.connection_generation
                and self.last_commanded(register.name) == previous
            )
            _LOGGER.log(
                logging.DEBUG if repeat else logging.INFO,
                "Wrote %s = %s to inverter via Modbus", register.name, value,
            )
            if self._write_audit is not None:
                from .write_audit import WriteEvent
                self._write_audit.log(WriteEvent(
                    ts=time.monotonic(),
                    source=audit_source,
                    key=register.name,
                    value=value,
                    result="ok",
                ))
        except Exception as err:
            # A transient refusal (busy, the nightly "Server device failure")
            # heals on its own and the caller gets the exception to decide on
            # it; only a permanent or unknown failure is an ERROR here.
            _LOGGER.log(
                logging.WARNING if is_transient_failure(err) else logging.ERROR,
                "Modbus write failed for %s: %s", register.name, err,
            )
            if self._write_audit is not None:
                from .write_audit import WriteEvent
                self._write_audit.log(WriteEvent(
                    ts=time.monotonic(),
                    source=audit_source,
                    key=register.name,
                    value=value,
                    result="error",
                    detail=str(err),
                ))
            raise

    async def async_write_by_name(self, name: str, value: Any) -> None:
        """Write a value to a register identified by name."""
        self._proxy_observations.pop(name, None)
        await self._client.write_by_name(name, value)
        self._record_commanded(name, value)
        _LOGGER.info("Wrote %s = %s via Modbus", name, value)

    async def async_write_by_address(
        self, address: int, value: Any, *, audit_source: str = "modbus_coord"
    ) -> None:
        """Write a value to a register identified by address.

        Audits the operation so direct address-write callers (currently only
        the Modbus TCP proxy) surface in the write log.
        """
        try:
            reg = REGISTER_BY_ADDRESS.get(address)
            if reg is not None:
                self._proxy_observations.pop(reg.name, None)
            await self._client.write_by_address(address, value)
            reg = REGISTER_BY_ADDRESS.get(address)
            if reg is not None:
                self._record_commanded(reg.name, value)
            _LOGGER.info("Wrote address %d = %s via Modbus", address, value)
            if self._write_audit is not None:
                from .write_audit import WriteEvent
                self._write_audit.log(WriteEvent(
                    ts=time.monotonic(),
                    source=audit_source,
                    key=f"addr:{address}",
                    value=value,
                    result="ok",
                ))
        except Exception as err:
            if self._write_audit is not None:
                from .write_audit import WriteEvent
                self._write_audit.log(WriteEvent(
                    ts=time.monotonic(),
                    source=audit_source,
                    key=f"addr:{address}",
                    value=value,
                    result="error",
                    detail=str(err),
                ))
            raise
