"""Herzstück der Integration: Port des Node-RED "PvSurplusCalculation" Flows.

Die Berechnung in `_calculate()` ist bewusst 1:1 an die Struktur der
originalen JavaScript-Function angelehnt (gleiche Variablennamen wo
sinnvoll, gleiche Reihenfolge, gleiche Kommentare), damit sich Verhalten
gegen den Node-RED Flow abgleichen lässt.

Schreibzugriffe auf die Wallbox (Start/Stopp/Ampere/Phasen) erfolgen NUR,
wenn `self.control_enabled` True ist. Solange das aus ist, wird per Modbus
nur GELESEN und der Regel-Vorschlag berechnet und angezeigt - die Hardware
bleibt unangetastet.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from dataclasses import dataclass, field

from homeassistant.core import HomeAssistant, callback, Event, EventStateChangedData
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AMPERE_CHANGE_INTERVAL,
    DEFAULT_AMPERE_CHANGE_DELAY,
    DEFAULT_CAR_CHARGE_PHASES,
    DEFAULT_DEBUG_TIMEOUT,
    DEFAULT_ENABLED,
    DEFAULT_IGNORE_CAR_LOCATION,
    DEFAULT_PV_UNAVAILABLE_AS_ZERO,
    DEFAULT_MODBUS_FRAMING,
    DEFAULT_NOTIFY_ENTITY,
    DEFAULT_OVERRIDE,
    DEFAULT_SETTINGS,
    DEFAULT_STATE_CHANGE_OFF_DELAY,
    DEFAULT_STATE_CHANGE_ON_DELAY,
    DOMAIN,
    EM2GO_STATE_TEXT_DE,
    EM2GO_STATE_TEXT_EN,
    FIXED_ERR_LIMIT,
    MAX_A,
    MIN_A,
    MODBUS_NOTIFY_THRESHOLD,
    MODBUS_READS,
    REG_ACTION,
    REG_AMPERE,
    REG_ERR_LIMIT,
    REG_PHASES,
    ACTION_START,
    ACTION_STOP,
    PHASE_CHANGE_DELAY,
    PHASE_DOWN_AMPERE,
    PHASE_UP_AMPERE,
    STATE_CHANGE_INTERVAL,
    STOP_CAUSE_HIGH_BATTERY_USAGE,
    STOP_CAUSE_LOW_SOC,
    STOP_CAUSE_LOW_SURPLUS,
    STOP_CAUSE_NONE,
    STOP_CAUSE_TEXT_DE,
    STOP_CAUSE_TEXT_EN,
    STORAGE_VERSION,
    SWITCH_RATE_LIMIT_MAX,
    SWITCH_RATE_LIMIT_WINDOW,
    VOLT,
)
from .modbus_client import ModbusCooldownError, ModbusError, ModbusTcpClient

_LOGGER = logging.getLogger(__name__)

# The debug switch drives the level of this logger. It is shared by all
# wallbox entries, so the level before the first switch-on is kept here.
_DEBUG_LOGGER = "custom_components.pvsc"
_LEVEL_NAMES = (
    (logging.NOTSET, "notset"),
    (logging.DEBUG, "debug"),
    (logging.INFO, "info"),
    (logging.WARNING, "warning"),
    (logging.ERROR, "error"),
    (logging.CRITICAL, "critical"),
)
_debug_users: set[str] = set()
_debug_prev_level: int | None = None


def _level_name(level: int) -> str:
    for value, name in _LEVEL_NAMES:
        if level == value:
            return name
    return "notset"


def _to_float(state, default: float = -1.0) -> float:
    if state is None or state.state in (None, "unknown", "unavailable", ""):
        return default
    try:
        return float(state.state)
    except (ValueError, TypeError):
        return default


@dataclass
class BatteryState:
    support_watts: float = 0.0
    usage_per_min: float = 0.0
    usage_per_min_count: int = 0
    usage_cache: list[float] = field(default_factory=lambda: [-1.0] * 15)
    usage_cache_ts: float = 0.0
    usage_cache_offset: int = 0

    def cache_avg(self) -> float:
        vals = [v for v in self.usage_cache if v >= 0]
        return round(sum(vals) / len(vals)) if vals else 0

    def add_minute_sample(self, now: float) -> None:
        self.usage_cache_ts = now
        if self.usage_per_min_count == 0:
            return
        self.usage_cache[self.usage_cache_offset] = round(
            self.usage_per_min / self.usage_per_min_count
        )
        self.usage_cache_offset = (self.usage_cache_offset + 1) % len(self.usage_cache)
        self.usage_per_min = 0
        self.usage_per_min_count = 0

    def add_tick_sample(self) -> None:
        self.usage_per_min += self.support_watts
        self.usage_per_min_count += 1


class PVSCCoordinator:
    """Zustand + periodische Regel-Logik, unabhängig von Node-RED."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.listeners: list[callable] = []

        # Objekt-ID-Präfix für alle Entities dieses Eintrags (Standard
        # "pvsc"). Bei mehreren Wallboxen bekommt jeder Eintrag ein eigenes
        # Präfix (z.B. "pvsc_garage"), damit die Entity-IDs eindeutig sind
        # statt mit _2-Suffixen zu kollidieren. Siehe config_flow (Feld
        # id_prefix) und __init__._async_apply_id_prefix().
        self.id_prefix: str = entry.data.get("id_prefix", "pvsc")

        # --- externe Messwerte (per state-change Listener aktuell gehalten) ---
        self.home = {
            "pv": -1.0, "pv1": -1.0, "charge": -1.0, "discharge": -1.0,
            "import": -1.0, "export": -1.0, "load": -1.0, "soc": -1.0,
        }
        self.car = {"soc": -1.0, "end": None, "power": -1.0, "location": None}
        self.pv_forecast = 0.0

        # --- Wallbox (Quelle: direkter Modbus-Poll, unabhängig davon, ob
        # die Steuerung schreiben darf) ---
        # Einheiten sind überall bereits normalisiert (z.B. ampere = echte
        # Ampere, nicht Rohregister*10; loaded_kwh = kWh, nicht Rohregister).
        self.em2go = {
            "state": -1, "plug": -1, "plug_changed": False, "error": -1,
            "power": -1.0, "l1": -1.0, "l2": -1.0, "l3": -1.0, "energy": -1.0,
            "ampere": -1.0, "phases": -1, "err_limit": -1, "mode": -1,
            "action": -1, "loaded_kwh": -1.0, "time": -1,
        }
        self.modbus_ok = False
        self.modbus_last_error: str | None = None
        # Zeitstempel echter Modbus-Fehler (keine Cool-down-Ticks) für den
        # Diagnose-Sensor "Modbus-Fehler (24 h)". Nur im Arbeitsspeicher -
        # ein HA-Neustart setzt den Zähler zurück.
        self._modbus_error_ts: list[float] = []

        # --- eigener Regel-Zustand (Äquivalent zu psc.* im Flow) ---
        self.state = False
        self.target_state = False
        # Schattenwert: welchen Ladestrom hat die Wallbox zuletzt von UNS
        # kommandiert bekommen. Wird beim ersten erfolgreichen Modbus-Poll
        # aus dem Rücklese-Register übernommen (siehe _ampere_seeded), damit
        # nach einem HA-Neustart mitten im Laden nicht fälschlich MIN_A
        # angenommen wird - sonst hielte die Hysterese den echten Wert für
        # bereits erreicht bzw. schriebe unnötig.
        self.ampere = MIN_A
        self._ampere_seeded = False
        self.target_ampere: float = -1
        self.ampere_change_ts = 0.0
        self.state_change_ts = 0.0
        self.last_ampere_change_ts = 0.0
        self.last_state_change_ts = 0.0
        self.last_update = 0.0
        self.pv = 0.0
        self.load = 0.0
        self.surplus = 0.0
        self.car_surplus = 0.0
        self.correction_faktor = 0.75
        self.stop_cause = STOP_CAUSE_NONE
        # Lastverteilungs-Flags (mehrere Wallboxen, siehe _calculate()):
        # _prio_blocked = Start zurückgestellt, weil eine höher priorisierte
        # Box laden will, aber noch nicht lädt; _fleet_blocked = globales
        # Leistungslimit lässt für diese Box kein Laden zu.
        self._prio_blocked = False
        self._fleet_blocked = False
        self.battery = BatteryState()
        self.status_text = ""
        self.status_color = "grey"
        self.switch_history: list[float] = []

        # --- live einstellbare Werte, gesetzt durch number/select/switch Entities ---
        # Werkseinstellungen aus const.py (siehe DEFAULT_SETTINGS/DEFAULT_OVERRIDE
        # dort für die Herkunft der einzelnen Werte). Diese Defaults werden nur
        # verwendet, solange in _async_load_persisted_state() noch nichts aus dem
        # Store geladen werden konnte (erster Start bzw. noch nie geändert).
        self.settings = dict(DEFAULT_SETTINGS)
        # Zeitstempel für die automatische Phasenumschaltung (Beginn der
        # stabilen Über-/Unterschreitung der Schwellwerte)
        self.phase_change_ts = 0.0
        self.enabled = DEFAULT_ENABLED
        # Startzustand der Steuerung: wird gleich in _async_load_persisted_state()
        # ggf. aus dem Store überschrieben; ist dort noch nichts gespeichert,
        # verwendet async_setup() weiterhin das Setup-Feld "control_on_start"
        # (True bedeutet: nach jedem (Neu-)Start schreibt die Integration sofort
        # wieder auf die Wallbox, ohne dass der Schalter manuell gesetzt werden
        # muss). Siehe self._control_enabled_restored weiter unten.
        self.control_enabled = False
        self._control_enabled_restored = False
        self.override = dict(DEFAULT_OVERRIDE)

        # Persistiert die oben genannten "live" Werte (settings/override/enabled/
        # control_enabled) dauerhaft in .storage/, damit sie einen HA-Neustart
        # oder ein Update der Integration überstehen (siehe async_persist_state(),
        # _async_load_persisted_state() und async_reset_to_defaults() unten).
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{entry.entry_id}_live_state"
        )

        # Werden in async_setup() anhand der tatsächlichen Konfiguration
        # gesetzt; Defaults hier nur zur Sicherheit vor dem ersten Setup.
        self.has_car_location = False
        self.has_car_soc = False
        self.has_pv1 = False
        self.has_battery = True
        # Ist eine PV-Prognose-Entity konfiguriert? Sie ist ausdrücklich
        # OPTIONAL - ohne sie bleibt self.pv_forecast dauerhaft 0.0. Alle
        # Stellen, die aus einer NIEDRIGEN Prognose strengere Regeln ableiten
        # (SOC-Stufen, Nachmittags-Korrekturfaktor), müssen deshalb auf dieses
        # Flag prüfen: ohne Sensor gibt es keine "schlechte Prognose", sondern
        # gar keine Prognose - sonst gelten die verschärften Werte permanent
        # und überstimmen stillschweigend die vom Nutzer eingestellten
        # SOC-Grenzen (siehe _calculate()).
        self.has_pv_forecast = False
        self.core_ready = True
        self.core_ready_fields = ["pv", "load", "import", "export"]
        # Tatsächlich wirksame Untergrenze für den Heimspeicher-SOC in diesem
        # Tick (kann bei schlechter PV-Prognose über dem eingestellten
        # min_soc liegen) - nur für ehrliche Status-Texte, siehe
        # _build_status_text().
        self._effective_min_soc = self.settings["min_soc"]

        self._modbus: ModbusTcpClient | None = None
        self._entities_to_update: list = []
        # Für Ladestart/-stopp-Benachrichtigungen: letzter bekannter
        # Ladezustand (None = noch nie ermittelt, z.B. direkt nach Start -
        # dann keine Meldung, um Neustart-Spam zu vermeiden).
        self._last_charging: bool | None = None
        # Ob für den aktuellen Verbindungsausfall bereits eine "Verbindung
        # verloren"-Meldung verschickt wurde (siehe _maybe_notify_modbus_change) -
        # verhindert eine Meldung pro fehlgeschlagenem Tick und stellt sicher,
        # dass die "wieder verbunden"-Meldung nur nach einem ECHTEN Ausfall
        # kommt, nicht nach jedem einzelnen Reconnect-Zyklus.
        self._modbus_down_notified = False
        self._unsub_interval = None
        # Schutz gegen überlappende Ticks: async_track_time_interval wartet
        # NICHT darauf, dass ein vorheriger Tick fertig ist, bevor der
        # nächste startet. Ohne diese Sperre könnten bei einem langsamen/
        # hängenden Modbus-Vorgang zwei _async_tick-Läufe gleichzeitig aktiv
        # werden. Der Lock im Modbus-Client verhindert zwar überlappende
        # Bytes auf der Leitung, aber nicht überlappende _calculate()/
        # _apply_changes()-Aufrufe - deshalb zusätzlich hier abgesichert.
        self._tick_running = False
        self.debug = False
        self._debug_cancel = None

    # ------------------------------------------------------------------
    # Setup / Teardown
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        # Zuvor gespeicherte "live" Werte (number/switch/select) laden, falls
        # vorhanden - siehe _async_load_persisted_state().
        await self._async_load_persisted_state()

        data = self.entry.data
        opts = self.entry.options
        self._modbus = ModbusTcpClient(
            data["modbus_host"],
            data["modbus_port"],
            data["modbus_unit"],
            timeout=opts.get("modbus_timeout", 1.5),
            command_delay=opts.get("modbus_command_delay", 0.15),
            reconnect_backoff=opts.get("modbus_reconnect_backoff", 10.0),
            connect_settle_delay=opts.get("modbus_connect_settle_delay", 0.25),
            framing=opts.get("modbus_framing", DEFAULT_MODBUS_FRAMING),
        )

        mapping = {
            "pv_entity": ("home", "pv"),
            "pv1_entity": ("home", "pv1"),
            "load_entity": ("home", "load"),
            "import_entity": ("home", "import"),
            "export_entity": ("home", "export"),
            "battery_charge_entity": ("home", "charge"),
            "battery_discharge_entity": ("home", "discharge"),
            "home_soc_entity": ("home", "soc"),
        }
        self._entity_map = {}
        for conf_key, (bucket, field_name) in mapping.items():
            entity_id = data.get(conf_key)
            if entity_id:
                self._entity_map[entity_id] = (bucket, field_name)

        # Welche optionalen Quellen sind tatsächlich konfiguriert? Wird
        # benutzt, um Logik, die von "nicht vorhandenen" Daten abhängt,
        # sauber zu deaktivieren statt mit Sentinel-Werten (-1) falsch zu
        # rechnen (siehe _calculate()).
        self.has_car_location = bool(data.get("car_location_entity"))
        self.has_car_soc = bool(data.get("car_soc_entity"))
        self.has_pv1 = bool(data.get("pv1_entity"))
        self.has_pv_forecast = bool(data.get("pv_forecast_entity"))
        # Heimspeicher optional: ohne home_soc_entity entfallen SOC-Stufen,
        # SOC-Gate und Batterie-Unterstützung (Korrekturfaktor fix 1.0
        # bzw. manueller Wert).
        self.has_battery = bool(data.get("home_soc_entity"))
        # Nur wenn im Store noch KEIN control_enabled hinterlegt ist (ganz
        # neuer Eintrag, oder Store leer/gelöscht) zählt weiterhin das
        # Setup-Feld "control_on_start" als Startzustand - das erhält das
        # bisherige Sicherheitsverhalten für neue Installationen unverändert
        # (Default: Steuerung startet inaktiv). Sobald der Schalter einmal
        # live betätigt wurde, ist der gespeicherte Zustand maßgeblich und
        # übersteht künftige Neustarts/Updates (siehe _async_load_persisted_state).
        if not self._control_enabled_restored:
            self.control_enabled = bool(data.get("control_on_start", True))
        # Sicherheits-Gate: nur die tatsächlich konfigurierten Kern-Sensoren
        # müssen nach dem Start Werte geliefert haben.
        self.core_ready_fields = [
            field
            for key, field in (
                ("pv_entity", "pv"), ("load_entity", "load"),
                ("import_entity", "import"), ("export_entity", "export"),
                ("battery_charge_entity", "charge"),
                ("battery_discharge_entity", "discharge"),
                ("home_soc_entity", "soc"),
            )
            if data.get(key)
        ]
        self.required_core_entities = [
            k for k in (
                "pv_entity", "load_entity", "import_entity", "export_entity",
                "battery_charge_entity", "battery_discharge_entity", "home_soc_entity",
            ) if data.get(k)
        ]

        watch_entities = list(self._entity_map.keys())

        if data.get("pv_forecast_entity"):
            watch_entities.append(data["pv_forecast_entity"])
        if data.get("car_soc_entity"):
            watch_entities.append(data["car_soc_entity"])
        if data.get("car_end_entity"):
            watch_entities.append(data["car_end_entity"])
        if data.get("car_location_entity"):
            watch_entities.append(data["car_location_entity"])
        if data.get("car_power_entity"):
            watch_entities.append(data["car_power_entity"])

        # initiale Werte einlesen
        for entity_id in watch_entities:
            self._apply_entity_state(entity_id, self.hass.states.get(entity_id))

        self.listeners.append(
            async_track_state_change_event(
                self.hass, watch_entities, self._handle_state_change
            )
        )

        interval = self.entry.options.get("poll_interval", 7)
        self._unsub_interval = async_track_time_interval(
            self.hass, self._async_tick, dt.timedelta(seconds=interval)
        )

    async def async_unload(self) -> None:
        if self.debug:
            self.disable_debug()
        for unsub in self.listeners:
            unsub()
        if self._unsub_interval:
            self._unsub_interval()
        if self._modbus:
            await self._modbus.close()

    # ------------------------------------------------------------------
    # Debug-Schalter: setzt den Log-Level von custom_components.pvsc
    # ------------------------------------------------------------------
    def _async_set_log_level(self, level: str) -> None:
        if not self.hass.services.has_service("logger", "set_level"):
            _LOGGER.debug("logger integration not available - log level unchanged")
            return
        self.hass.async_create_task(
            self.hass.services.async_call("logger", "set_level", {_DEBUG_LOGGER: level})
        )

    def enable_debug(self) -> None:
        global _debug_prev_level
        if not _debug_users:
            _debug_prev_level = logging.getLogger(_DEBUG_LOGGER).level
        _debug_users.add(self.entry.entry_id)
        self.debug = True
        _LOGGER.info("[DEBUG] Debug mode enabled - auto-off in %ds", DEFAULT_DEBUG_TIMEOUT)
        if self._debug_cancel:
            self._debug_cancel()
        self._debug_cancel = async_call_later(
            self.hass, DEFAULT_DEBUG_TIMEOUT, self._debug_auto_off
        )
        self._async_set_log_level("debug")

    def disable_debug(self) -> None:
        global _debug_prev_level
        self.debug = False
        if self._debug_cancel:
            self._debug_cancel()
            self._debug_cancel = None
        _LOGGER.info("[DEBUG] Debug mode disabled")
        _debug_users.discard(self.entry.entry_id)
        if not _debug_users:
            level = logging.NOTSET if _debug_prev_level is None else _debug_prev_level
            _debug_prev_level = None
            self._async_set_log_level(_level_name(level))

    @callback
    def _debug_auto_off(self, _now=None) -> None:
        self._debug_cancel = None
        self.disable_debug()
        for entity in self._entities_to_update:
            entity.async_write_ha_state()

    def register_entity(self, entity) -> None:
        """Entities registrieren sich hier, um bei jedem Tick aktualisiert zu werden."""
        self._entities_to_update.append(entity)

    def _push_updates(self) -> None:
        for entity in self._entities_to_update:
            entity.async_write_ha_state()

    # ------------------------------------------------------------------
    # Sprache für dynamische Texte (status_text, Abbruchgrund, Wallbox-
    # Status, Ladestart/-stopp-Benachrichtigungen). Diese Werte laufen NICHT
    # über strings.json/translations (das übersetzt nur Entity-Namen),
    # sondern werden hier direkt anhand der aktuellen HA-Systemsprache
    # gewählt - bei jedem Aufruf neu, damit ein Sprachwechsel ohne Neustart
    # der Integration wirkt.
    # ------------------------------------------------------------------
    def _lang(self) -> str:
        """'en' bei englischer HA-Systemsprache (Einstellungen -> System ->
        Allgemein -> Sprache), sonst 'de' (Fallback für alle anderen
        Sprachen, da nur Deutsch/Englisch gepflegt werden)."""
        lang = (self.hass.config.language or "de").lower()
        return "en" if lang.startswith("en") else "de"

    @property
    def stop_cause_text(self) -> str:
        table = STOP_CAUSE_TEXT_EN if self._lang() == "en" else STOP_CAUSE_TEXT_DE
        return table.get(self.stop_cause, str(self.stop_cause))

    @property
    def em2go_state_text(self) -> str:
        table = EM2GO_STATE_TEXT_EN if self._lang() == "en" else EM2GO_STATE_TEXT_DE
        fallback = table.get(0, "?")
        return table.get(self.em2go["state"], fallback)

    # ------------------------------------------------------------------
    # Persistenz der "live" Werte (number/switch/select Entities)
    # ------------------------------------------------------------------
    # Ohne dies leben self.settings/self.override/self.enabled/
    # self.control_enabled nur im Arbeitsspeicher des Coordinator-Objekts und
    # werden bei jedem HA-Neustart bzw. jedem Update der Integration (der
    # Coordinator wird dabei neu instanziiert) wieder auf die Hardcoded-
    # Defaults aus const.py zurückgesetzt. Der Store schreibt eine kleine
    # JSON-Datei nach .storage/pvsc_<entry_id>_live_state, die unabhängig
    # vom Config-Entry (entry.data/entry.options) ist.
    async def _async_load_persisted_state(self) -> None:
        """Lädt zuvor gespeicherte Werte aus dem Store, falls vorhanden, und
        überschreibt damit die in __init__() gesetzten Defaults. Muss vor dem
        Rest von async_setup() laufen, insbesondere vor der control_on_start-
        Auswertung dort."""
        stored = await self._store.async_load() or {}
        stored_settings = stored.get("settings", {})
        self.settings.update(stored_settings)
        self.override.update(stored.get("override", {}))
        if "enabled" in stored:
            self.enabled = stored["enabled"]
        if "control_enabled" in stored:
            self.control_enabled = stored["control_enabled"]
            self._control_enabled_restored = True

    async def async_persist_state(self) -> None:
        """Speichert die aktuellen 'live' Werte dauerhaft. Wird von den
        number/switch/select Entities nach jeder Änderung aufgerufen, damit
        der neue Wert einen HA-Neustart oder ein Integrations-Update übersteht."""
        await self._store.async_save(
            {
                "settings": dict(self.settings),
                "override": dict(self.override),
                "enabled": self.enabled,
                "control_enabled": self.control_enabled,
            }
        )

    async def async_reset_to_defaults(self) -> None:
        """Für button.pvsc_reset_defaults: setzt die live einstellbaren Werte
        (SOC-Stufen, Korrekturfaktor, Phasen-Automatik, Überschussmodus,
        Überschuss-Automatik an/aus sowie den PV/Manuell/Stop-Override) auf
        die Werkseinstellungen aus const.py zurück und schreibt sie sofort
        sichtbar in alle betroffenen Entities. Delays und Ampere-Totband
        liegen seit 0.5.0b10 im Options-Flow und sind hiervon nicht berührt.

        Bewusst AUSGENOMMEN: control_enabled (Schalter "Steuerung aktiv").
        Das ist der Sicherheits-Schalter, der echtes Schreiben auf die
        Wallbox erlaubt - ein Klick auf "Reset to Default" soll nicht
        nebenbei eine laufende Ladesteuerung abschalten oder umgekehrt eine
        bislang inaktive Steuerung scharfschalten.
        """
        self.settings = dict(DEFAULT_SETTINGS)
        self.override = dict(DEFAULT_OVERRIDE)
        self.enabled = DEFAULT_ENABLED
        self.phase_change_ts = 0.0
        await self.async_persist_state()
        self._push_updates()

    # ------------------------------------------------------------------
    # Eingehende HA-Zustände
    # ------------------------------------------------------------------
    @callback
    def _handle_state_change(self, event: Event[EventStateChangedData]) -> None:
        entity_id = event.data["entity_id"]
        self._apply_entity_state(entity_id, event.data["new_state"])

    def _apply_entity_state(self, entity_id: str, state) -> None:
        data = self.entry.data
        if entity_id in self._entity_map:
            bucket, field_name = self._entity_map[entity_id]
            value = _to_float(state)
            if (
                bucket == "home"
                and field_name == "pv"
                and value == -1.0
                and state is not None
                and state.state in ("unknown", "unavailable")
                and self.entry.options.get(
                    "pv_unavailable_as_zero", DEFAULT_PV_UNAVAILABLE_AS_ZERO
                )
            ):
                value = 0.0
            getattr(self, bucket)[field_name] = value
            return
        if entity_id == data.get("pv_forecast_entity"):
            self.pv_forecast = _to_float(state, 0.0)
        elif entity_id == data.get("car_soc_entity"):
            self.car["soc"] = _to_float(state)
        elif entity_id == data.get("car_end_entity"):
            self.car["end"] = state.state if state and state.state not in (
                "unknown", "unavailable", None
            ) else None
        elif entity_id == data.get("car_location_entity"):
            self.car["location"] = state.state if state else None
        elif entity_id == data.get("car_power_entity"):
            self.car["power"] = _to_float(state)

    # ------------------------------------------------------------------
    # Modbus-Diagnose (für sensor.pvsc_modbus_*)
    # ------------------------------------------------------------------
    @property
    def modbus_consecutive_failures(self) -> int:
        return self._modbus.consecutive_failures if self._modbus else 0

    @property
    def modbus_seconds_until_retry(self) -> float:
        return round(self._modbus.seconds_until_retry, 1) if self._modbus else 0.0

    # ------------------------------------------------------------------
    # Lastverteilung zwischen mehreren Wallboxen (Priorität + Globallimit)
    # ------------------------------------------------------------------
    @property
    def charge_priority(self) -> int:
        """Priorität dieses Eintrags (Option charge_priority, 1 = höchste).
        Boxen mit gleicher Priorität verhalten sich zueinander wie bisher
        (unabhängig, keine Arbitrierung) - für Lastverteilung sollten pro
        Eintrag unterschiedliche Werte vergeben werden."""
        return int(self.entry.options.get("charge_priority", 1))

    def _peer_coordinators(self) -> list["PVSCCoordinator"]:
        """Alle anderen aktuell geladenen Wallbox-Einträge."""
        return [
            c
            for c in self.hass.data.get(DOMAIN, {}).values()
            if c is not self and isinstance(c, PVSCCoordinator)
        ]

    def _effective_fleet_limit(self) -> int:
        """Globales Leistungslimit über ALLE Wallboxen (W, 0 = aus). Da
        Optionen pro Eintrag gespeichert werden, gilt der KLEINSTE
        konfigurierte Wert (>0) aller geladenen Einträge - am besten in
        allen Einträgen denselben Wert setzen."""
        limits = [
            int(c.entry.options.get("fleet_max_watts", 0))
            for c in (self, *self._peer_coordinators())
        ]
        limits = [lim for lim in limits if lim > 0]
        return min(limits) if limits else 0

    @property
    def modbus_errors_24h(self) -> int:
        """Anzahl echter Modbus-Fehler in den letzten 24 Stunden (Cool-down-
        Ticks zählen nicht mit - die sind nur die Folge eines bereits
        gezählten Fehlers). Zählt seit dem letzten HA-Neustart."""
        cutoff = time.time() - 24 * 3600
        self._modbus_error_ts = [t for t in self._modbus_error_ts if t > cutoff]
        return len(self._modbus_error_ts)

    # ------------------------------------------------------------------
    # Periodischer Tick: Wallbox-Zustand aktualisieren -> Regel-Logik ->
    # ggf. schreiben (nur wenn control_enabled)
    # ------------------------------------------------------------------
    async def _async_tick(self, _now=None) -> None:
        if self._tick_running:
            # async_track_time_interval wartet nicht auf den vorherigen
            # Aufruf - falls ein Modbus-Vorgang (z.B. durch Timeout) mal
            # länger braucht als das Poll-Intervall, würde sonst ein
            # zweiter Tick parallel starten. Lieber diesen Durchlauf
            # überspringen, als zwei _calculate()/_apply_changes()-Läufe
            # gleichzeitig laufen zu lassen.
            _LOGGER.warning(
                "PVSC: vorheriger Tick läuft noch (Modbus-Vorgang langsam?) - "
                "dieser Tick wird übersprungen, um Überlappung zu vermeiden"
            )
            return
        self._tick_running = True
        try:
            # Wallbox-Zustand wird IMMER direkt per Modbus gelesen -
            # control_enabled steuert ausschließlich, ob auch geschrieben
            # wird (Start/Stopp/Ampere/Phasen).
            await self._poll_modbus_direct()
            await self._maybe_notify_modbus_change()

            self._sync_state_from_em2go()
            await self._maybe_notify_charging_change()

            changes = self._calculate()
            if changes.get("made"):
                await self._apply_changes(changes)

            # plug_changed ist ein "einmaliges" Ereignis-Flag - nach
            # Verbrauch durch _calculate() (und ggf. _apply_changes())
            # zurücksetzen, damit es nicht dauerhaft hängen bleibt (analog
            # zum Reset in der Original-Flow-Function nach erfolgreicher
            # Übermittlung).
            self.em2go["plug_changed"] = False

            self._push_updates()
        finally:
            self._tick_running = False

    async def _maybe_notify_charging_change(self) -> None:
        """Meldung bei Ladestart/-stopp (Ersatz für die Node-RED
        Telegram-Nachrichten). Die Ziel-Entity ist per Options-Flow
        konfigurierbar (notify_entity); notify_enabled=False schaltet
        die Meldungen ab. Kein Versand beim allerersten Tick nach dem
        Start und - beim Stopp - wenn kein Stecker steckt (z.B.
        Wallbox-Neustart ohne Auto)."""
        charging = self.em2go["state"] in (3, 4)
        prev = self._last_charging
        self._last_charging = charging
        if prev is None or charging == prev:
            return
        if not self.entry.options.get("notify_enabled", True):
            return
        notify_entity = self.entry.options.get("notify_entity", DEFAULT_NOTIFY_ENTITY)
        if not notify_entity:
            return

        en = self._lang() == "en"

        if charging:
            if en:
                message = (
                    "Wallbox: charging started\n"
                    f"Meter: {self.em2go['energy']:g} kWh\n"
                    f"Current: {self.em2go['ampere']:g} A"
                )
            else:
                message = (
                    "Wallbox: Ladung gestartet\n"
                    f"Zähler: {self.em2go['energy']:g} kWh\n"
                    f"Strom: {self.em2go['ampere']:g} A"
                )
        else:
            unplugged = self.em2go["plug"] != 1
            if unplugged and not self.em2go.get("plug_changed"):
                # Kein Stecker und auch kein frischer Stecker-Wechsel in
                # diesem Tick -> vermutlich Wallbox-Neustart ohne Auto,
                # keine Meldung (wie im Node-RED-Flow). Ein ECHTES
                # Abstecken (plug_changed=True) meldet dagegen sehr wohl.
                return
            if en:
                grund = "Unplugged" if unplugged else self.stop_cause_text
                message = (
                    "Wallbox: charging finished\n"
                    f"Charged: {self.em2go['loaded_kwh']:g} kWh\n"
                    f"Meter: {self.em2go['energy']:g} kWh\n"
                    f"Reason: {grund}"
                )
            else:
                grund = "Stecker gezogen" if unplugged else self.stop_cause_text
                message = (
                    "Wallbox: Ladung beendet\n"
                    f"Geladen: {self.em2go['loaded_kwh']:g} kWh\n"
                    f"Zähler: {self.em2go['energy']:g} kWh\n"
                    f"Grund: {grund}"
                )
        if self.has_car_soc and self.car["soc"] >= 0:
            message += (
                f"\nCar: {round(self.car['soc'])} %"
                if en
                else f"\nAuto: {round(self.car['soc'])} %"
            )

        await self._send_notify(notify_entity, message)

    async def _send_notify(self, notify_entity: str, message: str) -> None:
        """Verschickt `message` an `notify_entity` per telegram_bot.send_message.

        Bewusst NICHT die generische notify.send_message Action: Die
        schickt hier standardmäßig mit Markdown-Parsing, und Texte mit
        Bindestrichen/Punkten/Klammern (z.B. "PV-Überschuss", Sätze mit
        Punkt) lassen Telegram mit "BadRequest: can't parse entities"
        scheitern - und zwar lautlos, weil die anderen Aufrufer bislang
        mit blocking=False liefen. parse_mode=plain_text umgeht das.
        Setzt voraus, dass notify_entity von der telegram_bot-Integration
        stammt (wie in dieser Installation der Fall) - keine generische
        Lösung für beliebige notify-Plattformen mehr.

        Der Service-Aufruf läuft als eigener Task: Er wird zwar weiterhin mit
        blocking=True abgewartet und sein Fehler geloggt (genau das war der
        Fix aus 0.5.2 - mit blocking=False scheiterte der Versand lautlos),
        aber eben NICHT im Regel-Tick. Sonst würde eine langsame oder
        hängende Telegram-API die Ladesteuerung für diese Zeit anhalten -
        inklusive eines fälligen Stopps."""
        self.hass.async_create_task(self._async_do_notify(notify_entity, message))

    async def _async_do_notify(self, notify_entity: str, message: str) -> None:
        try:
            await self.hass.services.async_call(
                "telegram_bot",
                "send_message",
                {"entity_id": notify_entity, "message": message, "parse_mode": "plain_text"},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 - Meldung darf Regelung nie stören
            _LOGGER.warning(
                "PVSC: Benachrichtigung über %s fehlgeschlagen: %s", notify_entity, err
            )

    async def _maybe_notify_modbus_change(self) -> None:
        """Meldung bei Verbindungsverlust/-wiederherstellung zur Wallbox.

        Während die Modbus-Verbindung down ist, werden weder aktuelle
        Wallbox-Werte gelesen NOCH neue Ampere/Start/Stopp-Befehle
        geschrieben - die physische Wallbox bleibt auf ihrem letzten
        erfolgreich übermittelten Stand "eingefroren", während sich PV,
        Hauslast und damit der berechnete Zielwert im Hintergrund munter
        weiterändern (nur eben wirkungslos). Ohne diese Meldung fällt ein
        WLAN-/Verbindungsausfall zur Wallbox sonst erst auf, wenn jemand
        zufällig die Modbus-Diagnose-Sensoren prüft oder das Auto mit einer
        Ladeleistung lädt, die zum aktuellen Überschuss nicht mehr passt.

        Schwelle MODBUS_NOTIFY_THRESHOLD statt sofort beim ersten Fehler,
        um keine Meldung wegen eines einzelnen Timeout-Ausreißers zu
        verschicken. Die "wieder verbunden"-Meldung kommt nur, wenn zuvor
        tatsächlich eine "Verbindung verloren"-Meldung verschickt wurde."""
        if not self.entry.options.get("notify_enabled", True):
            return
        notify_entity = self.entry.options.get("notify_entity", DEFAULT_NOTIFY_ENTITY)
        if not notify_entity:
            return

        en = self._lang() == "en"

        if not self.modbus_ok:
            if (
                not self._modbus_down_notified
                and self.modbus_consecutive_failures >= MODBUS_NOTIFY_THRESHOLD
            ):
                self._modbus_down_notified = True
                if en:
                    message = (
                        "Wallbox: connection lost\n"
                        f"{self.modbus_consecutive_failures} consecutive Modbus errors\n"
                        "The wallbox is now frozen at its last known ampere/state - "
                        "it will NOT react to changing PV surplus until the "
                        "connection is back."
                    )
                else:
                    message = (
                        "Wallbox: Verbindung verloren\n"
                        f"{self.modbus_consecutive_failures} Modbus-Fehler in Folge\n"
                        "Die Wallbox lädt jetzt eingefroren mit ihrem letzten "
                        "bekannten Ampere-Wert weiter - sie reagiert NICHT mehr "
                        "auf den PV-Überschuss, bis die Verbindung wieder da ist."
                    )
                await self._send_notify(notify_entity, message)
        elif self._modbus_down_notified:
            self._modbus_down_notified = False
            message = (
                "Wallbox: connection restored" if en else "Wallbox: Verbindung wiederhergestellt"
            )
            await self._send_notify(notify_entity, message)

    def _sync_state_from_em2go(self) -> None:
        """Gleicht self.state IMMER an den tatsächlichen (gelesenen oder
        gespiegelten) Wallbox-Zustand an - unabhängig davon, wer gerade
        steuert. State 3=Starting, 4=Charging gelten als "lädt"."""
        actually_charging = self.em2go["state"] in (3, 4)
        if actually_charging != self.state:
            self.state = actually_charging

    async def _poll_modbus_direct(self) -> None:
        assert self._modbus is not None
        try:
            values: dict[str, list[int]] = {}
            for name, address, quantity in MODBUS_READS:
                values[name] = await self._modbus.read_holding_registers(address, quantity)

            prev_plug = self.em2go["plug"]
            state_plug_error = values["state_plug_error"]
            new_state = state_plug_error[0]
            new_plug = state_plug_error[1] if len(state_plug_error) > 1 else -1
            new_error = state_plug_error[2] if len(state_plug_error) > 2 else -1

            self.em2go["plug_changed"] = prev_plug not in (-1, new_plug) and prev_plug != new_plug
            self.em2go["state"] = new_state
            self.em2go["plug"] = new_plug
            self.em2go["error"] = new_error
            self.em2go["power"] = _u32(values["power"])
            self.em2go["l1"] = _u32(values["l1"])
            self.em2go["l2"] = _u32(values["l2"])
            self.em2go["l3"] = _u32(values["l3"])
            # Register 28 liefert kWh*10 (per Vergleich mit dem historischen
            # Zählerstand verifiziert), NICHT Wh -> auf echte kWh normieren.
            self.em2go["energy"] = _u32(values["energy"]) / 10
            # Register liefert Ampere*10 bzw. kWh*10 - hier auf die
            # einheitliche interne Darstellung (echte Ampere/kWh) umrechnen.
            self.em2go["loaded_kwh"] = values["loaded"][0] / 10
            self.em2go["time"] = _u32(values["time"])
            self.em2go["err_limit"] = values["err_limit"][0]
            self.em2go["ampere"] = values["ampere"][0] / 10
            self.em2go["mode"] = values["mode"][0]
            self.em2go["phases"] = values["phases"][0]

            # Schattenwert self.ampere EINMALIG mit dem echten Register-Wert
            # abgleichen. Ohne das startet die Integration nach jedem
            # HA-Neustart mit der Annahme "Wallbox steht auf MIN_A" - lädt das
            # Auto gerade mit 13 A, hält die Hysterese den (falschen)
            # Schattenwert für maßgeblich und trifft ihre Entscheidungen auf
            # dieser Basis. Bewusst NUR beim ersten erfolgreichen Poll: ein
            # dauerhafter Abgleich würde auch fremde Änderungen (App, andere
            # Steuerung) übernehmen und damit die eigene Regelung verwässern.
            if not self._ampere_seeded and self.em2go["ampere"] > 0:
                self._ampere_seeded = True
                self.ampere = self.em2go["ampere"]

            self.modbus_ok = True
            self.modbus_last_error = None
        except ModbusCooldownError as err:
            # Erwartetes Verhalten während des Cool-downs - kein neuer Fehler,
            # daher nur Debug-Log statt Warnung bei jedem Tick.
            self.modbus_ok = False
            self.modbus_last_error = str(err)
            _LOGGER.debug("PVSC Modbus Cool-down: %s", err)
        except ModbusError as err:
            self.modbus_ok = False
            self.modbus_last_error = str(err)
            self._modbus_error_ts.append(time.time())
            _LOGGER.warning("PVSC Modbus-Fehler: %s", err)

    def _rollback_state_change(self, change: dict) -> None:
        """Nimmt die in _calculate() vorweggenommene Zustandsänderung zurück,
        wenn der Schreibvorgang NICHT stattgefunden hat (Rate-Limit oder
        Modbus-Fehler). Ohne das Zurücksetzen von last_state_change_ts würde
        das Mindestintervall zwischen zwei Schaltvorgängen auf einen
        Vorgang gezählt, der nie passiert ist, und den Wiederholversuch
        zusätzlich verzögern."""
        self.state = change["old"]
        self.state_change_ts = 0
        self.last_state_change_ts = change["prev_last_ts"]

    def _rollback_ampere_change(self, change: dict) -> None:
        """Wie _rollback_state_change(), nur für den Ladestrom."""
        self.ampere = change["old"]
        self.ampere_change_ts = 0
        self.last_ampere_change_ts = change["prev_last_ts"]

    async def _apply_changes(self, changes: dict) -> None:
        if not self.control_enabled:
            _LOGGER.debug(
                "PVSC Steuerung aus: würde jetzt %s ausführen, control_enabled ist aus",
                changes,
            )
            return
        assert self._modbus is not None

        # Wird True, wenn ein geplanter Zustandswechsel NICHT stattgefunden
        # hat. Ein in derselben Runde geplanter Ampere-Wert gehört dann zu
        # einem Ladevorgang, der gar nicht startet - er würde sonst in die
        # stehende Wallbox geschrieben.
        state_change_dropped = False

        if "state" in changes:
            now_ts = time.time()
            new_state = changes["state"]["new"]
            recent = [t for t in self.switch_history if now_ts - t < SWITCH_RATE_LIMIT_WINDOW]
            # Das Rate-Limit gilt bewusst NUR für STARTS. Ein Stopp ist immer
            # die sichere Richtung: Wird er blockiert, lädt das Auto weiter
            # Netzstrom, obwohl die Regelung (oder der Nutzer per
            # Override "Stop") ihn ausdrücklich beenden will. Vorher zählte
            # jeder Schaltversuch in beide Richtungen mit, sodass z.B.
            # Start -> Wolke -> Stopp -> Sonne -> Start das Kontingent
            # aufbrauchte und ein anschließender Nutzer-Stopp bis zu 15
            # Minuten lang ignoriert wurde.
            if new_state and len(recent) >= SWITCH_RATE_LIMIT_MAX:
                _LOGGER.warning(
                    "PVSC Rate-Limit: %d Schaltvorgänge in 15 Min - Start blockiert",
                    len(recent),
                )
                self._rollback_state_change(changes["state"])
                state_change_dropped = True
            else:
                try:
                    await self._modbus.write_single_register(
                        REG_ACTION, ACTION_START if new_state else ACTION_STOP
                    )
                except ModbusError as err:
                    _LOGGER.error("PVSC: Fehler beim Schreiben von state: %s", err)
                    self._rollback_state_change(changes["state"])
                    state_change_dropped = True
                else:
                    # Erst ein BESTÄTIGT geschriebener Schaltvorgang zählt
                    # gegen das Rate-Limit. Vorher wurde schon vor dem
                    # Schreibversuch gezählt - bei einem Verbindungsausfall
                    # verbrauchten die fehlgeschlagenen Versuche das gesamte
                    # Kontingent, und der echte Stopp nach der Wiederkehr der
                    # Verbindung wurde dann abgelehnt.
                    recent.append(now_ts)
                    self.switch_history = recent

        if "ampere" in changes and state_change_dropped:
            # Der Ampere-Wert wurde für den Start mitgeplant (siehe
            # force_ampere_write in _calculate()); ohne den Start ist er
            # gegenstandslos.
            self._rollback_ampere_change(changes["ampere"])
        elif "ampere" in changes:
            try:
                await self._modbus.write_single_register(
                    REG_AMPERE, int(round(changes["ampere"]["new"] * 10))
                )
            except ModbusError as err:
                _LOGGER.error("PVSC: Fehler beim Schreiben von ampere: %s", err)
                # Schattenwert zurücknehmen: self.ampere soll spiegeln, was
                # die Wallbox WIRKLICH kommandiert bekommen hat. Ohne das
                # Rollback gilt der neue Zielwert intern als erreicht, das
                # Totband greift sofort - und der fehlgeschlagene Schreib-
                # vorgang wird nie wiederholt, bis der Überschuss weit genug
                # weiterdriftet.
                self._rollback_ampere_change(changes["ampere"])

        if "phases" in changes:
            try:
                await self._modbus.write_single_register(REG_PHASES, changes["phases"]["new"])
            except ModbusError as err:
                _LOGGER.error("PVSC: Fehler beim Schreiben von phases: %s", err)

        if "err_limit" in changes:
            try:
                await self._modbus.write_single_register(REG_ERR_LIMIT, changes["err_limit"]["new"])
            except ModbusError as err:
                _LOGGER.error("PVSC: Fehler beim Schreiben von err_limit: %s", err)

    # ------------------------------------------------------------------
    # Die eigentliche Regel-Logik - 1:1 Port von pvFlow.js PvSurplusCalculation
    # ------------------------------------------------------------------
    def _calculate(self) -> dict:  # noqa: C901 - bewusst 1:1 zur Vorlage
        now = time.time()
        home = self.home
        car = self.car
        em2go = self.em2go
        s = self.settings

        override_mode = self.override.get("mode", "pv")
        changes: dict = {}

        # Sicherheits-Gate: alle konfigurierten Kern-Sensoren (PV, Last,
        # Netzbezug/-einspeisung, Batterie, Heimspeicher-SOC) müssen
        # mindestens einmal einen echten Wert geliefert haben (nicht mehr
        # beim Start-Sentinel -1 stehen), bevor überhaupt geladen wird.
        # Verhindert Fehlentscheidungen durch fehlende/kaputte Sensoren
        # oder direkt nach einem HA-Neustart, bevor Zustände nachgeladen sind.
        core_ready = all(home[field] != -1 for field in self.core_ready_fields)
        self.core_ready = core_ready

        # Ohne Heimspeicher: SOC-Logik neutralisieren (wie "Speicher voll") -
        # SOC-Gate immer offen, Korrekturfaktor wird weiter unten fixiert.
        soc = home["soc"] if self.has_battery else 100.0

        max_load = self.entry.options.get("max_load", 4200)
        battery_kwh = self.entry.options.get("battery_kwh", 6.9)
        max_battery_discharge = self.entry.options.get("max_battery_discharge", 3000)
        inverter_max_output = self.entry.options.get("inverter_max_output", 4800)

        min_soc = s["min_soc"]
        optimal_soc = s["optimal_soc"]
        high_soc = s["high_soc"]

        # Bei schlechter PV-Prognose (< 2x Restkapazität Batterie) strengere
        # SOC-Grenzen. NUR wenn eine PV-Prognose-Entity konfiguriert ist: ohne
        # sie bleibt self.pv_forecast konstant 0.0, die Bedingung wäre bei
        # jedem SOC < 100 % erfüllt und würde die vom Nutzer eingestellten
        # SOC-Stufen dauerhaft und unsichtbar durch 80/90/95 ersetzen (ein
        # min_soc von z.B. 40 % hätte nie gewirkt). Die Prognose-Entity ist
        # laut Setup-Dialog ausdrücklich optional - "nicht konfiguriert" darf
        # deshalb nicht wie "schlechte Prognose" behandelt werden.
        if (
            self.has_battery
            and self.has_pv_forecast
            and self.pv_forecast < (battery_kwh * ((100 - soc) / 100) * 2)
        ):
            min_soc, optimal_soc, high_soc = 80, 90, 95
        self._effective_min_soc = min_soc

        local_now = dt_util.now()

        # ── Override: stop ──────────────────────────────────────────
        if override_mode == "stop":
            if self.state is True or em2go["plug_changed"]:
                changes["made"] = True
                changes["state"] = {
                    "old": self.state,
                    "new": False,
                    "prev_last_ts": self.last_state_change_ts,
                }
                self.state = False
            # target_state und die Arbitrierungs-Flags hier ausdrücklich
            # zurücksetzen: Der frühe return überspringt die Stelle weiter
            # unten, an der sie sonst gesetzt werden. Blieben sie auf ihrem
            # Wert von vor dem Override stehen (z.B. target_state=True aus
            # einer laufenden Start-Hysterese), würde eine per Override
            # gestoppte Box mit hoher Priorität eine niedriger priorisierte
            # Box dauerhaft am Start hindern ("wartet auf Wallbox mit höherer
            # Priorität"), obwohl sie selbst nie laden wird.
            self.target_state = False
            self._prio_blocked = False
            self._fleet_blocked = False
            self.status_text = "🚫 Override: STOP"
            self.status_color = "grey"
            return changes

        # Nächtliches Zurücksetzen des Abbruchgrundes (0-5 Uhr)
        if self.stop_cause and 0 <= local_now.hour <= 5:
            self.stop_cause = STOP_CAUSE_NONE

        self.pv = home["pv"]

        min_a = 6 + (0 if self.state else 1)
        # Maximaler Ladestrom per Option (16 A = 11-kW-, 32 A = 22-kW-Version)
        max_a = self.entry.options.get("max_ampere", MAX_A)
        # car_charge_phases (Options-Flow, Default 3): manche Autos laden
        # auch bei 3-phasig angebotenem Strom nur auf 2 Phasen. Wird unten
        # ueberall dort statt der rohen em2go["phases"] verwendet, wo aus
        # einer Watt-Vorgabe ein Ampere-Zielwert (oder umgekehrt) berechnet
        # wird - sonst bleibt der Zielwert systematisch zu niedrig (GitHub #1,
        # Nachmeldung nach 0.5.2b1: der erste Fix deckte nur die
        # Umschalt-Schwellen phase_up_watts/phase_down_watts ab, nicht diese
        # Umrechnungen).
        car_charge_phases = int(
            self.entry.options.get("car_charge_phases", DEFAULT_CAR_CHARGE_PHASES)
        )
        # Standort-Pflicht abschaltbar (Options-Flow, Default aus): ein
        # Connected-Car-Tracker liefert "unavailable" statt "home", wenn das
        # Auto ohne GPS-/Funkempfang steht (Garage) - Ladezustand/-leistung
        # kommen dabei oft trotzdem an. Betrifft NUR die Start/Stopp-
        # Bedingung unten und den Abbruchgrund-Text; car["location"] wird
        # weiterhin angezeigt (binary_sensor.pvsc_car_home).
        ignore_car_location = self.entry.options.get(
            "ignore_car_location", DEFAULT_IGNORE_CAR_LOCATION
        )
        # Mindestleistung für die Start/Stopp-Entscheidung: Bei aktiver
        # Phasenautomatik zählt das 1-PHASIGE Minimum - fällt der Überschuss
        # unter das 3-phasige (bzw. bei car_charge_phases=2: 2-phasige)
        # Minimum, wird runtergeschaltet statt gestoppt.
        min_phases = em2go["phases"] if em2go["phases"] in (1, 3) else 1
        if s.get("phase_auto"):
            min_phases = 1
        min_watts = min_a * min(min_phases, car_charge_phases) * VOLT

        # ── Überschussberechnung ────────────────────────────────────
        surplus_mode = s["surplus_mode"]
        if surplus_mode == "saldo" and (
            home["import"] < 0 or home["export"] < 0 or home["charge"] < 0 or home["discharge"] < 0
        ):
            surplus_mode = "load (saldo-fallback)"
            # Der Rückfall auf den Last-Modus ist von außen sonst nicht
            # erkennbar (kein eigener Sensor, kein Statustext) - zumindest
            # im Debug-Log festhalten, WELCHER Wert gefehlt hat.
            _LOGGER.debug(
                "PVSC: Saldo-Modus nicht möglich (import=%s export=%s charge=%s "
                "discharge=%s) - dieser Tick rechnet im Last-Modus",
                home["import"], home["export"], home["charge"], home["discharge"],
            )

        if surplus_mode == "saldo":
            surplus = round(
                em2go["power"] + home["export"] - home["import"] + home["charge"] - home["discharge"]
            )
            self.load = round(self.pv - surplus)
            surplus = max(surplus, 0)
        elif home["load"] < 0 or self.pv < 0:
            # Sentinel-Schutz: _to_float() liefert -1, wenn eine Quell-Entity
            # gerade "unavailable"/"unknown" ist (z.B. weil ihre eigene
            # Integration neu verbindet). Ungeprüft ergäbe eine fehlende
            # Hauslast load = -1 - P_Auto und damit einen FIKTIVEN Überschuss
            # von pv + P_Auto + 1 W - die Regelung würde die Wallbox in
            # Richtung Maximalstrom hochfahren und dafür echte Netzleistung
            # ziehen. Deshalb: Überschuss auf 0 (sichere Richtung), letzte
            # bekannte Hauslast unverändert stehen lassen. Der Ampere-Zielwert
            # wird weiter unten zusätzlich eingefroren, solange core_ready
            # False ist - ein kurzer Aussetzer ändert damit gar nichts.
            surplus = 0
        else:
            self.load = home["load"] - em2go["power"]
            surplus = round(max(self.pv - self.load, 0))

        self.surplus = surplus
        car_surplus = surplus

        # ── SOC-abhängige Batterienutzung als Puffer ────────────────
        self.battery.support_watts = 0
        if car_surplus < min_watts:
            self.battery.support_watts = max(min_watts - car_surplus, 0)
            # Wechselrichter-Ausgangslimit nur anwenden, wenn eine PV1-Quelle
            # konfiguriert ist - ohne sie gäbe es nur den Sentinel-Wert -1,
            # was die Klammer sinnlos verfälschen würde.
            if self.has_pv1 and (home["pv1"] + self.battery.support_watts) > inverter_max_output:
                self.battery.support_watts = max(0, inverter_max_output - home["pv1"])
            if home["discharge"] > max_battery_discharge or (
                home["discharge"] + self.battery.support_watts > max_battery_discharge
            ):
                self.battery.support_watts = 0

        # Without a home battery the shortfall is not battery usage; sampling
        # it would label every low-surplus stop as "high battery usage".
        if self.has_battery:
            if now > (self.battery.usage_cache_ts + 60):
                self.battery.add_minute_sample(now)
            else:
                self.battery.add_tick_sample()

        if not self.has_battery:
            # Ohne Heimspeicher: keine SOC-Stufen, keine Batterie-Unterstützung.
            # Faktor 1.0 = Überschuss wird 1:1 genutzt (manueller Faktor über
            # correction_auto=aus weiterhin möglich).
            self.correction_faktor = 1.0
            self.battery.support_watts = 0
        elif soc >= high_soc:
            self.correction_faktor = 1.05 if self.battery.support_watts < 50 else 1.0
            # Auch hier gilt: ohne konfigurierte Prognose-Entity ist
            # self.pv_forecast konstant 0.0 und "< 5 kWh Restertrag" wäre
            # jeden Nachmittag ab 15 Uhr dauerhaft erfüllt - der
            # Korrekturfaktor würde also ohne Grund und ohne Hinweis täglich
            # auf 0.9 gedrückt und die Batterie-Unterstützung abgeschaltet.
            if self.has_pv_forecast and local_now.hour >= 15 and self.pv_forecast < 5:
                self.correction_faktor = 0.9
                self.battery.support_watts = 0
        elif soc >= optimal_soc:
            self.correction_faktor = 0.9
        elif soc >= min_soc:
            self.correction_faktor = 0.75
            self.battery.support_watts = 0
        else:
            self.correction_faktor = 0
            self.battery.support_watts = 0

        battery_avg = self.battery.cache_avg()
        if self.battery.support_watts > 50 and (
            self.stop_cause > 0
            or (self.load + self.battery.support_watts) > max_load
            or battery_avg > min_watts
            or soc <= high_soc
        ):
            self.battery.support_watts = 0

        if self.stop_cause > 0 and car_surplus > min_watts and self.battery.support_watts < 50:
            self.stop_cause = STOP_CAUSE_NONE

        corr_auto = s["correction_auto"]
        if not corr_auto:
            self.correction_faktor = s["correction_factor"] / 100

        car_surplus = round(surplus * self.correction_faktor + self.battery.support_watts)
        car_surplus = max(0, car_surplus)
        if em2go["power"] > 0:
            self.surplus = surplus - car_surplus
        self.car_surplus = car_surplus

        effektive_phasen = min(max(em2go["phases"], 1), car_charge_phases)

        target_ampere = round(car_surplus / (VOLT * effektive_phasen) * 10) / 10
        target_ampere = min(max_a, max(min_a, target_ampere))

        # Sicherheits-Gate für den LADESTROM: Fehlt einer der konfigurierten
        # Kern-Sensoren (core_ready False), beruht der oben berechnete
        # Überschuss auf unvollständigen Daten und darf den Ladestrom NICHT
        # verändern. Zielwert deshalb auf den zuletzt kommandierten Wert
        # einfrieren - dann greift das Totband weiter unten und es wird gar
        # nichts geschrieben. Der Stopp-Pfad bleibt unberührt: core_ready ist
        # Teil von target_state, ein länger fehlender Sensor führt also nach
        # der normalen Stopp-Hysterese trotzdem zum Stopp.
        if not core_ready:
            target_ampere = self.ampere

        # Wird True, wenn der Ladestrom im SELBEN Tick mitgeschrieben werden
        # muss, obwohl die normale Ampere-Hysterese noch nicht abgelaufen ist
        # (Start und Phasenwechsel - siehe unten).
        force_ampere_write = False

        if override_mode == "manual":
            target_ampere = min(max_a, max(6, self.override.get("ampere", 6)))
            target_phases = self.override.get("phases", 1)
            if em2go["phases"] != target_phases:
                changes["made"] = True
                changes["phases"] = {"old": em2go["phases"], "new": target_phases}
        else:
            # PV-Modus: Standard ist 1-phasig. Mit aktivierter Phasen-
            # automatik wird während des Ladens auf 3 Phasen hochgeschaltet,
            # wenn der Auto-Überschuss PHASE_CHANGE_DELAY lang über
            # phase_up_watts liegt - und zurück auf 1 Phase, wenn er so
            # lange unter phase_down_watts fällt (Hysterese gegen Flattern).
            phase_up_watts = PHASE_UP_AMPERE * car_charge_phases * VOLT
            phase_down_watts = PHASE_DOWN_AMPERE * car_charge_phases * VOLT
            desired_phases = 1
            if s.get("phase_auto") and self.state and em2go["plug"] == 1:
                if em2go["phases"] == 3:
                    desired_phases = 3
                    if car_surplus < phase_down_watts:
                        if not self.phase_change_ts:
                            self.phase_change_ts = now
                        elif (now - self.phase_change_ts) > PHASE_CHANGE_DELAY:
                            desired_phases = 1
                            self.phase_change_ts = 0
                    else:
                        self.phase_change_ts = 0
                else:
                    if car_surplus > phase_up_watts:
                        if not self.phase_change_ts:
                            self.phase_change_ts = now
                        elif (now - self.phase_change_ts) > PHASE_CHANGE_DELAY:
                            desired_phases = 3
                            self.phase_change_ts = 0
                    else:
                        self.phase_change_ts = 0
            else:
                self.phase_change_ts = 0

            if em2go["phases"] not in (-1, desired_phases):
                changes["made"] = True
                changes["phases"] = {"old": em2go["phases"], "new": desired_phases}
                if self.state:
                    # Ampere MUSS beim Phasenwechsel im selben Tick mit
                    # angepasst werden: target_ampere oben ist noch für die
                    # ALTE Phasenzahl gerechnet. Beim Hochschalten 1 -> 3
                    # bliebe sonst der 1-phasige Sollwert (bis zu max_a)
                    # stehen und würde plötzlich auf drei Phasen fließen -
                    # also bis zum Dreifachen der eigentlich gewollten
                    # Leistung, für die volle Dauer von ampere_change_delay.
                    # Bewusst auf min_a statt auf den für die neue Phasenzahl
                    # umgerechneten Wert: die Wallbox/das Auto brauchen für
                    # den Phasenwechsel selbst einige Sekunden, und in welcher
                    # Reihenfolge beide Register real wirksam werden, ist von
                    # außen nicht sicher zu bestimmen. min_a ist in JEDER
                    # Zwischenkombination unkritisch; die normale Hysterese
                    # fährt den Strom danach wieder hoch (kurzzeitig etwas
                    # weniger laden ist die harmlose Fehlerrichtung).
                    target_ampere = min_a
                    force_ampere_write = True

        if em2go["err_limit"] != FIXED_ERR_LIMIT:
            changes["made"] = True
            changes["err_limit"] = {"old": em2go["err_limit"], "new": FIXED_ERR_LIMIT}

        # ── Lastverteilung zwischen mehreren Wallboxen ──────────────
        # Jede Box rechnet ihren Überschuss nur um die EIGENE Leistung
        # bereinigt - Boxen an denselben Quell-Sensoren konkurrieren also von
        # Natur aus. Die Arbitrierung macht daraus eine geordnete Verteilung:
        peers = self._peer_coordinators()
        my_prio = self.charge_priority
        higher = [p for p in peers if p.charge_priority < my_prio]
        lower = [p for p in peers if p.charge_priority > my_prio]

        # 1) Rückholbarer Überschuss: Was NIEDRIGER priorisierte Boxen gerade
        # verbrauchen, zählt für die Start-/Stopp-Entscheidung dieser Box als
        # verfügbar. Bei Engpass hält diese Box dadurch ihr target_state,
        # während die niedrigere das Defizit sieht und zuerst stoppt - erst
        # dann fließt die Leistung real hierher (Ampere folgen dem gemessenen
        # Überschuss, nicht dem rückholbaren).
        reclaimable = sum(max(p.em2go["power"], 0.0) for p in lower)

        # 2) Startsperre: Will eine HÖHER priorisierte Box laden (target_state),
        # lädt aber noch nicht (Start-Hysterese läuft), startet diese Box
        # nicht - sonst schnappen sich beide gleichzeitig denselben
        # Überschuss und takten sich anschließend gegenseitig herunter.
        # Gilt nur im PV-Modus; ein manueller Override ist eine bewusste
        # Nutzerentscheidung.
        # p.control_enabled ist Teil der Bedingung: eine Box, deren Schalter
        # "Steuerung aktiv" aus ist, schreibt nie auf ihre Wallbox und kann
        # ihr target_state=True daher niemals in einen echten Ladevorgang
        # überführen - ohne diese Prüfung würde sie eine niedriger
        # priorisierte Box dauerhaft blockieren.
        self._prio_blocked = override_mode != "manual" and any(
            p.target_state and not p.state and p.control_enabled for p in higher
        )

        # 3) Globales Leistungslimit (Option fleet_max_watts, kleinster
        # konfigurierter Wert aller Einträge, 0 = aus): Budget dieser Box =
        # Limit minus aktueller Leistung aller HÖHER priorisierten Boxen -
        # die höchste Priorität bekommt ihr Budget zuerst. Gilt bewusst AUCH
        # im manuellen Override (Sicherheitsgrenze vor Komfort).
        self._fleet_blocked = False
        fleet_limit = self._effective_fleet_limit()
        if fleet_limit > 0:
            higher_power = sum(max(p.em2go["power"], 0.0) for p in higher)
            budget = fleet_limit - higher_power
            budget_a = int(budget / (VOLT * effektive_phasen) * 10) / 10
            if budget_a < min_a:
                self._fleet_blocked = True
            elif budget_a < target_ampere:
                target_ampere = budget_a

        self.target_ampere = target_ampere

        target_state = (
            (override_mode == "manual" or (car_surplus + reclaimable) >= min_watts)
            and not self._prio_blocked
            and not self._fleet_blocked
            and soc >= min_soc
            and em2go["plug"] == 1
            and (not self.has_car_location or ignore_car_location or car["location"] == "home")
            and self.enabled
            and em2go["state"] != 6
            and core_ready
        )
        self.target_state = target_state
        if self.debug:
            _LOGGER.debug(
                "tick: override=%s plug=%s wallbox_state=%s state=%s target=%s "
                "core_ready=%s missing=%s pv=%s load=%s import=%s export=%s "
                "surplus=%s min_watts=%s enabled=%s control=%s stop_cause=%s",
                override_mode, em2go["plug"], em2go["state"], self.state, target_state,
                core_ready, [f for f in self.core_ready_fields if home[f] == -1],
                self.pv, home["load"], home["import"], home["export"],
                car_surplus, min_watts, self.enabled, self.control_enabled,
                self.stop_cause,
            )

        # Delays und Totband kommen seit 0.5.0b10 aus dem Options-Flow
        # ("Konfigurieren"; pro Config-Eintrag = pro Wallbox). Fallback-Kette:
        # entry.options -> zuvor über die number-Entities (0.5.0b6-b9) im
        # Store gespeicherter Wert -> Werkseinstellung. So bleibt ein früher
        # eingestellter Wert wirksam, bis der Options-Dialog einmal
        # gespeichert wird. STATE_CHANGE_INTERVAL/AMPERE_CHANGE_INTERVAL
        # bleiben bewusst fest (siehe const.py).
        opts = self.entry.options
        state_change_on_delay = opts.get(
            "state_change_on_delay", s.get("state_change_on_delay", DEFAULT_STATE_CHANGE_ON_DELAY)
        )
        state_change_off_delay = opts.get(
            "state_change_off_delay", s.get("state_change_off_delay", DEFAULT_STATE_CHANGE_OFF_DELAY)
        )
        ampere_change_delay = opts.get(
            "ampere_change_delay", s.get("ampere_change_delay", DEFAULT_AMPERE_CHANGE_DELAY)
        )

        state_change_delay = state_change_on_delay if target_state else state_change_off_delay
        state_change_needed = self.state != target_state or em2go["plug_changed"]
        deadband = opts.get("ampere_deadband", s.get("ampere_deadband", 0.1))
        ampere_change_needed = abs(self.ampere - target_ampere) >= deadband or em2go["plug_changed"]
        # STATE_CHANGE_INTERVAL ist das Mindestintervall zwischen zwei
        # ECHTEN Schaltvorgängen (siehe const.py). Es wird bewusst nur auf
        # STARTS angewendet: ein Stopp ist immer die sichere Richtung und darf
        # nie zusätzlich verzögert werden - sonst liefe das Auto nach einem
        # gerade erfolgten Start noch bis zu STATE_CHANGE_INTERVAL Sekunden
        # auf Netzstrom weiter, obwohl der Überschuss längst weg ist.
        state_change_allowed = (
            not self.state_change_ts
            or em2go["plug_changed"]
            or (
                (now - self.state_change_ts) > state_change_delay
                and (
                    not target_state
                    or (now - self.last_state_change_ts) > STATE_CHANGE_INTERVAL
                )
            )
        )
        ampere_change_allowed = (
            not self.ampere_change_ts
            or em2go["plug_changed"]
            or (
                (now - self.ampere_change_ts) > ampere_change_delay
                and (now - self.last_ampere_change_ts) > AMPERE_CHANGE_INTERVAL
            )
        )

        if em2go["plug"] == 1:
            if state_change_needed:
                if not self.state_change_ts and not em2go["plug_changed"]:
                    self.state_change_ts = now
                elif state_change_allowed:
                    if target_state is False:
                        # Abbruchgrund bestimmen. Reihenfolge/Schwellen:
                        # 1) Hohe Batterienutzung (battery_avg > 500 W) - unabhängig
                        #    vom SOC-Band, weil das auf eine kritisch hohe
                        #    Entladeleistung hindeutet, die man so oder so
                        #    sehen will.
                        # 2) Heimspeicher-SOC unter der ECHTEN Untergrenze
                        #    min_soc (nicht optimal_soc!) - das ist die Stufe,
                        #    unter der laut Konfiguration gar nicht mehr
                        #    geladen werden soll (target_state oben enthält
                        #    dafür bereits "soc >= min_soc").
                        # 3) Andere Gründe, warum target_state False wurde und
                        #    die schon einen eigenen, aussagekräftigeren
                        #    Status-Text haben (_build_status_text) - hier
                        #    bewusst KEINEN "zu wenig PV"-Grund setzen, sonst
                        #    wäre z.B. "Automatik deaktiviert" oder "Auto
                        #    nicht zuhause" fälschlich als PV-Mangel gemeldet.
                        # 4) Alles andere: schlicht zu wenig PV-Überschuss
                        #    (inkl. Fälle, in denen soc zwischen min_soc und
                        #    optimal_soc liegt und die Batterie deshalb nicht
                        #    mehr aushelfen darf - siehe Antwort im Chat: das
                        #    ist keine "SOC zu niedrig"-Situation im Sinne der
                        #    echten Untergrenze, sondern schlicht ein PV-
                        #    Engpass, den die Batterie-Politik nicht mehr
                        #    ausgleicht).
                        if self.has_battery and battery_avg > 500:
                            self.stop_cause = STOP_CAUSE_HIGH_BATTERY_USAGE
                        elif soc < min_soc:
                            self.stop_cause = STOP_CAUSE_LOW_SOC
                        elif (
                            not self.enabled
                            or em2go["state"] == 6
                            or (
                                self.has_car_location
                                and not ignore_car_location
                                and car["location"] != "home"
                            )
                            or not core_ready
                        ):
                            self.stop_cause = STOP_CAUSE_NONE
                        else:
                            self.stop_cause = STOP_CAUSE_LOW_SURPLUS
                        self.last_ampere_change_ts = now
                        self.ampere_change_ts = 0
                        target_ampere = min_a
                        self.target_ampere = min_a
                        self.ampere = min_a
                    else:
                        self.stop_cause = STOP_CAUSE_NONE
                        # Beim START den Ladestrom im SELBEN Tick mitschreiben.
                        # Register 91 behält seinen zuletzt geschriebenen Wert
                        # über einen Stopp hinweg (er wird ja auch als Ist-Wert
                        # zurückgelesen). Ohne diesen erzwungenen Schreib-
                        # vorgang würde die Wallbox nach dem Start zunächst mit
                        # dem ALTEN Strom des letzten Ladevorgangs (z.B. 16 A)
                        # weiterlaufen, bis die normale Ampere-Hysterese
                        # (ampere_change_delay, bis zu 10 Minuten einstellbar)
                        # abgelaufen ist - und in der Zeit Netzstrom ziehen.
                        force_ampere_write = True

                    changes["made"] = True
                    changes["state"] = {
                        "old": self.state,
                        "new": target_state,
                        "prev_last_ts": self.last_state_change_ts,
                    }
                    self.state = target_state
                    # Zeitstempel des TATSÄCHLICHEN Schaltvorgangs, nicht der
                    # des Hysterese-Starts: davor wurde das Mindestintervall
                    # ab dem Beginn der Wartezeit gemessen und war deshalb
                    # praktisch immer schon abgelaufen, sobald die Wartezeit
                    # selbst vorbei war - das Rate-Limit war damit wirkungslos.
                    self.last_state_change_ts = now
                    self.state_change_ts = 0
                    self.last_update = now
            else:
                self.state_change_ts = 0
        else:
            if em2go["plug_changed"]:
                changes["made"] = True
                changes["state"] = {
                    "old": self.state,
                    "new": False,
                    "prev_last_ts": self.last_state_change_ts,
                }
                self.state = False
                self.target_state = False
                target_ampere = min_a
                self.target_ampere = min_a
                self.ampere = min_a
                self.state_change_ts = 0
                self.ampere_change_ts = 0
                self.last_update = 0

        if self.state is True:
            if ampere_change_needed or force_ampere_write:
                if (
                    not self.ampere_change_ts
                    and not em2go["plug_changed"]
                    and not force_ampere_write
                ):
                    self.ampere_change_ts = now
                elif ampere_change_allowed or force_ampere_write:
                    changes["made"] = True
                    changes["ampere"] = {
                        "old": self.ampere,
                        "new": target_ampere,
                        "prev_last_ts": self.last_ampere_change_ts,
                    }
                    self.ampere = target_ampere
                    self.target_ampere = target_ampere
                    # Wie beim Zustandswechsel: Zeitstempel der tatsächlichen
                    # Änderung, nicht der des Hysterese-Beginns.
                    self.last_ampere_change_ts = now
                    self.ampere_change_ts = 0
                    self.last_update = now
            else:
                self.ampere_change_ts = 0

        self._build_status_text(
            override_mode, corr_auto, battery_avg, surplus_mode, state_change_needed,
            ampere_change_needed,
        )
        return changes

    def _build_status_text(
        self, override_mode, corr_auto, battery_avg, surplus_mode,
        state_change_needed, ampere_change_needed,
    ) -> None:
        """Kurzer Klartext-Status ohne Icons und ohne redundante Messwerte -
        PV, Hauslast, SOC, Überschuss usw. haben ihre eigenen Sensoren.
        Sprache folgt der HA-Systemsprache (siehe _lang())."""
        home = self.home
        em2go = self.em2go
        en = self._lang() == "en"

        if not getattr(self, "core_ready", True):
            text = "Waiting for sensor data" if en else "Warte auf Sensordaten"
        elif override_mode == "stop":
            text = "Stopped (override)" if en else "Gestoppt (Override)"
        elif em2go["plug"] != 1:
            text = "No vehicle connected" if en else "Kein Fahrzeug angeschlossen"
        elif self.state:
            if en:
                text = "Charging manually" if override_mode == "manual" else "Charging"
                text += f" at {self.ampere:g} A"
                if override_mode != "manual" and abs(self.target_ampere - self.ampere) >= 0.05:
                    text += f", target {self.target_ampere:g} A"
            else:
                text = "Lädt manuell" if override_mode == "manual" else "Lädt"
                text += f" mit {self.ampere:g} A"
                if override_mode != "manual" and abs(self.target_ampere - self.ampere) >= 0.05:
                    text += f", Ziel {self.target_ampere:g} A"
        elif self.target_state:
            text = "Start scheduled" if en else "Start geplant"
        elif not self.enabled:
            text = "Automation disabled" if en else "Automatik deaktiviert"
        elif self._fleet_blocked:
            text = (
                "Waiting: fleet power limit reached"
                if en
                else "Wartet: globales Leistungslimit erreicht"
            )
        elif self._prio_blocked:
            text = (
                "Waiting for higher-priority wallbox"
                if en
                else "Wartet auf Wallbox mit höherer Priorität"
            )
        elif (
            override_mode == "manual"
            and self.has_battery
            and home["soc"] < self._effective_min_soc
        ):
            # Der manuelle Override ist zwar eine bewusste Nutzerentscheidung,
            # die SOC-Untergrenze bleibt trotzdem ein harter Schutz für den
            # Heimspeicher (siehe target_state in _calculate()). Ohne diesen
            # eigenen Text meldete die Karte in dieser Situation bloß "Wartet
            # auf PV-Überschuss" - der Nutzer sah also nicht, dass sein
            # ausdrücklicher Ladebefehl an der SOC-Grenze hängt.
            text = (
                "Manual override blocked: home battery SOC too low"
                if en
                else "Manuell blockiert: Heimspeicher-SOC zu niedrig"
            )
        elif self.stop_cause:
            text = (
                f"Stopped: {self.stop_cause_text}" if en else f"Gestoppt: {self.stop_cause_text}"
            )
        elif em2go["state"] == 6:
            text = "Charging finished" if en else "Laden beendet"
        elif self.has_battery and home["soc"] < self._effective_min_soc:
            # _effective_min_soc statt settings["min_soc"]: bei schlechter
            # PV-Prognose hebt _calculate() die Untergrenze an - der Status
            # soll den WIRKSAMEN Wert widerspiegeln, sonst meldet die Karte
            # "Wartet auf PV-Überschuss", obwohl in Wahrheit die (angehobene)
            # SOC-Grenze blockiert.
            text = (
                "Waiting: home battery SOC too low"
                if en
                else "Wartet: Heimspeicher-SOC zu niedrig"
            )
        else:
            text = "Waiting for PV surplus" if en else "Wartet auf PV-Überschuss"

        color = "yellow"
        if self.state:
            color = "green"
        if state_change_needed or ampere_change_needed:
            color = "blue"
        if home["import"] > 100:
            color = "red"
        if self.has_battery and home["soc"] < min(self._effective_min_soc, 100):
            color = "grey"

        if not getattr(self, "core_ready", True):
            color = "grey"

        if not self.control_enabled:
            text = ("Control off: " + text) if en else ("Steuerung aus: " + text)

        self.status_text = text
        self.status_color = color


def _u32(regs: list[int]) -> float:
    """Kombiniert zwei 16-Bit Register zu einem vorzeichenlosen 32-Bit Wert (High-Word zuerst)."""
    if len(regs) < 2:
        return float(regs[0]) if regs else -1.0
    return float((regs[0] << 16) | regs[1])
