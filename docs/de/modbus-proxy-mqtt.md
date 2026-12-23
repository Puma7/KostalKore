# KOSTAL KORE Proxy – evcc & externe Systeme anbinden

[English](../en/modbus-proxy-mqtt.md) · **Deutsch**

## Architektur

```
                             ┌─── Home Assistant (HA entities)
                             │
Kostal Inverter ◄──Modbus TCP (exklusiv)──► KOSTAL KORE Integration
  (port 1502)                                  │
                                ┌──────────────┼──────────────┐
                                │              │              │
                          Modbus TCP       MQTT Bridge    HA Entities
                           Proxy              │
                          (port 5502)         │
                            │            ┌────┴────┐
                           evcc       iobroker  Node-RED
```

**Nur diese Integration verbindet sich per Modbus TCP mit dem Wechselrichter.**
Externe Systeme nutzen entweder den **Modbus TCP Proxy** oder die **MQTT Bridge**.

---

## Option 1: Modbus TCP Proxy (empfohlen für evcc)

Der Modbus TCP Proxy stellt alle Wechselrichter-Register auf einem lokalen TCP-Port
zur Verfügung. evcc kann damit das **eingebaute Kostal-Template** direkt verwenden –
keine Custom-Meter-Konfiguration nötig.

### 1. Voraussetzungen

- Modbus in der Integration aktiviert (Einstellungen → Geräte → Kostal → Konfigurieren)
- **Modbus-Proxy aktiviert** in der gleichen Konfiguration
- Proxy-Port: Standard 5502 (frei wählbar)
- Proxy-Bind-Adresse: Standard `127.0.0.1` (empfohlen). Modbus TCP kennt keine
  Client-Authentifizierung: Jeder Client, der den Port erreicht, kann lesen und
  schreiben. Lass den Proxy auf Loopback oder schütze eine LAN-Adresse mit einer
  Firewall, die nur vertrauenswürdige Clients durchlässt.
- Schreibzugriffe auf die Batteriesteuerungs-Register brauchen zusätzlich einen
  hinterlegten Installer-/Servicecode; diese Prüfung gilt nicht für andere Register.

### 2. evcc konfigurieren

In `evcc.yaml` den Kostal-Wechselrichter auf den **Proxy-Port der HA-Maschine** zeigen
(nicht direkt auf den Wechselrichter!):

```yaml
meters:
- name: pv
  type: template
  template: kostal-plenticore-gen2
  usage: pv
  modbus: tcpip
  id: 71
  host: <HOME-ASSISTANT-IP>  # IP des HA-Servers, NICHT des Wechselrichters!
  port: 5502                  # Proxy-Port (Standard 5502)

- name: grid
  type: template
  template: kostal-plenticore-gen2
  usage: grid
  modbus: tcpip
  id: 71
  host: <HOME-ASSISTANT-IP>
  port: 5502

- name: battery
  type: template
  template: kostal-plenticore-gen2
  usage: battery
  modbus: tcpip
  id: 71
  host: <HOME-ASSISTANT-IP>
  port: 5502
```

**Wichtig:**
- `host` = IP-Adresse des Home-Assistant-Servers (z.B. `192.168.1.100`)
- `port` = Proxy-Port (Standard `5502`, konfigurierbar in den Integrationsoptionen)
- `id` = Modbus Unit-ID des Wechselrichters (Standard `71`)
- **Template-Name:** Für **alle** Generationen (G1/G2/G3) gilt `kostal-plenticore-gen2` – dieses
  Template deckt G1/G2/G3 ab. Der frühere Name `kostal-plenticore` wird von evcc weiterhin
  akzeptiert (per `covers:` auf `kostal-plenticore-gen2` gemappt, siehe evcc PR #30854), sollte
  aber für neue Konfigurationen nicht mehr verwendet werden. Prüfe im Zweifel die aktuelle
  evcc-Dokumentation.
- **`endianness` (Byte-Reihenfolge):** Der `endianness`-Parameter im evcc-Template muss zu der
  von KORE automatisch erkannten Byte-Reihenfolge des Wechselrichters passen (Default `little` =
  `float32s`). Seit evcc PR #30862 wirkt sich eine Fehlstellung nicht nur auf die Batterie-Register,
  sondern auch auf die **PV-Energie** (Reg 1056) aus – bei falschen Energiewerten zuerst hier prüfen.

### 3. Batteriesteuerung über evcc

evcc kann über den Proxy auch Batterie-Register schreiben. Die relevanten Register:

| Register | Adresse | Beschreibung |
|----------|---------|-------------|
| `bat_charge_dc_abs_power` | 1034 | Lade/Entladeleistung setzen (W) |
| `bat_max_charge_limit` | 1038 | Maximale Ladeleistung begrenzen (W) |
| `bat_max_discharge_limit` | 1040 | Maximale Entladeleistung begrenzen (W) |
| `bat_min_soc` | 1042 | Mindest-SoC setzen (%) |
| `bat_max_soc` | 1044 | Maximum-SoC setzen (%) |
| `g3_max_charge` | 1280 | G3: Max. Ladeleistung (W) |
| `g3_max_discharge` | 1282 | G3: Max. Entladeleistung (W) |

> ⚠️ **evcc `batteryMode` (gen2):** Das `kostal-plenticore-gen2`-Template steuert die Batterie über
> `batteryMode` (Modi `normal`/`hold`/`charge`/`holdcharge`) und schreibt dafür **zyklisch** (Watchdog)
> die Power-Setpoint-Register **1034** (Lade-/Entladeleistung), **1038** (`=0` blockiert Laden) und
> **1040** (`=0` blockiert Entladen). Das sind exakt die Register, die KORE intern bespielt.
> Betreibe daher **nicht** gleichzeitig evcc-`batteryMode` **und** einen internen KORE-Controller
> (SoC-Controller, GridGuard/Grid-Feed-In-Optimizer, Block Battery Charging) – sonst konkurrieren
> beide um Register 1034/1038 und KORE lehnt die evcc-Writes mit `0x06` (Server Device Busy) ab.
> Faustregel: Nutze genau **einen** Batterieregler: evcc-`batteryMode`, einen
> KORE-Controller oder die eigene Batteriesteuerung des Wechselrichters.
> KORE stimmt sich nicht mit der Steuerung im Wechselrichter ab. Solange KORE oder
> evcc die Batterie steuert, schalte im Wechselrichter *Smart AC Charge*, zeit- oder
> tarifgesteuertes Laden und die EEBus-Steuerung ab.
> Siehe „Write-Arbitration" weiter unten.

**`batteryMode`-Register-Mapping (evcc gen2):**

| evcc-Modus | Register | Wert | Wirkung |
|------------|----------|------|---------|
| `normal` | 1034 | bis evcc 0.315: `0`; ab **0.316** kein Write mehr (evcc PR #32396) | zurück zur Automatik |
| `charge` | 1034 | `-maxchargepower` (W, **negativ = laden**) | Netzladen mit voller Leistung |
| `discharge` (ab evcc 0.316) | 1034 | `+maxdischargepower` (W, **positiv = entladen**) | erzwungene Entladung/Einspeisung (evcc PR #32396) |
| `hold` | 1040 | `0` | nur **Entladen** sperren, PV-Laden bleibt erlaubt (evcc PR #26169) |
| `holdcharge` | 1038 | `0` | nur **Laden** sperren (evcc PR #30853) |

> ⚠️ **evcc ≥ 0.316:** Weil `normal` Register 1034 nicht mehr zurücksetzt, kann ein zuvor
> geschriebener Lade-/Entlade-Sollwert aktiv bleiben, bis ein neuer Write oder die Fallback-Logik
> des Wechselrichters ihn ablöst.
> Prüfe nach einem Moduswechsel den 1034-Wert, bevor ein KORE-Controller die Batterie übernimmt.
>
> **Einspeisebegrenzung (evcc 0.311.1, PR #31487):** evcc schreibt `WMaxLimPct` (SunSpec-Register
> 40217, nur FC06). KOREs Entität „Active Power Setpoint (Modbus)" (Register 533) begrenzt dieselbe
> AC-Ausgangsleistung. Nutze nur einen der beiden Wege, sonst gilt der zuletzt geschriebene Wert.

**Hinweise für die evcc-Konfiguration:**
- Im evcc-Template **`maxchargepower` (Watt)** setzen – **nicht** das veraltete `maxchargerate` (%).
  Ohne `maxchargepower` meldet aktuelles evcc beim Laden `ErrNotAvailable`; ältere/fehlerhafte
  evcc-Versionen luden stattdessen nur mit ~100 W (evcc PR #26515 / #27161).
- **Mindest-evcc-Version:** Force-Charge (#26515) und „Laden während Hold" (#26169) erfordern einen
  aktuellen evcc-Build. Auf veralteten Versionen kann das Laden im Hold-Modus blockiert bleiben
  oder die Ladeleistung falsch sein.

### 4. So funktioniert der Proxy

- **Lese-Anfragen**: Werden aus dem Cache des Koordinators bedient (Daten alle 5s aktualisiert).
  Es wird KEINE zusätzliche Verbindung zum Wechselrichter aufgebaut.
- **Schreib-Anfragen**: Werden direkt über die bestehende Modbus-Verbindung an den Wechselrichter weitergeleitet.
- **Latenz**: Lesedaten sind max. 5 Sekunden alt (Polling-Intervall des Koordinators).

---

## Option 2: MQTT Bridge (für iobroker, Node-RED, Custom-evcc)

Die MQTT Bridge publiziert alle Modbus-Daten als MQTT-Topics und akzeptiert
Steuerungsbefehle über MQTT.

### 1. Voraussetzungen

- MQTT Broker (z.B. Mosquitto)
- MQTT Integration in Home Assistant konfiguriert
- Modbus aktiviert + MQTT Bridge aktiviert in den Integrationsoptionen
- Für Batterie-Schreibzugriffe ist ein hinterlegter Installer-/Service-Code erforderlich

### 2. evcc mit MQTT konfigurieren (Alternative)

Falls kein Modbus-Proxy gewünscht ist:

```yaml
meters:
- name: pv
  type: custom
  power:
    source: mqtt
    topic: kostal_kore/{SERIAL}/proxy/pv_power
  energy:
    source: mqtt
    topic: kostal_kore/{SERIAL}/modbus/register/total_yield
    scale: 0.001  # Wh → kWh

- name: grid
  type: custom
  power:
    source: mqtt
    topic: kostal_kore/{SERIAL}/proxy/grid_power

- name: battery
  type: custom
  power:
    source: mqtt
    topic: kostal_kore/{SERIAL}/proxy/battery_power
  soc:
    source: mqtt
    topic: kostal_kore/{SERIAL}/proxy/battery_soc
  batterymode:
    source: watchdog
    timeout: 60s
    set:
      source: mqtt
      topic: kostal_kore/{SERIAL}/proxy/command/battery_charge
```

`{SERIAL}` durch die Seriennummer des Wechselrichters ersetzen.

### 3. iobroker konfigurieren

MQTT Adapter subscriben auf:

```
kostal_kore/{SERIAL}/proxy/#     → vereinfachte Werte
kostal_kore/{SERIAL}/modbus/#    → alle Register-Werte
```

Steuerbefehle schreiben:
```
kostal_kore/{SERIAL}/proxy/command/battery_charge    → Ladeleistung (W)
kostal_kore/{SERIAL}/proxy/command/battery_min_soc   → Min SoC (%)
kostal_kore/{SERIAL}/proxy/command/battery_max_soc   → Max SoC (%)
```

## MQTT Topic Reference

### Proxy Topics (simplified, for evcc/iobroker)

| Topic | Value | Unit | Update |
|---|---|---|---|
| `.../proxy/pv_power` | Total PV power | W | 5s |
| `.../proxy/grid_power` | Grid power (+import, -export) | W | 5s |
| `.../proxy/battery_power` | Battery power (+discharge, -charge) | W | 5s |
| `.../proxy/battery_soc` | Battery state of charge | % | 5s |
| `.../proxy/home_power` | Home consumption | W | 5s |
| `.../proxy/inverter_state` | Inverter state (text) | - | 5s |

### Proxy Command Topics (write)

| Topic | Value | Unit | Description |
|---|---|---|---|
| `.../proxy/command/battery_charge` | jede endliche Zahl (KORE prüft keinen Bereich; der Wechselrichter begrenzt) | W | Negativ = Laden, positiv = Entladen |
| `.../proxy/command/battery_min_soc` | 5..100 | % | Minimum state of charge |
| `.../proxy/command/battery_max_soc` | 5..100 | % | Maximum state of charge |

### Full Register Topics (advanced)

| Topic | Description |
|---|---|
| `.../modbus/state` | Full JSON with all register values |
| `.../modbus/register/{name}` | Individual register value |
| `.../modbus/command/{name}` | Write to any writable register |
| `.../modbus/available` | `online` / `offline`: `offline`, solange der Wechselrichter über Modbus nicht antwortet und nachdem KORE entladen wurde. Kein MQTT-Last-Will: Stürzt Home Assistant ab, bleibt `online` stehen |
| `.../modbus/config` | JSON metadata for discovery |

## Traffic Flow Control

| Feature | Implementation |
|---|---|
| **Rate limiting** | Höchstens 1 Schreibvorgang pro Register und Sekunde. Von schneller eintreffenden Befehlen wird der neueste geschrieben, sobald die Sekunde um ist |
| **Command serialization** | Async lock prevents concurrent Modbus writes |
| **Source tracking** | Every command logged with origin (proxy/evcc, mqtt/command) |
| **Admin protection** | `modbus_enable`, `unit_id`, `byte_order` read-only via MQTT |
| **Installer protection** | Batterie-Schreibregister (Wörter 1026–1045, 1280–1289) nur mit Service-Code |
| **NaN/Infinity guard** | Rejected at MQTT, coordinator, and client layers |
| **Value validation** | Typprüfung und Umwandlung in eine Zahl vor dem Schreiben; Min-/Max-SoC nur innerhalb von 5..100 % |
| **Write-Arbitration** | Batterie-Register blockiert wenn SoC-Controller aktiv |

## Write-Arbitration (Multi-Client-Schutz)

Wenn der interne **SoC-Controller** aktiv ist (Ziel-SoC gesetzt), werden externe
Schreibzugriffe auf Batterie-Register **blockiert**:

```
evcc schreibt REG 1034 ──► Proxy
                            │
                     SoC Controller aktiv?
                            │
                       JA → Modbus Exception 0x06 (Server Device Busy)
                            + Log: "REJECTED write to reg 1034"
                            → evcc erkennt Fehler, retried später
                            │
                      NEIN → Write durchgeleitet ✅
```

**Betroffene Register:** 1026, 1028, 1030, 1032, 1034, 1036, 1038, 1040, 1042, 1044, 1280, 1282, 1284, 1286, 1288 (jeweils beide Wörter, also 1026–1045 und 1280–1289)

**Lösung bei Konflikten:**
1. SoC-Controller auf 0 setzen (Automatik) → externe Writes wieder möglich
2. Oder: evcc-Template so konfigurieren, dass es den SoC-Controller via HA-API steuert
3. Faustregel: genau **ein** Regler pro Batterie – evcc-`batteryMode`, ein interner
   KORE-Controller oder die eigene Batteriesteuerung des Wechselrichters (siehe Hinweis oben).

## Troubleshooting

### evcc zeigt keine Daten
- Proxy aktiv? → HA-Logs: `Modbus TCP proxy started on 127.0.0.1:5502` (oder konfigurierter Bind/Port)
- evcc zeigt auf HA-IP:5502 (nicht auf Wechselrichter-IP:1502)?
- "not a SunSpec device" → Proxy leitet SunSpec-Register (40000+) weiter, prüfe Verbindung

### evcc Schreibfehler "Server Device Busy" (0x06)
- Der SoC-Controller ist aktiv → setze `number.XXX_battery_target_soc` auf 0
- Prüfe HA-Logs nach `REJECTED write` Meldungen

### „Battery Max Charge Limit (Modbus)“ lässt sich nicht setzen
- *Block Battery Charging*, der Grid Feed-In Optimizer, der SoC-Controller oder der Batterietest steuert
  gerade Register 1038. Die Fehlermeldung nennt die Funktion; schalte sie zuerst aus.

### Modbus war beim Start von Home Assistant nicht erreichbar
- KORE prüft Modbus im Hintergrund weiter (nach 30 Sekunden, dann in wachsenden Abständen bis
  30 Minuten) und lädt sich neu, sobald der Wechselrichter antwortet. Die REST-Entitäten laufen währenddessen weiter.

### MQTT Bridge zeigt keine Daten
- Prüfe ob MQTT Bridge in den Integrationsoptionen aktiviert ist
- `kostal_kore/{SERIAL}/modbus/available` → `online`?
- MQTT Broker erreichbar von HA und evcc?

### Batterie reagiert nicht auf Steuerbefehle
- Externe Batteriesteuerung aktiv? → WR-WebUI → Service → Batterie → "Extern über Protokoll"
- G3-Bug: REG 1080 meldet immer 0, Schreibtest: REG 1034 = 0 → Readback prüfen
- Vorzeichen korrekt? REG 1034: **NEGATIV** = Laden, **POSITIV** = Entladen
- Keepalive aktiv? Wert muss alle 15-30s neu geschrieben werden (Deadman-Switch)
