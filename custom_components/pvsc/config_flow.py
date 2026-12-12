"""Config- und Options-Flow für das EM2GO Home PV-Überschussladen (pvsc)."""
from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    DEFAULT_AMPERE_CHANGE_DELAY,
    DEFAULT_AMPERE_DEADBAND,
    DEFAULT_BATTERY_KWH,
    DEFAULT_CAR_CHARGE_PHASES,
    DEFAULT_IGNORE_CAR_LOCATION,
    DEFAULT_PV_UNAVAILABLE_AS_ZERO,
    DEFAULT_STATE_CHANGE_OFF_DELAY,
    DEFAULT_STATE_CHANGE_ON_DELAY,
    DEFAULT_INVERTER_MAX_OUTPUT,
    DEFAULT_MAX_BATTERY_DISCHARGE,
    DEFAULT_MAX_LOAD,
    MAX_A,
    DEFAULT_MODBUS_COMMAND_DELAY,
    DEFAULT_MODBUS_CONNECT_SETTLE_DELAY,
    DEFAULT_MODBUS_FRAMING,
    DEFAULT_MODBUS_PORT,
    DEFAULT_MODBUS_RECONNECT_BACKOFF,
    DEFAULT_MODBUS_TIMEOUT,
    DEFAULT_MODBUS_UNIT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)


def _entity_selector(domain: str | list[str] | None = None):
    return selector.selector({"entity": {"domain": domain}} if domain else {"entity": {}})


def _sensor_selector():
    return _entity_selector("sensor")


DATA_SCHEMA = vol.Schema(
    {
        vol.Required("modbus_host"): str,
        vol.Required("modbus_port", default=DEFAULT_MODBUS_PORT): int,
        vol.Required("modbus_unit", default=DEFAULT_MODBUS_UNIT): int,
        # Objekt-ID-Präfix für alle Entities dieses Eintrags (z.B.
        # sensor.<prefix>_status_text). Standard "pvsc"; bei einer zweiten
        # Wallbox z.B. "pvsc_garage" wählen, damit die Entity-IDs beider
        # Boxen eindeutig sind. Muss pro Eintrag einmalig sein.
        vol.Required("id_prefix", default="pvsc"): str,
        # Sicherheit: Neue Installationen starten mit inaktiver Steuerung
        # (False) - die Integration liest dann nur und schreibt erst auf die
        # Wallbox, wenn der Nutzer das bewusst aktiviert (hier oder später
        # am Schalter "Steuerung aktiv").
        vol.Required("control_on_start", default=False): bool,
        vol.Required("pv_entity"): _sensor_selector(),
        # pv1_entity ist optional: wird nur für eine zusätzliche
        # Wechselrichter-Ausgangslimit-Klammer beim Batterie-Support genutzt.
        # Ohne sie funktioniert die restliche Logik unverändert.
        vol.Optional("pv1_entity"): _sensor_selector(),
        vol.Required("load_entity"): _sensor_selector(),
        vol.Required("import_entity"): _sensor_selector(),
        vol.Required("export_entity"): _sensor_selector(),
        # Heimspeicher ist optional: Ohne home_soc_entity entfallen die
        # SOC-Stufen und die Batterie-Unterstützung komplett (Korrekturfaktor
        # dann fix 1.0 bzw. manueller Wert) - für Haushalte ohne Batterie.
        vol.Optional("battery_charge_entity"): _sensor_selector(),
        vol.Optional("battery_discharge_entity"): _sensor_selector(),
        vol.Optional("home_soc_entity"): _sensor_selector(),
        vol.Optional("pv_forecast_entity"): _sensor_selector(),
        # car_*-Entities sind rein informativ bzw. optional; car_location:
        # WENN gesetzt, muss das Auto "home" sein, damit geladen wird.
        vol.Optional("car_soc_entity"): _sensor_selector(),
        vol.Optional("car_end_entity"): _sensor_selector(),
        vol.Optional("car_location_entity"): _entity_selector("device_tracker"),
        vol.Optional("car_power_entity"): _sensor_selector(),
    }
)


_ID_PREFIX_RE = re.compile(r"^[a-z][a-z0-9_]{0,30}$")


class PVSCConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Einrichtungs-Dialog."""

    VERSION = 1

    def _validate_id_prefix(
        self, user_input: dict[str, Any], own_entry_id: str | None = None
    ) -> dict[str, str]:
        """Prüft das Objekt-ID-Präfix: gültiger Slug und einmalig über alle
        Einträge (außer dem eigenen bei Reconfigure)."""
        prefix = user_input.get("id_prefix", "pvsc")
        if not _ID_PREFIX_RE.match(prefix):
            return {"id_prefix": "invalid_prefix"}
        for other in self._async_current_entries():
            if other.entry_id == own_entry_id:
                continue
            if other.data.get("id_prefix", "pvsc") == prefix:
                return {"id_prefix": "prefix_in_use"}
        return {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate_id_prefix(user_input)
            if not errors:
                await self.async_set_unique_id(
                    f"{user_input['modbus_host']}:{user_input['modbus_port']}"
                )
                self._abort_if_unique_id_configured()
                # Host im Titel, damit mehrere Wallbox-Einträge auf der
                # Integrationsseite unterscheidbar sind (Titel ist über das
                # Stift-Symbol jederzeit umbenennbar).
                return self.async_create_entry(
                    title=f"EM2GO Home PV-Überschussladen ({user_input['modbus_host']})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(DATA_SCHEMA, user_input or {}),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        """Nachträgliches Ändern der Setup-Werte (Modbus-Host/IP, Port,
        Unit-ID, alle Sensor-Entities) über den Menüpunkt "Neu konfigurieren"
        am Config-Eintrag - ohne die Integration löschen und neu anlegen zu
        müssen. Die Live-Einstellungen (SOC-Stufen, Delays, Overrides, ...)
        bleiben dabei erhalten, weil sie im Store pro entry_id liegen und
        die entry_id unverändert bleibt."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            errors = self._validate_id_prefix(user_input, own_entry_id=entry.entry_id)
            if not errors:
                new_unique_id = f"{user_input['modbus_host']}:{user_input['modbus_port']}"
                # Duplikat-Schutz von Hand: Die unique_id ist "host:port". Ein
                # Wechsel auf die Adresse einer ANDEREN, bereits eingerichteten
                # Wallbox wird abgelehnt; die unveränderte eigene Adresse (oder
                # eine ganz neue) ist erlaubt.
                for other in self._async_current_entries():
                    if other.entry_id != entry.entry_id and other.unique_id == new_unique_id:
                        return self.async_abort(reason="already_configured")
                # data=user_input ersetzt entry.data KOMPLETT (kein Merge):
                # nur so lässt sich eine optionale Entity (z.B. Auto-Sensor)
                # durch Leeren des Feldes auch wieder ENTFERNEN. Alle übrigen
                # Schlüssel (inkl. control_on_start) sind Teil des Formulars.
                # Ein geändertes id_prefix wird beim Reload von
                # _async_apply_id_prefix() in __init__.py auf die bestehenden
                # Entities angewendet (Registry-Umbenennung).
                # async_update_and_abort statt async_update_reload_and_abort:
                # der in __init__.py registrierte update_listener reloaded
                # bei JEDER Entry-Änderung ohnehin schon - beides zusammen
                # ist seit HA 2026.6 deprecated (Doppel-Reload/Race) und wird
                # ab 2026.12 zum Error.
                return self.async_update_and_abort(
                    entry, unique_id=new_unique_id, data=user_input
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                DATA_SCHEMA, user_input or entry.data
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PVSCOptionsFlow(config_entry)


class PVSCOptionsFlow(config_entries.OptionsFlow):
    """Technische Feinabstimmung (selten geändert)."""

    def __init__(self, config_entry) -> None:
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = self._config_entry.options
        # Fallback für Delays/Totband: Werte, die in 0.5.0b6-b9 über die
        # (inzwischen entfernten) number-Entities gesetzt wurden, liegen im
        # Store des Coordinators - sie hier als Vorbelegung anbieten, damit
        # beim ersten Speichern des Dialogs nichts zurückspringt.
        coordinator = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        live = getattr(coordinator, "settings", {}) if coordinator else {}

        def _eff(key: str, default):
            return opts.get(key, live.get(key, default))
        schema = vol.Schema(
            {
                vol.Required(
                    "notify_enabled",
                    default=opts.get("notify_enabled", True),
                ): bool,
                # suggested_value, not default: the frontend drops an empty
                # picker from the submission, and a default of "" would then
                # be filled back in and rejected by the EntitySelector.
                # Left empty, the key is simply absent -> no notifications.
                vol.Optional(
                    "notify_entity",
                    description={"suggested_value": opts.get("notify_entity")},
                ): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="notify", integration="telegram_bot"
                    )
                ),
                vol.Required(
                    "max_load", default=opts.get("max_load", DEFAULT_MAX_LOAD)
                ): vol.Coerce(int),
                vol.Required(
                    "battery_kwh", default=opts.get("battery_kwh", DEFAULT_BATTERY_KWH)
                ): vol.Coerce(float),
                vol.Required(
                    "max_battery_discharge",
                    default=opts.get("max_battery_discharge", DEFAULT_MAX_BATTERY_DISCHARGE),
                ): vol.Coerce(int),
                vol.Required(
                    "inverter_max_output",
                    default=opts.get("inverter_max_output", DEFAULT_INVERTER_MAX_OUTPUT),
                ): vol.Coerce(int),
                # Bereichsgrenzen wie bei den übrigen Zahlenfeldern dieses
                # Formulars: Ein Poll-Intervall von 0 oder negativ lässt
                # async_track_time_interval bei jedem Event-Loop-Durchlauf
                # feuern - der Überlappungsschutz im Coordinator fängt das
                # zwar ab, protokolliert dann aber im Sekundentakt Warnungen.
                # Ein Timeout von 0 macht jede Modbus-Anfrage unmöglich.
                vol.Required(
                    "poll_interval",
                    default=opts.get("poll_interval", DEFAULT_POLL_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=2, max=300)),
                vol.Required(
                    "modbus_timeout",
                    default=opts.get("modbus_timeout", DEFAULT_MODBUS_TIMEOUT),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.2, max=30)),
                vol.Required(
                    "modbus_command_delay",
                    default=opts.get("modbus_command_delay", DEFAULT_MODBUS_COMMAND_DELAY),
                ): vol.All(vol.Coerce(float), vol.Range(min=0, max=5)),
                vol.Required(
                    "modbus_reconnect_backoff",
                    default=opts.get(
                        "modbus_reconnect_backoff", DEFAULT_MODBUS_RECONNECT_BACKOFF
                    ),
                ): vol.Coerce(float),
                vol.Required(
                    "modbus_connect_settle_delay",
                    default=opts.get(
                        "modbus_connect_settle_delay", DEFAULT_MODBUS_CONNECT_SETTLE_DELAY
                    ),
                ): vol.Coerce(float),
                vol.Required(
                    "modbus_framing",
                    default=opts.get("modbus_framing", DEFAULT_MODBUS_FRAMING),
                ): vol.In(["rtu", "mbap"]),
                vol.Required(
                    "max_ampere",
                    default=opts.get("max_ampere", MAX_A),
                ): vol.All(vol.Coerce(int), vol.Range(min=6, max=32)),
                # Manche Autos laden auch bei 3-phasig angebotenem Strom nur
                # auf 2 Phasen - dann muss die automatische Phasenumschaltung
                # (switch.pvsc_phase_auto) ihre Hochschalt-/Runterschalt-
                # schwellen auf 2 statt 3 Phasen rechnen, sonst passen sie
                # nicht zum real erreichbaren Minimum (GitHub Issue #1).
                #
                # Explizit als SelectSelector (Dropdown) statt vol.In([2, 3]):
                # ein reines vol.In mit wenigen Werten rendert das Formular
                # als Radio-Buttons, zeigt dabei aber den default-Wert nicht
                # vorausgewählt an. Werte als Strings, da SelectSelector sie
                # so speichert - beim Lesen im Coordinator daher int(...).
                vol.Required(
                    "car_charge_phases",
                    default=str(opts.get("car_charge_phases", DEFAULT_CAR_CHARGE_PHASES)),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["2", "3"],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                # Ist car_location_entity im Setup konfiguriert, verlangt der
                # Ladestart per Default zusaetzlich car["location"] == "home".
                # Ein Connected-Car-Tracker meldet GPS/Schloss-Status aber oft
                # "unavailable", wenn das Auto ohne Empfang steht (Garage/
                # Tiefgarage) - der Ladestart bleibt dann trotz verbundenem
                # Stecker blockiert. Hier abschaltbar, ohne car_location_entity
                # selbst zu entfernen (die Anzeige "Auto zuhause" bleibt).
                vol.Required(
                    "ignore_car_location",
                    default=opts.get("ignore_car_location", DEFAULT_IGNORE_CAR_LOCATION),
                ): bool,
                vol.Required(
                    "pv_unavailable_as_zero",
                    default=opts.get("pv_unavailable_as_zero", DEFAULT_PV_UNAVAILABLE_AS_ZERO),
                ): bool,
                # Hysterese-Delays und Ampere-Totband: seit 0.5.0b10 wieder
                # hier (statt als number-Entities) - Parameter, die selten
                # geändert werden. Pro Config-Eintrag = pro Wallbox.
                # Mindestwerte bewusst nicht 0: kürzere Werte würden das
                # Start-/Stopp-Verhalten zu nervös machen (Flattern) bzw. die
                # Wallbox mit zu häufigen Schreibzugriffen belasten.
                vol.Required(
                    "state_change_on_delay",
                    default=_eff("state_change_on_delay", DEFAULT_STATE_CHANGE_ON_DELAY),
                ): vol.All(vol.Coerce(int), vol.Range(min=60, max=1800)),
                vol.Required(
                    "state_change_off_delay",
                    default=_eff("state_change_off_delay", DEFAULT_STATE_CHANGE_OFF_DELAY),
                ): vol.All(vol.Coerce(int), vol.Range(min=60, max=1800)),
                vol.Required(
                    "ampere_change_delay",
                    default=_eff("ampere_change_delay", DEFAULT_AMPERE_CHANGE_DELAY),
                ): vol.All(vol.Coerce(int), vol.Range(min=30, max=600)),
                vol.Required(
                    "ampere_deadband",
                    default=_eff("ampere_deadband", DEFAULT_AMPERE_DEADBAND),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.05, max=2)),
                # Lastverteilung bei mehreren Wallboxen (siehe coordinator.py,
                # Abschnitt "Lastverteilung"): Priorität 1 = höchste; das
                # Globallimit gilt über alle Boxen zusammen (kleinster
                # konfigurierter Wert aller Einträge zählt, 0 = aus).
                vol.Required(
                    "charge_priority",
                    default=opts.get("charge_priority", 1),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=10)),
                vol.Required(
                    "fleet_max_watts",
                    default=opts.get("fleet_max_watts", 0),
                ): vol.All(vol.Coerce(int), vol.Range(min=0, max=50000)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
