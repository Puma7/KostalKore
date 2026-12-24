# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.0.23] - 2026-12-24

### Changed
- KORE no longer uses anything Home Assistant deprecated for removal in
  2027.12. Home Assistant 2026.12 logged five warnings about it at every start.
  - Device details (`DeviceInfo`) are read through one helper that works with
    the new dataclass and with the dict of older versions. This covers entity
    IDs, the MQTT bridge's device ID and the diagnostics download.
  - The constants `ATTR_IDENTIFIERS` and `ATTR_CONFIGURATION_URL` and the alias
    `UNDEFINED` are no longer imported.

## [3.0.22] - 2026-12-23

### Fixed
- Battery features only restore the registers they changed (REG 1034/1038/1040):
  - Stopping an idle SoC controller (every reload or unload, and Target SoC
    set below 10 %) no longer writes REG 1038 and 1040. Before, it set both to
    the device maximum, which lifted an active *Block Battery Charging* and
    dropped the discharge limit you had set.
  - Ending a SoC session restores REG 1038 once, to the value read at the
    start. Before, `stop()` restored a second time with the snapshot already
    used up and wrote the device maximum. A battery-temperature pause keeps the
    snapshot. The controller no longer writes REG 1040, which it never changes.
  - A refused *Block Battery Charging* or *Grid Feed-In Optimizer* turn-on no
    longer remembers the other feature's REG 1038 value. Before, a later
    turn-off "restored" it, for example 0 W, which kept charging blocked with
    no switch on.
  - Turning either switch off while it is already off writes nothing. Before,
    it wrote the device maximum to REG 1038 although another feature held it.
  - On reload or unload both switches restore REG 1038 before the Modbus
    connection closes. Before, the restore ran after it and never reached the
    inverter.
  - A battery test that is refused (REG 1038 taken by another feature)
    writes nothing. Before, it reset REG 1034/1038/1040 to 20000 W. A test that
    stops after the pre-flight's own write check restores the limits read at
    its start, and does so before it releases REG 1038.
- Turning on the *Grid Feed-In Optimizer* while it is already running (which
  automations do) is a no-op. Before, the old control loop restored and
  released REG 1038 while the new loop kept writing.
- A Target SoC set while the controller is stopping is no longer lost: setting
  the target and stopping run one at a time. Once a reload or unload has
  restored REG 1038, both switches refuse a turn-on until the entry is set up
  again. Cancelling a turn-off, a SoC stop or a battery test during the restore
  still releases REG 1038.
  A turn-on of either switch while its turn-off is still restoring waits for
  it. Before, the switch ended up on without holding REG 1038.
- The *Block Battery Charging* keepalive keeps running after a failed write
  (for example the nightly `Server device failure`) and blocks again once the
  inverter answers. Before, one failed write ended it while the switch still
  showed on.
- A non-finite value (`nan`, `inf`, e.g. from a template) for Target SoC, the
  SoC controller's charge/discharge power or the feed-in limit is rejected.
  Before, NaN started grid charging to 95 % or set the device maximum.
- An IPv6 inverter address works: the device link is `http://[2001:db8::5]`.
  Before, the invalid `http://2001:db8::5` made Home Assistant reject every
  entity of the entry.
- *Total Grid Consumption* and *Battery Charge Total* fetch their inputs
  themselves. Before, they stayed unknown once the raw statistic sensors they
  are summed from were disabled.
- Grid-code settings with a 0.01 or 0.1 step (cos φ, voltages, frequencies,
  K factors) are read back with their decimals. Before, 0.35 showed as 0 and
  the inverter's own min/max were rounded too.
- The battery-mode select shows the new mode right after a change instead of
  snapping back until the next poll.
- The debug bundle redacts the battery serial number from the REST snapshot
  (`BatSerialNo`, `Properties:SerialNo`).
- A missing battery discharge counter (failed slow read) no longer records a
  0 kWh State-of-Health sample, which skewed the degradation trend for weeks.
- The fire-safety rate alarms for battery temperature, battery voltage and
  controller temperature need at least 2.5 minutes of data. Before, a single
  0.1 step right after a restart counted as "6 V/5min" or "3 °C/5min".
- The migration and orphan-history services are removed when the last entry
  unloads.
- Modbus, proxy and KSEM ports are limited to 1–65535 in the options. An
  out-of-range proxy port stored before is logged and skipped instead of
  failing the whole setup.
- Modbus works again with pymodbus 3.6–3.9, which the manifest allows and
  Home Assistant 2024.12–2025.8 ships for its own Modbus integration. KORE
  passed the unit ID as `device_id=`, a keyword that exists only from pymodbus
  3.10: on pymodbus 3.7–3.9 every inverter and KSEM read and write failed with
  `TypeError`, and pymodbus 3.6 silently ignored it and addressed unit ID 0
  instead of the configured one. The keyword (`slave=` or `device_id=`) is now
  chosen from the installed pymodbus.
- *Import Legacy Plenticore Data* and `kostal_kore.adopt_legacy_entity_ids`
  now keep the legacy entity IDs. Before, the rebound registry rows stayed on
  the `kostal_plenticore` platform: KORE could not find them after the reload,
  created new entities (for example `sensor.new_dc_power`) and left the legacy
  entity IDs orphaned as "not provided", while the migration reported success.
  Both now unload the legacy entry first and move its entities to the
  `kostal_kore` platform. They stop with an error, before changing anything, if
  the legacy entry cannot be unloaded or a rewritten `unique_id` already
  belongs to another KORE entity; the legacy entry is then loaded again. Only a
  duplicate of the same kind (sensor, number, ...) is replaced, and a KORE entry
  that does not load afterwards is reported as an error. The adopt dry-run is
  unchanged.
- After `copy_legacy_history` or *Apply orphan history mapping* merged history
  into an entity, the recorder kept using that entity's deleted metadata row.
  On SQLite its next state failed with `FOREIGN KEY constraint failed` and the
  recorder dropped the batch ("Unhandled database error"). SQLite could also
  give the freed id to a new entity, which then received the merged entity's
  states. The merge now runs as a job in the recorder thread and clears the
  recorder's cached metadata ids for the merged entities afterwards. A failed
  merge is logged as well.
- A rejected password now starts Home Assistant's reauth flow. At setup, KORE
  raises `ConfigEntryAuthFailed` instead of returning `False` (which left the
  entry in SETUP_ERROR with no way to enter a new password); while polling, a
  rejected re-login no longer ends as `UpdateFailed`. Because pykoplenti
  reports every HTTP 400 as `AuthenticationException`, a polling coordinator
  first confirms with a login on a separate client; once confirmed, all
  coordinators stop polling until the entry is reloaded, and entities no longer
  read or write either. A password rejected after the login during setup starts
  the reauth flow too.
- The reauth form asks only for the password and service code (the host field
  was ignored), keeps the stored service code when the field is left empty, and
  no longer overwrites the entry title. It shows connection errors, and says so
  if Home Assistant has to be restarted for the new password to take effect.
- Repair issues are no longer marked fixable: KORE has no repair fix flow, so
  Home Assistant logged "Invalid repairs platform" and **Fix** only deleted the
  issue. The `auth_failed` issue is gone (reauth replaces it, an old one is
  cleared); `installer_required` stays as an informational issue.
- *Battery Max Charge Limit (Modbus)* no longer overwrites register 1038 while
  *Block Battery Charging*, the Grid Feed-In Optimizer, the SoC controller or
  the battery test controls it. The write fails with an error that names the
  feature, as it already does over MQTT and the Modbus proxy.
- MQTT: of several commands for one register within a second, the newest is now
  written once the second is over. Before, it was dropped, so `5000` followed
  by `0` left the battery at 5000 W. A failed write no longer uses up the slot.
- MQTT: `battery_min_soc` and `battery_max_soc` outside the documented 5..100 %
  are rejected instead of being sent to the inverter.
- MQTT: `modbus/available` turns `offline` while the inverter does not answer
  over Modbus and `online` again afterwards. A poll no longer aborts a publish
  that is still running, so a slow broker also receives the `proxy/` topics.
- Modbus that is unreachable during setup comes back by itself: KORE probes it
  in the background and reloads once the inverter answers. Before, Modbus
  entities, MQTT bridge and proxy stayed missing until a manual reload.
- SoC controller: changing the target to the other side of the current SoC no
  longer ends the session as "target reached", and a target that is refused
  because another feature controls register 1038 is no longer shown as set.
- Shadow management: switching one DC string takes the other strings' setting
  from the inverter instead of the last poll, one switch at a time. Before, two
  quick changes could undo each other, and an unknown value was written as 0.
- Battery winter minimum SoC, ESB minimum/start SoC, communication monitor time,
  battery control power offset, grid supply limit and smart-control fallback
  time get an entity (disabled by default) on firmware that reports them under
  their newer names, such as `Battery:Winter:MinSoC`.
- The advanced write arm switch turns off in the UI when its time is over; the
  update ran outside the event loop and failed.
- A Modbus reconnect on which the inverter refuses the byte-order read counts
  as a failed poll instead of an unexpected error with a traceback.

### Changed
- `em_state` shows values Kostal does not document (32 and above) as
  "Unknown EM State" with the number. The former names, such as "Winter Mode
  Step 3" for 32, had no source. Automations that compare with them need the
  new text.
- A setting the inverter accepts but does not apply is logged as a warning.
- Docs (EN/DE troubleshooting): what happens when the inverter password
  changes after setup.

## [3.0.21] - 2026-11-13

### Fixed
- A virtual value (`pv_P`, `Statistic:EnergyGrid:*`) whose inputs the inverter
  did not all return no longer fails the whole process-data poll. The bundled
  pykoplenti raised `KeyError` for it, so KORE served the last known values for
  every REST sensor; now only that virtual value is missing from the poll and
  all other values are fresh. Ported from upstream stegm/pykoplenti#39 into the
  bundled copy.
- Renaming the entity ID of a KORE entity on Home Assistant 2026.11 or later
  changes it in place. Before, Home Assistant removed and re-added it, which
  ended an active *Block Battery Charging* or grid feed-in limit and reset the
  switch to off. Every KORE entity class with its own add or remove logic now
  defines `async_entity_id_changed` (required by Home Assistant 2027.11).

### Changed
- An MQTT command whose Modbus write fails for a transient reason (busy, the
  nightly `Server device failure`) is logged at WARNING without a traceback;
  permanent and unknown failures stay ERROR with traceback
  (Puma7/KostalKore#96).
- Docs (EN/DE troubleshooting): what the Home Assistant 2026.11 naming change
  means for KORE entities.

## [3.0.20] - 2026-11-02

### Changed
- Less log volume when another integration keeps a limit alive: a Modbus write
  of the value already commanded (same register, same connection) and the G3
  keepalive re-writes now log `Writing …` / `Wrote …` at DEBUG; a new command
  stays at INFO. The `… applied: wrote X, the inverter currently allows Y` line
  is logged at INFO only when the limit in effect moved by more than 100 W (5 %
  of a limit above 2 kW) for the same command. One night of an external
  controller re-writing REG 1038 every ~23 s produced about 2200 INFO lines
  (Puma7/KostalKore#94).
- The `applied` line no longer blames a BMS taper only: it names the limit in
  effect, lowered by the BMS near full or empty; the charge limit reads about
  50 W while the battery rests at its min SOC. Docs (EN/DE entities, HV8) record
  the 50 W at rest and a read that lags a raised min SOC by about 2.5 minutes.
- A Modbus write that fails for a transient reason (busy, or the inverter's
  nightly `Server device failure` at 03:10, which lasts about 15 s) is logged
  at WARNING instead of ERROR. The exception still reaches the caller, which
  decides what the failed write means; permanent and unknown failures stay
  ERROR (Puma7/KostalKore#96).

### Fixed
- The manifest declares the release version again. The tags v3.0.18 and
  v3.0.19 shipped manifest version 3.0.17, so Home Assistant showed 3.0.17 as
  installed; the tags are left as they are, as with Puma7/KostalKore#67.
  v3.0.18 contained the changes listed under 3.0.17 below (the DC imbalance
  fix and the REG 1038/1040 keepalive docs), and v3.0.19 the first two entries
  above (kept-alive writes at DEBUG and the `applied` hint, #94); the WARNING
  for transient write failures is new in 3.0.20.

## [3.0.17] - 2026-10-29

### Added
- German user interface (`translations/de.json`): setup and options flows,
  repair issues, services and all entity names. Entity names are written in
  English in the code and translated through derived translation keys
  (`naming.py`); new entities keep **English entity IDs** on every system, so
  automations and the documentation stay valid. Existing entities keep their
  IDs; their display names follow the Home Assistant language. Other languages
  only need a `translations/<code>.json`. `scripts/sync_translations.py` keeps
  `strings.json`/`en.json` in step with the code, and tests fail when a
  language misses a key or placeholder.

- New logo and icon. Newer Home Assistant versions (checked on 2026.10) show
  them from the integration's own `brand/` folder; older ones show the generic
  icon. The READMEs start with a banner that explains in one picture what the
  integration does (`scripts/make_banner.py`), and show screenshots in English
  and German, taken in the lab with an inverter emulator
  (`scripts/docs_screenshots.py`).

### Changed
- Entities that had German names in the code now have English source names
  (e.g. *Battery Longevity*, *Diagnosis: Battery*, *Degradation: Battery SoH*)
  and are translated like all others; unique IDs and existing entity IDs are
  unchanged. Their state values (e.g. `ok`/`hinweis`/`warnung`/`kritisch`) and
  advice texts are still German.
- Documentation: new `README.md` (English) and `README.de.md` (German) that state
  what is tested (one PLENTICORE G3 L 20 kW) and what is not, without the old
  feature marketing. User guides are bilingual under `docs/en/` and `docs/de/`
  (entities, Modbus proxy/MQTT, energy dashboard, troubleshooting, diagnostics,
  communication failures, firmware compatibility, migration, orphan history);
  developer notes moved to `docs/development/`; new `CONTRIBUTING.md`. Copies of
  KOSTAL's manuals (Modbus protocol description, event list) were removed in
  favour of links to the official documents. The issue link in the old README
  pointed to the wrong repository.

### Fixed
- Setup no longer fails with `cannot import name 'MessageTooLongError' from
  'Crypto'`. KORE now ships its own copy of pykoplenti 1.5.1
  (`custom_components/kostal_kore/pykoplenti/`, Apache-2.0) instead of installing
  pykoplenti 1.5.0 from PyPI. (1.5.1 reads single process values and settings
  through the bulk endpoints; KORE already used only those.) The bundled copy encrypts the login session with
  `cryptography`, which Home Assistant itself depends on, instead of
  `pycryptodome` (byte-identical result, covered by a login test against a
  simulated inverter). KORE therefore no longer depends on `pycryptodome` at
  all: a mixed 3.x/4.x installation of it (pycryptodome 4 was released in
  October 2026, pykoplenti pins `<4`) or another integration's version
  requirement can no longer break the login. The manifest drops
  `pykoplenti==1.5.0` and requires `pydantic>=1.10,<3`, which pykoplenti needs.
- When several requests find the inverter session expired at the same time,
  they now share one re-login (a per-client lock in the bundled pykoplenti)
  instead of starting overlapping logins that can invalidate each other's new
  sessions. Only the login holds the lock; requests are retried after it is
  released. The PyPI pykoplenti 1.5.0 used until now had no such lock.
- When the inverter is not reachable at start (it boots after Home Assistant,
  e.g. after a power cut, or the network is not up yet), Home Assistant now
  retries the setup in the background (*Retrying setup*) until the inverter
  answers. Before, a connection error, a login timeout, the 90 s setup timeout
  or a busy inverter API left the entry failed (*Failed to set up*) until it
  was reloaded by hand. A rejected password still fails for good and raises
  the repair issue.
- Fire safety: the *DC imbalance* alert named the stronger string as "significantly
  weaker than others" on a two-string system (both strings deviate from their
  average by the same percentage, and the first one won). It now names only a
  string below the average.
- Docs: `Battery Max Charge Limit (Modbus)` (REG 1038) and `Battery Max
  Discharge Limit (Modbus)` (REG 1040) have no keepalive. KORE does not repeat
  a write through them, so whoever drives the limit must write it again
  (EN/DE entities). The night of 28/29 Oct 2026 showed a 2 h 44 min gap after
  a BMS-limited write (Puma7/KostalKore#92); KORE itself was not at fault.

## [3.0.16] - 2026-10-25

### Changed
- A Modbus write to `Battery Max Charge Limit` / `Battery Max Discharge Limit`
  (REG 1038 / 1040) that reads back **below** the command now counts as
  applied (`last_command_outcome = limited`) instead of failing as "Readback is
  unconfirmed": both registers read the limit in effect, and the BMS lowers
  the charge limit as the battery fills and the discharge limit as it empties
  (HV8, confirmed on the user's G3). It still fails when the limit reads above
  the command (forced charge), cannot be read, or a raised limit still reads
  the previous command (ignored). The G3 cyclic limits (1280/1282) are
  unchanged (Puma7/KostalKore#87).
- Docs: `Grid to Battery Power` (`Grid2Bat_P`) is the battery's DC power split
  by source, not the AC power drawn from the grid (it tracks `Battery Power`
  within 1-2 % during night charging). `Total Grid Consumption` is therefore
  likely to miss the grid-charge conversion loss; documented, not yet changed
  (HARDWARE_VALIDATION_TODO HV9).

### Fixed
- The REST `Battery SoC` (`devices:local:battery` `SoC`) no longer drops to
  0 % during the nightly inverter internal error around 03:10: a 0 right after
  a real SoC keeps the last value for up to two polls (logged at INFO), and a
  0 that persists is passed on (Puma7/KostalKore#85).
- Modbus power-limit commands (e.g. REG 1038) failed as "Readback is
  unconfirmed" although the inverter applied them: a G3 reads 1000 W back as
  997.9-999.9 W (current x battery voltage) and the check required an exact
  match. Power registers (W) now accept 0.5 % / at least 5 W, capped below half
  an input step (exclusive), so an ignored one-step command still fails. A read
  further below the command (e.g. 51 W for 1000 W) on 1038/1040 is the BMS limit
  in effect and counts as `limited` (see Changed). SoC and other registers stay
  exact.
- The nightly G3 "Server device failure" (0x04) episode around 03:10 no longer
  publishes 0 Hz grid frequency, 0 V phase voltage or 0 % Modbus battery SoC:
  zero readings from a poll in which the inverter reported that error are
  dropped for that poll (logged once at INFO), for at most two polls in a row
  per value, so a real outage that coincides with such answers is still seen. Grid-frequency and phase-voltage
  fire-safety alerts now need two consecutive extreme samples, so a single read
  fault no longer raises FIRE SAFETY [HIGH] (Puma7/KostalKore#85). Those zero
  readings are also never served to proxy clients (e.g. evcc), not even while
  the rest of the poll is still running.
- Fire-safety alerts raised while the inverter is in standby (e.g. at night)
  were returned without deduplication and storage, so a persisting battery
  thermal or grid alert notified again on every check while the risk level
  stayed "safe". Standby now only skips the PV-dependent checks.
- "Unexpected negative home power" no longer floods the log (2202 warnings in
  one night): values down to -50 W are measurement noise and are clamped to 0
  silently; larger negatives warn at most once per register every 10 minutes.
- Plenticore G3 firmware 3.07.03.27419 answers single-setting REST reads with
  404 (field reports: home-assistant/core#186638, #187116, #187002). That broke the
  setup connection test, DC string-count discovery and the shadow-management
  switches. Every setting read now uses the bulk `{module: [ids]}` form, which
  that firmware still serves. The hostname, which that firmware returns as JSON
  (`{"Hostname":"scb-…"}`), is decoded before it becomes the device name or
  entry title.
- A process value the inverter briefly omits (e.g. PV `P` for a few seconds
  around 03:10, home-assistant/core#183701) raised an uncaught `KeyError` in
  pykoplenti's virtual PV sum and failed the whole REST poll. It is now handled
  like other transient REST errors: last known values within the stale window,
  otherwise a regular update failure with communication health reporting.

### Security
- Restrict the history/registry-rewriting actions `adopt_legacy_entity_ids`,
  `copy_legacy_history` and `apply_orphan_history_mapping`, the
  `export_debug_bundle` action and the *Import Legacy Plenticore Data* /
  *Finalize Legacy Cleanup* buttons to Home Assistant administrators. Calls
  without a user (automations, scripts) are still accepted, as for HA's own
  admin services. A confirmation code proves intent, not authority.
- Write debug bundles to the private `kostal_kore_debug` config directory and
  serve them through an authenticated, admin-only download with one-hour
  signed links that are returned only in the action response (the persistent
  notification, visible to all users, lists file names only); bundles are
  deleted after 24 hours. Previously they were placed
  in `www`, which `/local` serves without authentication. Delete any old
  `www/kore_debug_*.json` exports.
- Apply the installer gate and SoC-controller arbitration of the Modbus proxy
  and MQTT bridge to every writable battery-management (1026–1044) and G3
  limit/fallback (1280–1288) register, derived from the register map, and to
  every word of those registers. The two paths previously used different,
  incomplete hand-written lists (e.g. 1026–1036 via the proxy, the G3 fallback
  registers via MQTT were unprotected).
- Reject MQTT writes to the charge limit (REG 1038) while an integration
  feature (Grid Feed-In Optimizer, Block Battery Charging, battery test) owns
  it, matching the proxy. The proxy check now also covers the register's
  second word.
- Redact the inverter host from the device block of config-entry diagnostics
  (`configuration_url`, and the device name when it falls back to the host).
- `check_inverter_api.py` no longer accepts credentials as command-line
  arguments and escapes control characters in printed inverter responses.

### Added
- Release check (`.github/workflows/release-version.yml`): a pushed `v*` tag
  or a published release fails when the tag does not match the manifest
  version at that commit, as happened with v3.0.3 (manifest 3.0.5) and v3.0.15
  (manifest 3.0.13). Published tags are left as they are
  (Puma7/KostalKore#67).
- Export allowlisted cached inverter firmware, battery management mode and
  finite numeric battery-control settings with per-field freshness. Exporting
  does not change control settings or add polling demand.
- An unconfirmed Modbus limit write now raises `ReadbackUnconfirmedError`
  (still a `ModbusClientError`, message unchanged at the start) with
  `commanded`, `observed` and `outcome` (`above_command`, `below_command`,
  `unreadable`; `below_command` for 1038/1040 only when a raised limit still
  reads the previous command). Callers can tell a limit lifted by a forced charge from an
  effective limit below the command without parsing the message. The log
  line names the direction too (Puma7/KostalKore#87).
- Modbus number entities expose `last_commanded_value` and, for a write made
  through the entity, `last_command_outcome` and `last_command_readback`. On a
  G3 the state of `Battery Max Charge Limit (Modbus)` (REG 1038) is the limit
  in effect, not the command: a forced charge (Battery Manual Charge) lifts it
  to the inverter maximum (~21.4 kW), the BMS lowers it near full charge, and
  it reads 0 while charging is off.
- Sensors `Battery DC Charge Energy Total (Modbus)` (REG 1046) and `Battery AC
  Charge Energy from Grid Total (Modbus)` (REG 1054), in kWh with
  `total_increasing`. A 0 or lower reading keeps the last total, so a read
  fault cannot look like a meter reset.

### Fixed
- Keep safety state/icon property reads side-effect free. One active alert no
  longer emits duplicate warnings every time HA renders the state; monitor
  event warnings, unsafe state, risk thresholds and alert retention remain.
- Fail readable Modbus number commands when bounded readback verification cannot
  confirm the value, rather than acknowledging an ignored command. Preserve the
  write-only curtailment exception and cyclic keepalive confirmation. Read-only
  and invalid commands now raise a service validation error.
- Identify restored/historical isolation assessments separately from available
  live measurements in health diagnostics and isolation-warning attributes.
  An unavailable measurement no longer exposes a historical MOhm conversion as
  current. Existing thresholds, retained warning decisions and health scores
  remain unchanged until new valid device data arrives.
- Discover PV sensor fields and calculated PV-sum subscriptions from the REST
  capability catalog instead of treating every physical DC connector as a PV
  input. Battery-assigned inputs no longer cause false partial-REST alarms.
  A failed catalog request retains count-based fallback; loss of an advertised
  PV input still reports a communication fault.
- Resolve debug exports against the actual Home Assistant configuration directory,
  skip internal lifecycle bookkeeping, and return download URLs/errors directly
  from the action when response data is requested. Standard integration diagnostics
  now include cached Modbus values, byte order and freshness, plus requested,
  missing and fresh REST fields for each polling channel. Diagnostic collection
  does not send control writes or additional device reads.
- Accept plausible cumulative Wh totals above 10 MWh instead of freezing them
  in the quality cache or reporting a permanently partial Modbus poll. ENERGY/Wh
  counters use a bounded 100 GWh allowance; negative/non-finite/corrupt values
  remain invalid, with retained values explicitly marked stale. Existing power
  and capacity limits remain unchanged.
- Document the firmware-specific register-1024 correction and register-588
  compatibility in KOSTAL G3 release 3.07.03.27419. Current charging paths remain
  available to older/unknown firmware without enabling the unused 1024 path.
- Describe the Modbus success notification as a startup snapshot instead of
  claiming that all battery registers are readable and the live link is healthy.
  Direct users to current communication diagnostics when controls are unavailable.
  Document the distinction between Modbus availability, local SoC-controller
  settings and generation-specific G3 controls. Entity identities and existing
  stale-data protection are preserved.
- Flush pending battery SoH baseline and samples during Home Assistant stop,
  entry unload and setup rollback. Cancel a sleeping debounce and await an
  already active Store write before
  saving, detach its stop listener and reject late save scheduling. Delayed
  saves remain debounced background work instead of holding up HA shutdown.
  Concurrent cleanup is serialized and saves any unsaved live snapshot,
  including updates coalesced during a previous write. Rollback clears SoH
  state before fallible platform teardown.
  Once shutdown starts, late producer callbacks cannot mutate the final
  snapshot or schedule more writes.
  A cancelled save owner also waits for its shielded Store operation to finish,
  preventing cleanup timeouts from leaving stale executor writes detached.
  Shutdown preserves its owner's timeout cancellation after required writes.
  Cancellation is preserved even when the awaited Store write fails. The
  final flush retries accepted live data even when Home Assistant has logged
  and suppressed an earlier disk-write error; unchanged state is not written.
  A failed storage load blocks writes until a successful reload so existing
  history is not overwritten. Stop listeners are attached only after the
  calculator is reachable by setup rollback.

## [3.0.5] — 2026-07-09 — Quieter Logbook (fast-changing diagnostic sensors)

Two diagnostic sensors were flooding the Home Assistant **Logbook** because their
*state* changed almost every poll. The Logbook records a line whenever an entity's
state string changes, so the fix keeps the state stable and moves the volatile
detail into attributes. No entity is removed; the information is unchanged.

### Changed
- **Degradation sensors** (DC1/DC2/DC3/battery…) now report a **stable trend
  category** as state — `steigend` / `fallend` / `stabil` / `unbekannt` — instead
  of the full sentence that embedded live numbers (which nudged every recompute).
  The verbose sentence moved to a new **`description`** attribute (the numeric
  details were already attributes). The Logbook now records a degradation entry
  only when the trend actually flips. *User-visible:* the sensor **state** is now
  a short category; use `state_attr(entity, 'description')` for the full text.
- **REST/Modbus Consistency** sensor is now **debounced**: REST (~10 s) and Modbus
  (~5 s) are polled independently, so a single cycle can disagree purely from
  timing skew. A changed status must now persist 3 consecutive updates
  (`CONSISTENCY_DEBOUNCE_CYCLES`) before it is reported, so the state no longer
  flaps `ok↔warn↔mismatch` every few seconds — and a reported mismatch is
  trustworthy. The instantaneous value is exposed as a `raw_status` attribute.

### Notes
- To also drop these (or any other high-frequency KORE sensors) from **History /
  the recorder database**, use a `recorder:`/`logbook:` `exclude:` block in
  `configuration.yaml` — the state changes are now rare, but the per-poll
  attribute updates still write recorder rows.

## [3.0.4] — 2026-07-08 — Feed-in curtailment legibility (evcc PR #31487 follow-up)

Documentation and entity-metadata pass after evaluating evcc PR #31487 ("Kostal
Plenticore: add feed-in curtailment via SunSpec model 123"). Outcome: KORE already
implements the same capability on G3 through the Kostal-native Modbus register 533
(active-power output limit in %), so nothing from the PR's SunSpec-123 approach needs
porting. This release makes that existing control legible as a curtailment control and
documents the boundaries; no write-path or control-logic change.

### Changed
- **"Active Power Setpoint (Modbus)" (register 533) is now framed as the feed-in
  curtailment control.** New export-tower icon and `extra_state_attributes`
  (`role`, `curtailment_active`, `at_full_power`, `last_commanded_percent`,
  `minimum_percent`, `zero_export_via_this_entity`, `volatile_resets_to_full_power`)
  surface the semantics: 100 % = uncurtailed, < 100 % throttles AC output,
  Kostal-native equivalent of SunSpec 123 `WMaxLimPct`. Register 533 is write-only
  on the inverter (Kostal spec §3.3) and is not polled into `coordinator.data`, so
  the entity now reports the **last value KORE commanded** — previously its state
  and these flags would have read "unknown" permanently. The last-commanded value
  is tracked on the **coordinator** so it covers every write path (UI number, MQTT
  bridge, Modbus proxy), and each cached value is **tagged with the connection
  generation it was written on** (a monotonic counter bumped on every client
  (re)connection). A value is trusted only while that generation is unchanged, so
  a reconnect — whether performed by the coordinator or internally inside the
  client's read/write retry loop — invalidates a stale setpoint (the volatile
  register fails open to full power on an inverter reset), while a command
  re-issued on the new connection survives. Entity name and write path are
  unchanged (no dashboard breakage).

### Documentation
- README: new "Feed-In Curtailment / Wirkleistungsbegrenzung" section clarifying that
  register 533 curtails the inverter's AC **output** directly — distinct from the Grid
  Feed-In Optimizer (which caps export indirectly via battery charging, register 1038)
  and from the §14a **import** limit (`Inverter:ActivePowerConsumLimitation`). Notes the
  1 % floor, the zero-export path (REST `ActivePower:ExtCtrlP:P`=0 or a watt cap), the
  fail-open volatility, and why evcc PR #31487 needs nothing ported.
- ENTITY_REFERENCE: expanded the register-533 row with the same boundaries and the
  G3-from-FW-3.04.01 validity note.
- HARDWARE_VALIDATION_TODO: added **HV6** — validate on real G3 whether register 533 is
  writable independent of battery-management mode (it is currently gated read-only unless
  reg 1080 == 0x02); if so, ungate output curtailment from the battery-mode requirement.
- README troubleshooting: documented two known upstream `kostal_plenticore` situations that
  also apply to KORE and need no code change — the benign `total_increasing` energy-statistics
  warnings (home-assistant/core#174543; the negative-value variant is already suppressed by
  `format_energy`, and `total_increasing` is intentionally kept for these resetting counters),
  and KSEM-dependent values stuck at 0 when the inverter is not talking to its meter
  (home-assistant/core#166779; a wiring/commissioning issue, not a KORE bug). Added
  **HV7** for a future "energy meter connected" diagnostic gated on a real meter-status datapoint.

### Notes
- Verified non-issue (no change needed): the PR's FC06-not-FC16 write quirk is already
  satisfied — KORE selects FC06 for single-register writes (`count == 1`), and register
  533 is a single 16-bit word. The SunSpec registers `40217`/`40221` remain intentionally
  unimplemented (redundant with 533 and unverified on G3).

## [3.0.3] — 2026-06-29 — Firmware-coexistence hardening (G3 changelog follow-ups)

Hardening based on a review of the Kostal PLENTICORE G3 firmware changelog (up to
FW 3.06.10). No functional change to normal monitoring/control; adds awareness and
diagnostics for cases where the inverter's own firmware now controls the battery.

### Added
- **Firmware-version awareness** — `parse_firmware_version()` / `firmware_at_least()`
  helpers; the coordinator logs a debug-level heads-up on firmware ≥ 3.05 (where
  native Smart AC Charge is default-on). The user-visible conflict signal is the
  setpoint-divergence warning/notification below.
- **Setpoint-divergence warning** — the SoC controller now checks actual battery
  power (read-only, never affects control) and raises a log warning **and a
  persistent notification** when the battery moves opposite to the commanded
  direction for several cycles after successful writes — a likely sign that another
  controller (native Smart AC Charge, a native battery schedule, MDC, or a §14a import
  cap) is overriding KORE. The warning latches once per divergence episode, re-arms
  after sustained clean cycles, resets between control sessions, and is skipped on
  failed writes (a rejected command is our fault, not another controller's).

### Changed (imbalance & temperature validity for asymmetric setups)
- **DC-string imbalance is now baseline-aware.** The health monitor learns each
  PV string's typical share of total DC power (~24h rolling median) and all
  warning surfaces — longevity tip, DC diagnosis, health-score penalty, and the
  "DC String Imbalance Warning" problem sensor — now trigger on a **shift away
  from the learned pattern** (in percentage points), not on the raw
  instantaneous spread. Permanently asymmetric setups (south/north strings,
  different string sizes) previously produced constant false "strings
  ungleichmäßig" warnings; the raw spread remains visible as the sensor value
  and a `baseline_deviation_pp` / `share_baseline` attribute set was added.
  The baseline is in-memory (relearns within ~1h of production after reload)
  and only samples above 200 W total, so dawn/dusk noise is ignored.
- **Battery average-temperature tip is now tiered**: above the chemistry's
  *acceptable* limit it stays a "hoch" warning; between *optimal* and
  *acceptable* it is a low-key "info" nudge instead of a warning (most
  installations sit there in summer).

### Fixed (review follow-ups — full audit of all changes since 3.0.0)
- **MQTT bridge: no register writes from a half-started bridge.** Inbound and
  retained MQTT commands are now ignored until the bridge reaches its commit
  point — previously a start attempt that later failed could execute real
  battery-register writes from subscriptions that were then rolled back.
- **MQTT bridge self-heal now truly self-heals.** The retry loop no longer gives
  up (previously ~35 min / 12 attempts), waits for the MQTT integration itself to
  load (covers "MQTT sets up after KORE" on cold boots; `after_dependencies` added),
  survives unexpected errors on retries (same policy as the first attempt), and
  fail-fasts via `mqtt.is_connected()` instead of wiring 26 subscriptions per
  attempt against a down broker.
- **MQTT bridge: no ghost bridge on the broker.** Failed or cancelled start
  attempts now best-effort clear the retained `/config` and correct `/available`
  to `offline`; unloading after a failed attempt cleans up likewise.
- **MQTT bridge: unload timeout no longer defeated.** `async_stop` re-raises when
  the task running it is itself cancelled (e.g. by the 5s unload timeout) instead
  of swallowing the cancellation and continuing teardown unboundedly.
- **System health check reports the real bridge state** — "aktiv" vs. a warning
  when the bridge is configured but not started, instead of an unconditional
  green "konfiguriert".
- **Proxy bind address: one visible validation authority.** An invalid (non-IP)
  bind now produces a form error instead of being silently rewritten to
  `127.0.0.1` (which could break deliberate hostname binds on a mere re-save);
  values stored before validation existed are no longer able to bypass the
  LAN-exposure warning — the proxy now warns for hostnames and empty binds
  (all-interfaces) too, not only for literal non-loopback IPs.
- **Options flow aborts gracefully below the HA floor.** Manual installs on
  HA < 2024.12 get a clear "unsupported HA version" message instead of an
  unhandled `AttributeError` (HA does not enforce the manifest floor at runtime).
- **Firmware-version parser hardened** — rejects signs, underscores, and
  non-ASCII digits instead of parsing nonsense tuples.
- **CI hygiene** — PR-only triggers plus main (was: double runs for every PR
  commit), concurrency groups with cancel-in-progress, ruff gated to one matrix
  leg, `ruff` pinned, quieter pytest output; the CI comment no longer claims the
  3.12 leg tests the HA floor (it resolves a newer HA — documented honestly).
- **Cleanup** — removed genuinely dead baselined imports, leftover test fixture
  scaffolding, a stale hardcoded version in the README (now points at Releases),
  and dead statements in the bridge lifecycle code.
- **DC-string baseline cannot learn a dead string as "normal".** Samples in which
  a string produces below 2% of total DC power (while the others produce) are
  excluded from baseline learning — a string dying during the ~1h learning phase
  previously trained the baseline and then read as "no deviation". Such collapsed
  strings are now reported directly (no learned baseline needed) via a new
  `dc_string_collapsed` fallback: problem sensor, DC diagnosis (WARNUNG),
  high-priority longevity tip, health-score penalty, and a `collapsed_strings`
  attribute. The 2% floor is far below any real shading scenario (even a fully
  shaded string receives diffuse light well above it), so asymmetric south/north
  setups remain unaffected. Only inputs that have produced ≥5% share in the
  current session count as strings: unused/not-connected inputs reporting 0 W
  are excluded from the share model entirely (mirrors the raw metric's active
  filter) — a string dead since *before* startup is indistinguishable from an
  unused input and stays silent (documented limitation).
- **Setpoint-divergence streaks no longer span sample gaps.** A missing battery
  power sample (e.g. a partial fast-poll batch) or a stale coordinator cache
  (failed poll cycles leave old data behind — the same frozen sample must not
  be judged repeatedly) now resets both the divergence and the clean-re-arm
  streak, so the "another controller?" warning can only latch from consecutive
  fresh readings.
- **MQTT retained cleanup is per-topic.** A failing retained `/config` delete no
  longer skips the more important `/available = offline` correction.

### Changed
- Documented battery-control coexistence limits in `README.md` (single inverter; do not
  run KORE's Modbus battery control alongside native Smart AC Charge / time-control /
  dynamic-tariff modes, MDC battery control, or EEBus; §14a import limit throttles
  grid-charging). Added an `AGENTS.md` note.
- Protective comment on Modbus register 588 (battery type): it is intentionally `UINT16`
  (Kostal corrected it u32→u16 in FW 3.04.01); do not revert to `UINT32`.

### Notes
- Verified non-issues (no change needed): reg 588 already read as u16; the FW-3.05 Modbus
  max charge/discharge registers (1280/1282) are already implemented; 21 kW/13.5 kW and
  ≤820 V are not clipped.
- Follow-ups that require real-hardware validation (auto-disabling native battery levers,
  native-mode/MDC detection, SunSpec-802 SoH, HELIVOR mapping) are tracked in
  `HARDWARE_VALIDATION_TODO.md`.

## [3.0.2] — 2026-06-28 — Self-healing MQTT bridge startup

### Fixed
- **MQTT bridge no longer aborts integration setup when the broker is briefly
  unavailable.** If the MQTT broker was not connected at setup time (e.g. the
  MQTT integration finished connecting *after* this one, or a CPU-loaded startup
  delayed the broker), the bridge's first publish raised
  `HomeAssistantError: mqtt_broker_error`, which propagated out of
  `async_setup_entry` and failed the **whole** integration (`Error setting up
  entry … for kostal_kore`) — and Home Assistant did not retry, so it stayed
  broken until a manual reload.
- The bridge now **self-heals**: the first start is attempted immediately, and
  on a broker error it retries in the background with exponential backoff
  (5 s → capped at 5 min, up to 12 attempts), starting automatically as soon as
  the broker becomes reachable. A failed start never aborts setup; partial
  wiring is rolled back, and the retry task is cancelled cleanly on unload.
- `async_setup_entry` additionally guards the bridge start so any unexpected
  error is logged and setup continues without the optional bridge.

## [3.0.1] — 2026-06-28 — Current-HA compatibility & hardening

Stable patch release. Fixes a crash when opening the integration options on
current Home Assistant, raises the minimum HA to the version that provides the
framework `OptionsFlow.config_entry` property, adds a current-HA-Python CI leg,
and clears the open security alerts. No functional changes to data collection
or control.

### Fixed
- **Options flow crash on current Home Assistant** — `KostalPlenticoreOptionsFlow`
  assigned `self.config_entry`, which Home Assistant turned into a read-only
  property (`AttributeError: property 'config_entry' … has no setter`, hard since
  HA 2025.12). The flow now relies on the framework-provided `config_entry`
  property and no longer assigns it, so opening the integration options works on
  current HA. Surfaced by the new Python 3.14 / current-HA CI leg.

### Changed
- **Minimum Home Assistant raised to 2024.12.0** (`manifest.json`, `hacs.json`,
  `README.md`) — required for the auto-provided `OptionsFlow.config_entry`
  property, and consistent with the `DataUpdateCoordinator` `config_entry`
  support the integration already assumes.
- **Honest quality self-assessment** — `quality_scale.yaml` previously claimed
  `platinum` with `test-coverage`/`test-coverage-full` marked done ("100% across all
  integration modules, 133 tests"), but `.coveragerc` omits 39 of 56 modules from the
  enforced gate. The two coverage rules are now `todo` (pointing at
  `COVERAGE_ROADMAP.md`), the test count corrected to 906, and the tier set to the
  honest `bronze` (gated by the open coverage rule; most higher rules are still met
  individually).
- **Removed coverage-padding tests** — `Tests/test_platinum_features.py` now keeps only
  the two behaviour tests (Modbus exception hierarchy and parsing); the `assert True` /
  `assert hasattr(...)` "platinum feature" tests that verified no behaviour were dropped.
- **Migration forward-compat coverage** — added an end-to-end
  migrate → `finalize_legacy_cleanup` test asserting the device ends with only the
  `kostal_kore` identifier (the domain-scoped state HA 2026.8 requires);
  `MIGRATION_ARCHITECTURE.md` updated to record that the rewrite is implemented + tested.

### Security
- **Workflow token least-privilege** — `ci.yml` and `hacs-validation.yml` now declare
  `permissions: contents: read`, resolving the two CodeQL "workflow does not contain
  permissions" alerts.
- **Removed vendored `pykoplenti-master/uv.lock`** — the upstream library's dev
  lockfile was the sole source of all 25 Dependabot alerts (aiohttp, black, pytest,
  virtualenv, uv, filelock, idna). It is never installed or used by KORE (CI installs
  `pykoplenti==1.5.0` from PyPI; `aiohttp` comes from Home Assistant core), so
  removing it clears every alert without changing any shipped dependency.
- **Modbus proxy bind-address guardrail** — a malformed bind value is coerced to the
  loopback default in the options flow, and the proxy logs a clear warning when it binds
  to a non-loopback address (LAN exposure of the inverter control proxy).

### CI
- **Test against current Home Assistant Python** — the CI test/typecheck job now runs
  on a Python matrix: `3.14` (the version current Home Assistant requires, ADR-0020)
  and `3.12` (the manifest floor, HA 2024.12). Smoke tests now always cover the Python
  runtime current HA ships with; bump the upper version when HA raises its minimum
  Python. mypy runs on the floor leg only — current HA source uses Python 3.14-only
  syntax that mypy cannot parse under the 3.12 target.
- **Ruff lint gate** — CI now runs `ruff check` (pyflakes, import-sort, whitespace) over
  the integration and tests; `ruff.toml` added and `ruff` added to test requirements.
  Adoption applied only safe autofixes (sorted imports, whitespace/f-string cleanup) and
  baselined existing violations with inline `# noqa`. `F401`/`F841` are marked unfixable
  so ruff never deletes the imports this codebase re-exports for `module.attr` test access.
  The gate surfaced a dead duplicate test (`test_battery_soh_calculator.py` defined
  `test_schedule_save_coalesces_concurrent_calls` twice — the first never ran), now removed.
  Formatter adoption (`ruff format`) is deferred to its own PR.

### Docs
- **evcc proxy guide** — `PROXY_SETUP.md` now recommends the `kostal-plenticore-gen2`
  template for **all** inverter generations (G1/G2/G3); the legacy `kostal-plenticore`
  name is still accepted by evcc via `covers:` (evcc PR #30854) but no longer advised.
- **evcc `batteryMode` conflict note** — Documented that evcc's gen2 `batteryMode`
  cyclically writes registers 1034/1038/1040 — the same registers KORE controls — so
  evcc battery control and an internal KORE controller (SoC controller, GridGuard,
  Block Battery Charging) must not run simultaneously (`PROXY_SETUP.md`, `README.md`).
- **evcc `batteryMode` register mapping** — `PROXY_SETUP.md` now documents the per-mode
  register/value mapping (`charge`→1034 negative W, `hold`→1040=0, `holdcharge`→1038=0)
  and advises configuring `maxchargepower` (W) instead of the deprecated `maxchargerate`
  (%), plus a minimum-evcc-version caveat (evcc PRs #26169 / #26515 / #27161 / #30853).
- **evcc `endianness` note** — Documented that the evcc template's `endianness` parameter
  must match the byte order KORE auto-detects; since evcc PR #30862 a mismatch also
  corrupts the PV-energy reading (register 1056) (`PROXY_SETUP.md`).

## [3.0.0] — 2026-05-24 — Production readiness

### Added
- **REG 1038 owner arbitration** — Grid Feed-In Optimizer, SoC Controller, and
  Block Battery Charging mutually exclude writes to `bat_max_charge_limit`
  (register 1038). Turning on a second feature raises a clear `HomeAssistantError`.
- **`slow_poll_stale` coordinator flag** — Exposed in debug bundles and
  coordinator state when slow-register data is merged from a failed refresh.
- **Service translations** (`translations/en.json`) for migration, orphan-history,
  and debug-bundle services.
- **Startup setup trace logging** — Filter logs with `Kostal setup trace` to
  follow config-entry phases, platform timing, entity batches, reload triggers,
  and unload steps.
- **Orphan-history MVP** — `scan_orphan_history` / `apply_orphan_history_mapping`
  services and `docs/migration_orphan_history.md`.

### Changed
- **Integration name and version** — Dropped “Experimental Alpha”; release **3.0.0**.
- **`export_debug_bundle`** — Passwords, service codes, and other sensitive keys
  are redacted via `async_redact_data` before writing JSON to `/config/www/`.
- **Config flow / number audit labels** — `write_access` and write-audit `user_type`
  use `CONF_INSTALLER_ACCESS` only (no `CONF_SERVICE_CODE` fallback).
- **Modbus proxy REG 1038 arbitration** — External FC06/FC16 writes to register
  1038 are rejected while an integration feature holds the owner lock (evcc,
  iobroker, etc.).
- **Grid Feed-In Optimizer** — `modbus_read_degraded` attribute; control-loop
  `finally` always restores charge limit and releases REG 1038.

### Fixed
- **Debug bundle secret leak** — `modbus_snapshot` / `rest_snapshot` were written
  unredacted; now covered by the same `TO_REDACT` set as config diagnostics.
- **Isolation restore poisoning** — Persisted isolation sentinel values are no
  longer seeded into the health-monitor deque on startup or re-saved to disk.
- **REG 1038 contention** — Three features could overwrite each other's charge
  limit without coordination.
- **Dead lifecycle keys** — Removed unused `KEY_SETUP_IN_PROGRESS` /
  `KEY_UNLOAD_IN_PROGRESS` from `__init__.py` (options reload guard uses
  `ConfigEntryState.LOADED` since PR #51).
- **Shutdown poll / unload** — `ModbusShutdownAbort` during reload; Modbus
  shutdown ordering and `_closing` flag (PRs #35–#51 on `main`).
- **Bug #11** — Dynamic PV per-string energy statistics for 1–6 strings.
- **Bug #1 regression guard** — `FullChargeCap_E` remains **Ah**, not kWh.

### Documentation
- **LEARNINGS §59–§60** — PR #47 merge and installer-access fix; removed stale
  “PR #47 in draft” / service-code fallback wording.
- **`services.yaml`** — Debug bundle description matches redaction behaviour.

## [2.16.10-rc.6] — 2026-05-22 — Reload-Loop Hotfix (b8→b9)

### Fixed
- **Modbus shutdown race during reload** (Cursor PR #35). After upgrading to
  v2.16.12b8, some installations showed a slow/messy reload sequence that
  looked like an initialization loop, with `SoC controller stop timed out
  after 5.0s during unload`, `Connection lost reading … reconnecting` *during*
  the unload, and `pymodbus: transaction_id mismatch` errors. Root causes:
  1. `ModbusDataUpdateCoordinator.async_shutdown()` did not call
     `super().async_shutdown()`, so the DataUpdateCoordinator's scheduled
     polls kept firing while the TCP client was being disconnected.
  2. Unload order stopped the SoC controller **before** shutting down Modbus,
     so `_write_normal()` (the safe-default restore) held the connection busy
     while background reads tried to use the same socket — 5s timeout.
  3. `read_register()` attempted a reconnect after `disconnect()` had already
     started, racing with the teardown.
  4. The options-update listener fired during the reload window (entry state
     `SETUP_RETRY` / `SETUP_IN_PROGRESS`) which could cascade into a second
     reload.
- **Fixes applied:**
  - `modbus_coordinator.async_shutdown()` now calls
    `super().async_shutdown()` first to stop scheduled polls before the TCP
    disconnect runs. `_async_update_data` raises `UpdateFailed` when the
    client is closing.
  - `modbus_client._closing` flag suppresses reconnect attempts during
    shutdown. `connect()`, `reconnect()`, and the `read_register()` exception
    path all check this flag.
  - Unload order changed to **Proxy/MQTT → Modbus shutdown → SoC stop** in
    both `async_unload_entry` and `_rollback_setup`.
  - `BatterySocController._write_normal()` skips the register restore if the
    Modbus client is closing or disconnected (prevents the 5s timeout).
  - `_async_options_updated` ignores updates unless
    `entry.state is ConfigEntryState.LOADED` — eliminates the reload-during-
    setup-retry cascade.
- **Listener cleanup** (orthogonal): `_feed_health_data` (`__init__.py`) and
  `_feed_rest_soh` (`sensor.py`) listener subscriptions now capture their
  unsubscribe handles and tie them to `entry.async_on_unload`. Without this,
  reloads left stale closures bound to the previous cycle's
  `health_monitor` / `degradation_tracker` / `battery_soh_calc` objects.

### Tests
- `Tests/test_modbus_client.py::test_read_skips_reconnect_when_closing` —
  verifies `read_register` aborts with `ModbusConnectionError("aborted
  during shutdown")` and does not call `reconnect()` when `_closing=True`.
- `Tests/test_modbus_integration.py::test_options_updated_ignored_when_entry_not_loaded_state`
  — verifies the `ConfigEntryState.LOADED` guard.

### Mitigation note for affected users
- Users who upgraded directly from b7→b8 and experienced the slow setup/loop
  can downgrade to b7 via HACS as an immediate workaround, then update to
  b9 once tagged.
- Running `kostal_plenticore` (legacy) alongside `kostal_kore` increases the
  chance of seeing the symptom because both clients share the inverter's
  modest concurrent-connection budget. Disable the legacy integration if
  only KORE is in use.

---

## [2.16.10-rc.5] — 2026-05-22 — Battery SoH Calculator, Sentinel Filters, Race Condition Fixes

### Added
- **Battery SoH Calculator** — New module `battery_soh_calculator.py` derives
  State-of-Health from Modbus telemetry without relying on the inverter's own
  (often unreliable) SoH register. Two complementary methods:
  - *Capacity-ratio SoH*: baseline = highest work-capacity ever observed
    (persisted across restarts via `Store`). Current SoH = current / baseline × 100.
    Baseline self-calibrates upward during early commissioning cycles (0.5 % threshold),
    protected by a 10 MWh sanity ceiling against corrupted Modbus frames.
  - *5-year OLS projection*: linear regression of `capacity_wh` vs `discharge_kwh`
    (industry-standard axis, discharge only). Extrapolates 5 years using observed
    annual throughput rate. Requires ≥ 30 samples AND ≥ 30 days observation window
    before reporting (gate prevents spurious early projections). Minimum 3-hour
    sampling interval, rolling 500-sample window.
  - Store schema versioned at **v2**: v1 used `charge + discharge` as throughput
    axis (double-counting); v2 uses discharge only. Migration drops v1 samples
    but preserves baseline (capacity reading, axis-independent).
- **Battery SoH Entities** — Two new diagnostic sensors backed by the calculator:
  - `sensor.*_battery_soh_calculated` — live capacity-ratio SoH in %. Attributes:
    `source`, `baseline_wh`, `current_wh`, `baseline_age_days`, `total_discharge_kwh`,
    `total_charge_kwh`, `cycles_observed`, `samples`.
  - `sensor.*_battery_soh_projection_5y` — 5-year OLS extrapolation in %. Attributes:
    `source`, `degradation_per_kwh`, `annual_discharge_kwh`, `samples`,
    `projection_reliable` (False until 30 samples / 30 days met).
  Both are `EntityCategory.DIAGNOSTIC`, unavailable until sufficient data exists.
- **REST SoH listener** — `sensor.py` now feeds the inverter's own REST-reported
  battery SoH into `health_monitor` and `degradation_tracker` via
  `process_data_update_coordinator.async_add_listener`. NaN/Infinity guard applied
  before forwarding. Fixes "Unknown" state on `Battery Health (SoH Trend)` and
  `Battery Health Warning` entities that previously never received data.
- **Isolation resistance sentinel filter** — Central constant
  `ISOLATION_SENTINEL_OHM = 65_535_000.0` (`= 0xFFFF × 1000`, UINT16-max
  multiplied by the inverter's kΩ→Ω scale factor) added to `helper.py`.
  The sentinel value is now rejected in `health_monitor.py`, `degradation_tracker.py`,
  and the Modbus coordinator's isolation restore/save path, preventing a spurious
  maximum reading from being persisted and flattening the isolation history graph.
- **Orphan-history `wr_`/`wr2_` prefix support** — `orphan_history.py` now
  recognises legacy entity IDs containing `.wr_` and `.wr2_` (dot-anchored to
  prevent substring false positives). Suffix-stripping also extended for `wr_` /
  `wr2_` prefixes. Covers WR2 (second inverter) legacy Plenticore naming.
- **Grid Feed-In Limiter race condition fix** — `GridFeedInLimiterSwitch` is now
  pre-instantiated in `__init__.py` before `async_forward_entry_setups` runs.
  The `switch` platform reads the pre-built instance from `entry_data` rather
  than constructing a new one. Eliminates the NUMBER/SWITCH platform setup race
  where the switch entity could be registered before the number entity had set
  the initial limit, causing the first write to use a stale value.

### Fixed
- **Worktime outlier false-positive** — Modbus register 144 (`worktime`, lifetime
  counter in seconds) triggered the global absolute-limit outlier guard at ~4
  months uptime. Added register-specific override in `OUTLIER_ABS_LIMIT_OVERRIDES`
  (`144: 10_000_000_000.0`, i.e. > 300 years headroom) so the counter is never
  rejected as an outlier.

### Tests
- `Tests/test_battery_soh_calculator.py` — 38 tests: baseline raise threshold,
  sentinel rejection, OLS accuracy, `denom == 0` edge case, `d_sec <= 0` edge
  case, store migration v1→v2 (samples dropped, baseline kept), save-failure
  swallowing, partial-None attribute paths, discharge-only axis verification,
  projection gate (samples + time window both required), `_opt_float` edge cases.
- `Tests/test_battery_soh_entities.py` — 8 tests: availability gating on both
  sensors, value rounding (2 decimal places), `source` attribute propagation,
  partial-None attribute passthrough, `projection_reliable` flag, factory
  `create_battery_soh_sensors` unique-ID and coordinator wiring.
- `Tests/test_health_monitor.py` — added `test_isolation_sentinel_65535000_skipped`.
- `Tests/test_orphan_history.py` — added `test_scan_orphans_sync_recognizes_wr_prefix`
  and `test_scan_orphans_sync_wr_anchor_avoids_substring_false_positives`.
- `Tests/test_modbus_client.py` — added worktime outlier coverage test.

---

## [2.16.10-rc.4] — 2026-05-19 — 100% Branch Coverage

Final push to reach enforced 100% branch + statement coverage on all measured
files. Includes a latent runtime bug fix in the migration check.

### Fixed
- **`__init__.py` migration check**: Removed reference to
  `RegistryEntry.original_unit_of_measurement` which does not exist on the
  supported HA version range. `unit_of_measurement` alone is the correct
  attribute — it already holds the effective persisted unit (user override or
  first-registration value). The original code was a latent `AttributeError`
  waiting to fire on any installation that had migrated a WorkCapacity entity.
- **mypy**: Zero errors after the `original_unit_of_measurement` removal.

### Tests
- **`test_init.py`**: Added 2 migration-check tests covering both branches of
  the WorkCapacity unit check (Ah → issue created; Wh → issue cleared). The
  "clear" path uses `_DummyPlenticore` + direct `async_setup_entry` call to
  prevent HA's platform setup stack from touching the entity registry between
  pre-fill and the migration check.
- **`test_modbus_integration.py`**: Added 4 tests covering previously-missed
  branches: MQTT bridge with empty identifiers (device_id falls back to
  entry_id), MQTT bridge with a non-matching identifier before a matching one
  (loop-continues path), `_async_options_updated` when entry_data is absent,
  and `_async_options_updated` when options changed since last setup.

## [2.16.10-rc.3] — 2026-03-29 — CI Fixes, Test Coverage, QA Regression Fixes

Third pass: CI compliance (mypy, test coverage 100%), plus self-review
regression analysis that found and fixed 4 real bugs introduced by prior fixes.

### Fixed — CI Compliance
- **mypy**: Replaced function-attribute debounce pattern (`_feed_health_data._clear_sent`) with closure-captured dict to satisfy mypy `attr-defined` when `@callback` is properly typed in CI.
- **test coverage**: Added 17+ test functions across `test_phase5_coverage.py`, `test_helper.py` to reach 100% branch coverage on all 9 measured files.
- **test assertion**: Fixed stale `format_round_back(4.4) == "4"` → `"4.4"` to match new fractional-precision behavior.

### Fixed — Regressions Found by QA Self-Review
- **coordinator.py (R5)**: `_fetch_device_metadata` now catches `asyncio.TimeoutError` in addition to `TimeoutError`. Required because `get_hostname_id` now re-raises the original `asyncio.TimeoutError` instead of wrapping it in `ApiException`.
- **charge_block_switch.py (R7)**: Restored `try/except` in `_write_block()` — a failed Modbus write no longer propagates unhandled through `async_turn_on()`, which would leave the switch in an inconsistent state (keepalive not started, `_is_on` not set). `async_turn_on` now discards the snapshot on write failure and returns gracefully.
- **__init__.py (R1)**: `async_setup_entry` now clears both legacy unscoped issue IDs (`kostal_kore_auth_failed`) AND new entry-scoped IDs (`kostal_kore_{entry_id}_auth_failed`). Prevents phantom repair issues surviving an upgrade from the old ID scheme.
- **notifications.py (P1)**: `notify_safety_clear` now fires all dismiss calls via `asyncio.gather()` instead of sequential awaits. Also dismisses legacy unscoped notification IDs for upgrade compatibility.

### Added
- **Backlog implementation wave completed**:
  - Event intelligence coordinator with bounded history + dedup/cooldown.
  - Optional KSEM coordinator and source-precedence diagnostics entities.
  - Modbus register coverage expansion and data-quality guards.
  - Advanced write safety controls (allowlist, arming, validation, verification).
- **Guarded migration services**:
  - `kostal_kore.adopt_legacy_entity_ids` for safe registry rebind previews/applies.
  - `kostal_kore.copy_legacy_history` for optional advanced recorder metadata merge.
- **Project learnings doc**: Added `LEARNINGS.md` with validated behavior and policy decisions.
- **Migration architecture decision record**: Added `MIGRATION_ARCHITECTURE.md` documenting known limitations and future-proofing plan for legacy device migration.

### Changed
- **Markdown documentation sweep**: Synced all maintained `.md` files with current `kostal_kore` naming, migration flow, and access model.
- **Developer docs refresh**: Updated `QUICK_REFERENCE.md`, `AI_DOCUMENTATION.md`, and `ENTITY_REFERENCE.md` to remove stale paths/versions and align with optional Modbus/MQTT architecture.
- **Agent runbook refresh**: Updated `AGENTS.md` test-count guidance and mypy path to current repository layout.
- **Obsolete guide cleanup**: Removed untracked/ignored `custom_components/kostal_kore/DEVELOPMENT_GUIDE.md` and consolidated references to maintained docs.
- **Auto-discovery documentation clarified**: discovery is best-effort and manual host entry remains primary fallback in segmented networks.
- **Write model clarified**: battery charge/discharge setpoint control is documented as Modbus-only by design.
- **Operations docs extended**: Added guarded migration service usage, grid feed-in optimizer behavior, and `Isolation Resistance = unknown` troubleshooting notes across README/LEARNINGS/migration guides.

### Fixed
- **REST write safety policy**: blocked unsupported REST battery charge/discharge setpoint write targets to avoid non-deterministic behavior.

## [2.16.10-rc.2] — 2026-03-28 — Codex QA Hardening Pass (continued)

Second round of Codex static analysis review. Focused on multi-inverter
notification collisions, hass.data store lifecycle, firmware edge cases,
and fire safety learning for 3-string systems. Includes a self-review
pass that caught regressions in the initial fixes.

### Fixed — Multi-Inverter Notification Scoping
- **charge_block_switch.py**: notification ID scoped by `entry_id`; notification dismissed on turn-off and entity removal.
- **battery_soc_controller.py**: added `entry_id` parameter; notification ID scoped by `entry_id`.
- **battery_test.py**: added `entry_id` parameter; notification ID scoped by `entry_id`.
- **notifications.py / diagnostic_entities.py / repairs.py** (prior session): all notification and repair IDs already scoped by `entry_id`.

### Fixed — hass.data Store Lifecycle
- **helper.py**: `integration_entry_store()` returns detached empty dict when entry has been unloaded, preventing ghost store resurrection after `async_unload_entry`.
- **text.py** (prior session): uses `.get()` instead of `.setdefault()` for same reason.

### Fixed — Firmware Edge Cases
- **diagnostics.py**: `StringCnt` clamped to `[0, MAX_SANE_STRING_COUNT]` to prevent empty or oversized feature probe from malformed firmware data.
- **switch.py**: `StringCnt` clamped to `[0, MAX_SANE_STRING_COUNT]` with warning log on out-of-range values to prevent shadow-management stall.
- **const.py**: shared `MAX_SANE_STRING_COUNT = 6` constant for consistent bounds across modules.

### Fixed — Fire Safety
- **fire_safety.py**: DC ratio learning generalized from 2-string-only to all multi-string systems. Uses deviation-from-equal-share metric instead of min/max ratio, which was unstable for 3+ strings.
- **fire_safety.py**: `_is_stable_ratio()` updated to check jitter of the deviation metric (< 0.10 threshold) instead of relative deviation from ratio mean.

### Fixed — Platform Setup
- **binary_sensor.py**: removed early return on missing `health_monitor` so fire-safety binary sensors are created independently in partial-init scenarios.
- **binary_sensor.py**: updated docstring to reflect health + fire-safety scope.
- **binary_sensor.py**: migrated from `AddEntitiesCallback` to `AddConfigEntryEntitiesCallback` compat shim.
- **manifest.json**: `loggers` updated from `["kostal"]` to `["custom_components.kostal_kore", "pykoplenti"]`.

### Breaking Changes (minor)
- Persistent notification IDs for charge block, SoC controller, and battery test now include the config entry ID. Existing automations that match on the old global notification IDs (e.g. `kostal_charge_block`, `kostal_soc_controller`, `kostal_battery_test`) must be updated to include the entry ID suffix.

## [2.16.10-rc.1] — 2026-03-28 — Codex QA Hardening Pass

Systematic code audit driven by Codex static analysis feedback. Each finding
was manually validated before implementation. ~50 findings reviewed across
15+ files; ~35 confirmed valid and fixed, ~15 rejected as false positives or
already covered by prior work.

### Fixed — Sensor & Entity Lifecycle
- **sensor.py**: `PlenticoreCalculatedSensor` missing cleanup in `async_will_remove_from_hass` — listeners now properly unsubscribed on entity removal.
- **sensor.py**: DC-string detection threshold `<= 1` → `< 1` — a single DC string is valid, only zero is not.
- **sensor.py**: `PreferredGridPowerSensor.available` now checks coordinator data availability instead of always returning `True`.
- **sensor.py**: `_virt_` filter in availability check prevented legitimate virtual sensors from reporting available.

### Fixed — Number Platform & Keepalive
- **number.py**: G3 keepalive inner write failures are now caught individually, logged as warnings, and abort after 3 consecutive failures (`_MAX_CONSECUTIVE_KA_FAILURES`).
- **number.py**: Registry migration `expected_unique_ids` changed from non-deterministic `set` to sorted list; migration target uses `canonical_uid` instead of `next(iter(set))`.

### Fixed — Coordinator & Setup Lifecycle
- **coordinator.py**: Added `_fetch_refcount` (defaultdict) for reference-counted `start_fetch_data`/`stop_fetch_data` — prevents premature removal when multiple consumers share a fetch key.
- **__init__.py**: Early `async_unload()` on `plenticore.async_setup()` failure was already present; added full `_rollback_setup()` for platform-forwarding failures (SoC controller, Modbus proxy, MQTT bridge, plenticore session).

### Fixed — Switch Platform
- **switch.py**: Three shadow management API calls (`_async_query_string_count`, batch DC-string features, per-string fallback) now wrapped with `asyncio.wait_for(timeout=SWITCH_SETTINGS_FETCH_TIMEOUT_SECONDS)`.

### Fixed — Modbus Stack
- **modbus_registers.py**: Register 529 renamed from `REG_BATTERY_OPERATION_MODE` to `REG_BATTERY_WORK_CAPACITY_SUNSPEC` (unit: Wh) to match SunSpec semantics.
- **modbus_client.py**: Added register count validation (`len(resp.registers) != count` → `ModbusReadError`).
- **modbus_client.py**: `_classify_exception_response` fallback changed from `ModbusReadError` to `ModbusClientError` for non-read exception paths.
- **modbus_proxy.py**: FC16 (Write Multiple) now validates `quantity` range (1–123) and `byte_count == quantity * 2` consistency.
- **modbus_proxy.py**: Forwarding failures (read, write-single, write-multiple) now return Modbus exception **0x04** (Server Device Failure) instead of **0x02** (Illegal Data Address) — prevents clients from permanently blacklisting valid registers.
- **modbus_proxy.py**: Incoming unit-ID is now checked against configured `self._unit_id`; mismatches return **0x0B** (Gateway Target Device Failed to Respond).

### Fixed — System Health & Monitoring
- **system_health_check.py**: `active_warnings` attribute replaced with `active_warning_count` + ParameterTracker sample extraction.
- **system_health_check.py**: Added missing `self.info_count: int = 0` to `_HealthReport`; info-level findings now increment `info_count` instead of `pass_count`.
- **health_monitor.py**: Added missing `pm_cos_phi` to `all_trackers` property.

### Fixed — Config Flow & Security
- **config_flow.py**: Replaced TCP port probe (`_probe_tcp_port`) with `_probe_kostal_api` using unauthenticated `client.get_version()` — eliminates discovery credential spray risk (P1).
- **config_flow.py**: Entire validation flow wrapped in single `asyncio.wait_for(timeout=CONNECTION_TEST_TIMEOUT_SECONDS)`.
- **config_flow.py**: Modbus smoke test counts `reg_failures`; `test_passed = False` when all register reads fail.
- **config_flow.py**: Reauth flow pins host to `existing_entry.data[CONF_HOST]` — prevents host spoofing during reauthentication.

### Fixed — Fire Safety
- **fire_safety.py**: `clear_stale_alerts(pv_active)` moved before standby/off early return — stale alerts are now cleaned up even when inverter is idle.
- **fire_safety.py**: Alert deduplication via `active_keys` set of `(category, risk_level)` — prevents repeated alerts for the same condition.

### Fixed — Battery Test
- **battery_test.py**: Added `_original_charge_limit` / `_original_discharge_limit` snapshot in `_preflight()`.
- **battery_test.py**: `_write_normal()` restores original limits on test completion; falls back to `_DEFAULT_LIMIT_W = 20000.0` if snapshot is missing.

### Fixed — Migration Services
- **migration_services.py**: `_normalise_mapping_rows()` detects many-to-one target conflicts via `target_sources` dict; raises `vol.Invalid` on collision.
- **migration_services.py**: `_ensure_guard_confirmed()` now binds a SHA-256 payload fingerprint — prevents TOCTOU tampering between preview and apply.

### Fixed — Helper Utilities
- **helper.py**: `format_float()` and `format_energy()` return `None` for `NaN`/`Inf` values instead of propagating them to entity state.
- **helper.py**: `get_hostname_id()` re-raises original exceptions instead of wrapping them in `ApiException` — preserves exception type for callers.

### Fixed — MQTT Bridge (prior session)
- **mqtt_bridge.py**: Listener leak on reconnect, idempotency guard, rate-limit ordering, payload validation.

### Fixed — Test Infrastructure
- **pytest.ini**: Suppressed coroutine-unawaited and asyncio-loop-scope warnings.
- **Tests/test_health_monitor.py**: Updated `all_trackers` assertion from 21 → 22 after `pm_cos_phi` addition.

### Known Issue — Legacy Migration Architecture
- Device identifiers are not rewritten from `("kostal_plenticore", serial)` to `("kostal_kore", serial)` during migration. This cross-domain device-linking pattern will break in HA Core 2026.8. See `MIGRATION_ARCHITECTURE.md` for the remediation plan.

### Strings
- **strings.json**: Timeout error now has its own message instead of mapping to `cannot_connect`. Reauth flow: added description text, changed host label to clarify it is read-only.

## [2.16.0-alpha.4] - 2026-03-01

### Added
- **Two-step legacy migration flow**: New button actions for (1) import/migrate and (2) delayed cleanup.
- **Registry migration routine**: Added migration logic to rebind entity/device registry records from old entry to new entry.
- **Migration tests**: Added dedicated tests for legacy migration behavior and button setup coverage.

### Changed
- **Button platform scope**: Button platform now loads for every entry (migration button always available), while Modbus-only buttons remain conditional.
- **Docs**: README now includes two-step migration guidance from old plugin.
- **Docs / provenance**: Added explicit credits and transparency disclosure (thanks to `@stegm`, AI-assisted coding disclosure, manual validation note by `@Puma7`).
- **Docs / MQTT examples**: Updated `PROXY_SETUP.md` example topic prefix from `kostal_plenticore/...` to `kostal_kore/...`.

## [2.16.0-alpha.2] - 2026-03-01

### Added
- **First-run setup wizard**: Initial setup now includes a second guided step to directly enable Modbus TCP, MQTT bridge, and Modbus proxy.
- **Best-effort auto-discovery**: If host/IP is left empty, setup now probes local IPv4 networks for reachable inverter candidates.
- **Access profile detection**: Setup now stores detected account role and installer-write capability (`access_role`, `installer_access`).
- **Plugin logo asset**: Added `docs/assets/kostal_kore_logo.svg` and integrated it into `README.md`.

### Changed
- **Installer gating basis**: Write permission checks now prioritize detected installer access, with service-code fallback for legacy entries.
- **Integration domain/path branding**: Switched release metadata and package domain to `kostal_kore` and `custom_components/kostal_kore`.
- **MQTT topic prefix / notifications**: Prefix moved from `kostal_plenticore` to `kostal_kore`.

### Fixed
- Setup UX now supports both manual host entry and discovery fallback without forcing the user into separate flows.
- Initial setup can activate Modbus/MQTT/proxy immediately, instead of requiring a post-install options roundtrip.

## [2.16.0-alpha.1] - 2026-03-01

### Added
- **HACS Alpha Release Metadata**: `hacs.json`, explicit `LICENSE`, updated manifest links (`documentation`, `issue_tracker`) and minimum Home Assistant version metadata.
- **Proxy Security Hardening**:
  - New option `modbus_proxy_bind` (default `127.0.0.1`) to avoid accidental network-wide exposure.
  - Installer access is now required for battery-control writes via Modbus proxy and MQTT bridge.
- **Worldwide Grid Profile Adaptation**:
  - Fire safety, health monitor and diagnostics now adapt thresholds to detected **50/60Hz** and **120/230V** profiles.
- **Inverter-size-aware control limits**:
  - New `power_limits.py` helper to derive safe limits from `inverter_max_power` instead of fixed 20kW assumptions.

### Changed
- **SoC Controller / charge blocking / feed-in optimizer** now clamp and restore power limits based on inverter capabilities.
- **Modbus device info polling** now includes `num_bidirectional` for better DC3/battery topology handling.
- **Version** bumped from `2.15.0` to experimental `2.16.0-alpha.1`.

### Fixed
- Removed fixed 20kW restore values in several control paths that could conflict with small inverters (e.g. 1kW/3kW/5kW systems).
- Modbus proxy FC16 arbitration now checks range overlap for protected battery registers (not only start address).

## [2.15.0] - 2026-03-01

### Added
- **Modbus TCP Proxy Server** (`modbus_proxy.py`) — Lokaler TCP-Proxy (Port 5502) für evcc und andere externe Systeme. Nur EINE Modbus-Verbindung zum Wechselrichter nötig.
  - Cache-Hit: Bekannte Register sofort aus dem Coordinator-Cache
  - Cache-Miss: SunSpec-Register (40000+) transparent an den Wechselrichter weitergeleitet
  - **Write-Arbitration**: Batterie-Register werden blockiert wenn der interne SoC-Controller aktiv ist (Modbus Exception 0x06 = Server Device Busy)
  - Konfigurierbar über HA-Oberfläche (Proxy aktivieren + Port)
- **Battery SoC Controller** (`battery_soc_controller.py`) — Automatische Lade-/Entladesteuerung auf einen Ziel-SoC.
  - `number.XXX_battery_target_soc` — Slider 10-95%
  - `number.XXX_battery_max_charge_power` — Max. Ladeleistung (W)
  - `number.XXX_battery_max_discharge_power` — Max. Entladeleistung (W)
  - Sichere Stopp-Logik: Direktionaler Vergleich verhindert Überschießen bei Pylontech SoC-Sprüngen
  - Automatischer Reset auf Automatik-Modus bei Ziel, Fehler oder Stopp
- **Battery Test Suite** (`battery_test.py`) — 4-Phasen Lade-/Entladetest mit Pre-Flight-Checks, Live-Monitoring, Keepalive und Debug-Log-Datei.
  - Pre-Flight: WR-Kapazität, HW-Limits, SoC, Temperatur, Hauslast, Isolation
  - Live-Monitoring: Direkter Register-Read alle 10s, Safety-Abbruch
  - Debug-Log: `battery_test_debug.log` mit jedem Register-Read/Write
- **Modbus Batterie-Steuerungsdoku** in `QUICK_REFERENCE.md` — Register-Tabelle, 3 Steuerungsmethoden, evcc-Konfigurationsbeispiele, HA-Automationsbeispiele
- **evcc-Anbindungsdoku** in `PROXY_SETUP.md` — Komplett überarbeitete Anleitung für Modbus TCP Proxy und MQTT Bridge

### Changed
- **Version** von 2.14.3 auf 2.15.0
- **Power Meter Voltage** — Zeigt jetzt 1 Nachkommastelle statt gerundeter ganzer Zahlen
- **DC-String Vergleich** — Nutzt `num_bidirectional` (Modbus Register 30) um DC3 als Batterie zu erkennen und aus PV-Vergleichen auszuschließen
- **Battery SoH 0%** — Wird als "nicht verfügbar" behandelt statt als kritische Warnung

### Fixed
- **Falsche DC-String Sicherheitswarnungen** — Verschiedene String-Ausrichtungen (Süd/Nord, Y-Adapter) lösen keine Fehlalarme mehr aus. Ratio-Learning erkennt stabile Leistungsverhältnisse.
- **Batterie-Steuerung: Vorzeichenkonvention** (Kostal §3.4) — Register 1034: negativ=Laden, positiv=Entladen. War invertiert implementiert.
- **Batterie-Steuerung: Deadman-Switch** — Keepalive läuft jetzt VOR den langsamen Monitor-Reads. Intervall 15s statt 25s. Verhindert Timeout des G3-Fallback-Timers.
- **G3 Firmware-Bug REG 1080** — `battery_mgmt_mode` meldet immer 0 obwohl externe Steuerung aktiv. Herabgestuft zu Warnung, Schreibtest ist der echte Gate-Keeper.
- **Batterie-Test: WR-Abschaltung bei Phasenwechsel** — Kein Reset zwischen Phasen, direkter Übergang verhindert Standby-Abschaltung des WR bei Nacht.

## [2.9.0] - 2026-02-26

### Added
- **ARCHITECTURE.md** — Konzeptdokument für die perfekte REST/Modbus-Parallelisierung (Unified Coordinator, Request Scheduler, Datenquellen-Mapping, Failover-Strategie, Migrationsplan).
- **LEARNINGS.md** — Gesammelte Erkenntnisse aus dem gesamten Projekt: Hardware (10 Punkte), Software-Architektur (7), Sicherheit (6), Diagnose (5), Performance (3).

### Changed
- **REST API Polling verlangsamt wenn Modbus aktiv**: Process Data 10s→60s, Settings 30s→90s. Modbus übernimmt Echtzeit-Daten (5s).

### Fixed
- **DC2/DC3 Sensoren nicht verfügbar** — String Count jetzt primär aus Modbus Register 34 gelesen statt REST API (Timeout-anfällig bei parallelem Polling). Sicherer Fallback auf 2 Strings.
- **PV System Safety "Unsicher" bei Nacht** — Alle Safety-Checks werden bei Inverter-State Off/Standby/Shutdown übersprungen. Isolation-Check prüft ob genug DC-Spannung für valide Messung vorhanden ist.
- **Modbus Diagnostics Button** — "Run Modbus Diagnostics" erstellt einen Report direkt als HA Persistent Notification, kein Terminal nötig.

## [2.8.0] - 2026-02-26

### Added
- **Live Test Tool** (`tools/live_test.py`) — standalone read-only diagnostic script to test Modbus connection before enabling it in HA. Reads all registers, detects endianness, identifies battery type, checks battery management mode, and generates a JSON report for developer analysis.
- **Battery Chemistry Detection** — auto-detects battery chemistry (LFP/NMC) from Modbus register 588 (battery type). Supported brands: BYD, Pyontech, VARTA, Dyness, ZYC (LFP); LG, BMZ, AXIstorage, PIKO (NMC).
- **Per-Chemistry Temperature Thresholds**:
  - LFP (LiFePO4): optimal <30°C, acceptable <40°C, warning >50°C, critical >60°C
  - NMC (Li-ion): optimal <25°C, acceptable <35°C, warning >45°C, critical >55°C
  - Unknown: conservative limits matching NMC
- **Longevity Advisor** — generates actionable tips for extending equipment lifespan:
  - Battery: temperature placement advice, cycle tracking, SoH trend monitoring
  - Inverter: ventilation tips, mounting location advice
  - PV: string imbalance, isolation trend monitoring
- **3 Longevity Sensor Entities**:
  - Batterie Langlebigkeit (battery temp assessment + chemistry-specific tips)
  - Wechselrichter Langlebigkeit (controller temp assessment + ventilation tips)
  - PV-Anlage Langlebigkeit (string health + cabling tips)

### Changed
- **Version** bumped from 2.7.0 to 2.8.0.

## [2.7.0] - 2026-02-25

### Added
- **Smart Diagnostics Engine** — per-area diagnosis with human-readable status and actionable recommendations for each subsystem.
- **5 Diagnostic Area Sensors** — one per subsystem, each showing status (ok/hinweis/warnung/kritisch) with `title`, `detail`, `action` attributes:
  - **Diagnose: DC Solaranlage** — MC4 stecker, string imbalance, cable damage, shading/soiling detection with specific recommendations.
  - **Diagnose: AC Netzanbindung** — phase voltage, frequency, power factor with grid operator contact advice.
  - **Diagnose: Batterie** — temperature, SoH degradation, thermal runaway precursors with evacuation instructions for emergencies.
  - **Diagnose: Wechselrichter** — controller temperature, active errors, communication quality with ventilation/service advice.
  - **Diagnose: Sicherheit** — isolation resistance, fire risk, cable damage with inspection recommendations.

### Changed
- **Reduced INFO spam** — INFO thresholds raised to reduce unnecessary notifications:
  - Controller temperature INFO: 55°C → 62°C (normal summer operation)
  - Battery temperature INFO: 35°C → 38°C (normal during charging)
  - Grid frequency INFO: ±0.2Hz → ±0.3Hz (normal grid variation)
  - Phase voltage INFO: 210-250V → 207-253V (matches EN 50160 standard)
- **Version** bumped from 2.6.0 to 2.7.0.

## [2.6.0] - 2026-02-25

### Added
- **Inverter Health Monitoring System** — tracks 21 parameters with 3-level thresholds (INFO → WARNING → CRITICAL) for long-term health assessment.
- **Health Score** sensor (0-100%) — overall system health derived from all monitored parameters.
- **Parameter tracking** — isolation resistance, controller/battery temperature, battery SoH/cycles/voltage/capacity, grid frequency, phase voltages (1-3), DC string voltages/powers (1-3), cos φ, EVU power limit, active error/warning counts.
- **Trend detection** — rising/stable/falling trend for every parameter based on historical samples. Enables early degradation detection.
- **DC String Imbalance** sensor — detects shading, soiling, or defective panels by comparing string powers (>30% deviation = alert).
- **Phase Voltage Imbalance** sensor — detects grid-side problems from voltage differences between L1/L2/L3.
- **Inverter State Change Counter** — frequent state changes indicate instability.
- **11 Binary Warning Sensors** — isolation, controller overheat, battery health, battery temperature, grid frequency, phase 1/2/3 voltage, DC imbalance, error rate, active errors. All usable as HA automation triggers.
- **PV Fire Safety Early Warning System** — software-based hazard detection (NOT a replacement for AFCI/smoke detectors).
  - **Isolation fault detection** — rapid or gradual drop in isolation resistance (cable damage, water ingress, rodent/bird damage). <50kΩ = EMERGENCY, <100kΩ = HIGH.
  - **DC arc fault indicators** — sudden string power drop or fluctuation while others are normal (loose MC4, damaged cable).
  - **Battery thermal runaway precursors** — temperature >60°C = EMERGENCY, rapid rise >2°C/5min = ELEVATED, voltage anomaly during high temp = cell imbalance warning.
  - **Controller overheating** — PCB >85°C = HIGH, rapid rise >3°C/5min = ELEVATED.
  - **Grid emergency** — frequency ±1.5Hz or voltage >270V/<180V = HIGH.
  - **5 risk levels**: SAFE → MONITOR → ELEVATED → HIGH → EMERGENCY.
  - **Fire safety entities**: Fire Risk Level sensor, Active Safety Alerts counter, PV System Safety (BinarySensor SAFETY class), Isolation Fault Danger, Battery Fire Risk, DC Cable Danger.

### Changed
- **Health thresholds adjusted** — Controller: 55°C info / 70°C warning / 80°C critical. Battery: 35°C info / 45°C warning / 55°C critical. Isolation in kΩ display.
- **Version** bumped from 2.5.0 to 2.6.0.

### Note
The fire safety system is a **software monitoring aid**, NOT a certified fire protection system. It does NOT replace physical safety devices (AFCI, smoke detectors, RCD/GFCI, thermal fuses).

## [2.5.0] - 2026-02-25

### Added
- **Modbus TCP Client** — direct Modbus-TCP connection to the inverter (port 1502) with async I/O, configurable endianness (auto/little/big), and automatic retry for transient faults.
- **Complete Modbus Register Map** — 90+ registers from official Kostal MODBUS-TCP/SunSpec documentation covering device info, power monitoring, phases, DC strings, battery management, G3 limitation, I/O board, and energy totals.
- **MQTT Proxy Bridge** — publishes all Modbus register values to MQTT so external systems (evcc, iobroker, Node-RED) can read inverter data without their own Modbus connection. Accepts write commands via MQTT command topics.
- **Simplified Proxy Topics** for evcc/iobroker: `proxy/pv_power`, `proxy/grid_power`, `proxy/battery_power`, `proxy/battery_soc`, `proxy/home_power`, `proxy/inverter_state` with corresponding `proxy/command/*` write topics.
- **Battery Charge Power Control** — number entity for register 1034 (DC charge power setpoint, -20kW to +20kW). Negative = charge, positive = discharge. Power limits read dynamically from inverter register 531.
- **Battery Management Entities** — Max Charge/Discharge Limits, Min/Max SoC, Active Power Setpoint, G3 Max Charge/Discharge Power.
- **G3 Cyclic Keepalive** — registers 1280/1282 are automatically re-written at `fallback_time/2` intervals to prevent fallback activation, matching the Kostal requirement for cyclic writes.
- **Modbus Connection Test** — two-step options flow: configure settings → automatic connection test (reads product name, serial, state, max power, battery mgmt mode) before saving. Shows clear error report on failure.
- **Reset Modbus Registers Button** — button entity in the HA UI to clear suppressed registers after firmware updates or inverter replacement.
- **Options Flow (GUI)** — configure Modbus TCP (enable, port, unit-id, endianness) and MQTT bridge directly in HA UI under integration settings.
- **`pymodbus>=3.6`** added as dependency for Modbus-TCP communication.
- **`PROXY_SETUP.md`** — documentation with evcc and iobroker MQTT configuration examples.

### Changed
- **pyright compliance** — resolved all 28 pyright errors for full Platinum standard compliance (mypy + pyright both zero errors).
- **Version** bumped from 2.4.1 to 2.5.0.

### Security
- **Defense-in-depth write validation** — NaN/Infinity blocked at 3 layers (entity, coordinator, client). Value range checked before every Modbus write. Integer overflow caught and translated to meaningful errors.
- **Active Power Setpoint** min changed from 0 to 1 (per Kostal docs range 1..100; writing 0 could disable inverter output).
- **Min SoC floor** raised from 0% to 5% to prevent deep battery discharge.
- **MQTT admin register protection** — `modbus_enable`, `unit_id`, `byte_order` excluded from MQTT command topics to prevent remote lockout.
- **MQTT rate limiting** — max 1 write per register per second, command serialization via asyncio lock, source tracking on every write.
- **Read-back verification** — registers are read back after write; mismatches logged as warnings.
- **Battery management mode check** — register 1080 is read at setup; warning logged if external Modbus control is not enabled on the inverter.
- **Register 1024** access corrected from R/W to R/O per Kostal documentation.

### Robustness
- **Classified Modbus exceptions** — ILLEGAL_FUNCTION (01), ILLEGAL_DATA_ADDRESS (02), ILLEGAL_DATA_VALUE (03) are permanent errors (no retry). SERVER_DEVICE_FAILURE (04), SERVER_DEVICE_BUSY (06) are transient (retry with backoff up to 5 times).
- **Strike system for unavailable registers** — registers returning ILLEGAL_DATA_ADDRESS are not permanently deleted but suppressed after 3 strikes with auto-expiring cooldown. Handles firmware updates adding new registers.
- **Auto-reconnect** — TCP connection loss triggers reconnect + endianness re-detection + retry.
- **Per-operation timeout** (5s) prevents hanging on unresponsive inverters.
- **Per-register error handling** — coordinator only marks integration as failed if ALL fast-poll registers fail, not on individual errors.

## [2.4.1] - 2026-02-14

### Changed
- Clarified `BatteryEfficiency` description as a hybrid metric (Discharge DC / Charge DC+AC).

### Fixed
- Corrected `BatteryDischargeTotal` calculation to use pure AC values (`HomeBat` + `DischargeGrid`) for consistency.
- Reached 100% test coverage by adding missing test case for `select` validation error.

### Removed
- Removed redundant `BatteryEfficiencyPvOnly` sensor (mathematically identical to `BatteryEfficiency`).
- Removed redundant `GridChargeEfficiency` sensor (mathematically identical to `BatteryNetEfficiency`).

## [2.4.0] - 2026-02-14

### Added
- **Repair issues system** — persistent HA repair notifications for `auth_failed`, `api_unreachable`, `inverter_busy`, `installer_required`.
- **Stale device removal** — `async_remove_config_entry_device` allows HA to clean up orphaned devices.
- **Auto-clear `inverter_busy`** — repair issue is automatically dismissed on successful API communication.
- **Translated write errors** — `HomeAssistantError` with `translation_domain`/`translation_key` provides UI feedback on failed write operations.
- **Select coordinator per-entity tracking** — `_fetch` stores options per `data_id` to prevent overwriting when multiple select entities share a module.
- **`const.py`: centralised `AddConfigEntryEntitiesCallback`** — single location for the HA version-dependent import, removing try/except boilerplate from all platform files.

### Changed
- **pykoplenti** bumped from `1.3.0` to `1.5.0`.
- **`coordinator.py`: removed `RequestCache`** — the HMAC-based deduplication cache was removed in favour of the coordinator's native deduplication. Reduces complexity and CPU overhead.
- **`coordinator.py`: `SettingDataUpdateCoordinator` 503 fallback** — returns `_last_result` on transient inverter-busy errors to keep entities available.
- **`coordinator.py`: simplified `Plenticore.async_unload`** — removed fragile `hass.state` string check; uses `remove_listener` sentinel instead.
- **`helper.py`: Modbus exceptions centralised** — all `ModbusException` subclasses and `parse_modbus_exception` live in `helper.py` (moved from `coordinator.py`).
- **Quality Scale** self-assessment updated to Platinum (all rules done/exempt).

### Fixed
- **Select coordinator fetch overwrite** — previously, registering a second select entity would overwrite the first entity's options, causing state loss.
- **Logout during shutdown** — `async_unload` no longer attempts logout when called from `EVENT_HOMEASSISTANT_STOP`, preventing timeout errors.

### Removed
- **`RequestCache` class** — replaced by coordinator-level deduplication.
- **`hmac` import** — no longer needed after cache simplification.
- **Debug/verification scripts** from test suite (`debug_flow_check.py`, `debug_schema.py`, `verify_calculated_sensor_*.py`, `test_debug_integration_path.py`).

---

## [2.3.3] - 2026-02-05

### Added
- Repair issue for missing installer/service code when advanced controls are used.

---

## [2.3.2] - 2026-01-08

### Fixed
- REST ID mapping for G3 battery limits and AC charge power (PLENTICORE G3 L).
- G3 fallback limit/time settings now use REST `Battery:Limit:*` identifiers.

---

## [2.3.1] - 2026-01-07

### Fixed
- Rate-limit refresh no longer double-delays.
- Initial refresh debounce lowered from 2s to 0.5s.

### Changed
- Shadow Management detection now logs only expected API/network errors.
- `RequestCache` key generation simplified to a deterministic hash.
- Shared installer-access validation centralised between numbers and switches.

---

## [0.1.0] - 2025-12-01

### Added
- Initial public release.
- Home Assistant config flow with reauth support.
- Sensors, numbers, switches, and selects aligned with REST API discovery.
- Battery efficiency and total energy calculated sensors for the Energy Dashboard.
- Repair issues for common errors (auth, API unreachable, inverter busy).
- Strict typing (mypy strict) applied to integration core.
- Test suite with full coverage for core modules and key flows.
