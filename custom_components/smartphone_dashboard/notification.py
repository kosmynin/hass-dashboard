"""Local notification evaluation and serialized delivery."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import fnmatch
import hashlib
import json
import logging
import math
import re
import time
from typing import Any
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, HomeAssistant, State, callback
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util
from .config_manager import ConfigManager
from .const import SIGNAL_ALERTS_UPDATED
from .doorbell import doorbell_camera, doorbell_payload, is_doorbell_press
from .notification_core import (
    aggregate_alert_message,
    alert_content_digest,
    alert_is_urgent,
    alert_live_activity_tag,
    alert_set_digest,
    appliance_activity_presentation,
    appliance_kind,
    appliance_live_activity_tag,
    appliance_phase,
    appliance_progress_percent,
    appliance_status_score,
    area_entity_label,
    dashboard_popup_url,
    dashboard_entity_enabled,
    is_battery_level_sensor,
    live_activity_entries,
    live_activity_critical_text,
    live_activity_presentation,
    live_activity_relevance,
    live_activity_title,
    media_activity_presentation,
    media_dashboard_url,
    media_live_activity_tag,
    mobile_clear_data,
    mobile_appliance_activity_data,
    mobile_live_activity_data,
    mobile_live_clear_data,
    mobile_media_activity_data,
    notification_recipient_token,
    normalized_alerts,
    parcel_alert,
    parcel_content_label,
    parcel_sort_key,
    parse_mobile_action,
    same_appliance_device,
    ups_alert_conditions,
    valid_nina_glob,
    waste_collection_details,
)

DEFAULTS = {"battery": 6, "contact": 15, "co2": 1000, "frost": 4, "waste_days": 1, "nina": "binary_sensor.nina_warning_*"}
NOTIFICATION_TITLE = "Homeassistant"
PERSISTENT_NOTIFICATION_ID = "smartphone_dashboard_alerts"
DIGEST_PREFIX = "digest:"
CLEAR_DIGEST = "clear"
MOBILE_ACTION_EVENT = "mobile_app_notification_action"
LIVE_ACTIVITY_RENEW_AFTER = 7 * 60 * 60
LIVE_ACTIVITY_CONTENT_UPDATE_INTERVAL = 30 * 60
LIVE_ACTIVITY_PAYLOAD_VERSION = "11"
MOBILE_PUSH_DUPLICATE_INTERVAL = 10 * 60
MOBILE_PUSH_HOURLY_LIMIT = 40
MOBILE_PUSH_DAILY_LIMIT = 120
DOORBELL_ALIAS_WINDOW = timedelta(seconds=3)
SNOOZE_SECONDS = 30 * 60
_LOGGER = logging.getLogger(__name__)
TEST_ACTIVITY_TAGS = (
    "smartphone_dashboard_test_battery",
    "smartphone_dashboard_test_contact",
    "smartphone_dashboard_test_co2",
    "smartphone_dashboard_test_waste_yellow",
    "smartphone_dashboard_test_waste_paper",
    "smartphone_dashboard_test_waste_bio",
    "smartphone_dashboard_test_waste_residual",
    "smartphone_dashboard_test_ups",
    "smartphone_dashboard_test_frost",
    "smartphone_dashboard_test_nina",
    "smartphone_dashboard_test_parcel_registered",
    "smartphone_dashboard_test_parcel_transit",
    "smartphone_dashboard_test_parcel_delivery",
    "smartphone_dashboard_test_parcel_pickup",
    "smartphone_dashboard_test_parcel_problem",
    "smartphone_dashboard_test_media",
    "smartphone_dashboard_test_dishwasher",
    "smartphone_dashboard_test_washer",
    "smartphone_dashboard_test_dryer",
    "smartphone_dashboard_test_oven",
)
LEGACY_TO_CONFIG = {
    "input_boolean.smartphone_meldung_batterien": "notification_batteries", "input_boolean.smartphone_meldung_kontakte": "notification_contacts",
    "input_boolean.smartphone_meldung_co2": "notification_co2", "input_boolean.smartphone_meldung_abfall": "notification_waste",
    "input_boolean.smartphone_meldung_usv": "notification_ups", "input_boolean.smartphone_meldung_frost": "notification_frost",
    "input_boolean.smartphone_meldung_nina": "notification_nina", "input_number.smartphone_batterie_grenzwert": "battery_threshold",
    "input_number.smartphone_kontakt_minuten": "contact_minutes", "input_number.smartphone_co2_grenzwert": "co2_threshold",
    "input_number.smartphone_frost_grenzwert": "frost_threshold", "input_text.smartphone_benachrichtigung_empfaenger": "notification_recipients",
    "input_text.smartphone_batterie_ausnahmen": "battery_exclusions", "input_text.smartphone_frost_sensor": "frost_entity",
    "input_text.smartphone_abfall_sensoren": "waste_entities", "input_text.smartphone_usv_sensoren": "ups_entities",
    "input_text.smartphone_nina_muster": "nina_entities",
}

@dataclass
class _ApplianceSource:
    device: Any
    kind: str
    area_id: str | None
    states: list[tuple[Any, str]]
    washdata: dict[str, Any]


class NotificationCoordinator:
    def __init__(self, hass: HomeAssistant, manager: ConfigManager, entry: ConfigEntry) -> None:
        self.hass, self.manager, self.entry = hass, manager, entry
        self._queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        self._worker: asyncio.Task | None = None
        self._migration_task: asyncio.Task | None = None
        self._unsub = None
        self._unsub_action = None
        self._retry_after = {}
        self._retry_count = {}
        self._persistent_message: str | None = None
        self._pending_actions: list[dict[str, str]] = []
        self._mobile_send_times: dict[str, list[float]] = {}
        self._mobile_payload_sent_at: dict[tuple[str, str], float] = {}
        self._mobile_send_locks: dict[str, asyncio.Lock] = {}
        self._last_doorbell_press: dict[str, tuple[str, datetime]] = {}
        self._appliance_remaining_baselines: dict[str, float] = {}
        self._test_design_sent_at: dict[str, float] = {}
        self.alerts: list[dict[str, object]] | None = None

    async def async_start(self) -> None:
        if self._worker: return
        self._unsub = self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed)
        self._unsub_action = self.hass.bus.async_listen(
            MOBILE_ACTION_EVENT, self._notification_action
        )
        self._worker = self.entry.async_create_background_task(
            self.hass, self._run(), "smartphone_dashboard_notifications"
        )
        self._migration_task = self.entry.async_create_background_task(
            self.hass, self._import_with_retry(), "smartphone_dashboard_legacy_import"
        )
        self._enqueue()

    async def async_stop(self) -> None:
        if self._unsub: self._unsub(); self._unsub = None
        if self._unsub_action: self._unsub_action(); self._unsub_action = None
        if self._worker:
            self._worker.cancel()
            try: await self._worker
            except asyncio.CancelledError: pass
            self._worker = None
        if self._migration_task:
            self._migration_task.cancel()
            try: await self._migration_task
            except asyncio.CancelledError: pass
            except Exception: _LOGGER.exception("Fehler der Legacy-Migration beim Beenden verarbeitet")
            self._migration_task = None
        self._publish_alerts(None)

    @callback
    def _publish_alerts(self, alerts: list[dict[str, object]] | None) -> None:
        if self.alerts != alerts:
            self.alerts = alerts
            async_dispatcher_send(self.hass, SIGNAL_ALERTS_UPDATED, alerts)

    async def _import_with_retry(self) -> None:
        attempt = 0
        while True:
            try:
                migration = await self.manager.async_import_legacy_helpers()
                if migration.get("seeded"): return
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Legacy-Migration fehlgeschlagen (Versuch %s)", attempt + 1)
            attempt += 1
            await asyncio.sleep(min(300, 5 * attempt))

    @callback
    def _state_changed(self, event: Event) -> None:
        entity_id = event.data.get("entity_id", "")
        if (
            entity_id.startswith("binary_sensor.") and self.hass.state is CoreState.running
            and is_doorbell_press(event.data.get("old_state"), event.data.get("new_state"))
        ):
            self._handle_doorbell_press(entity_id, event.data["new_state"].last_changed)
        if entity_id.startswith((
            "sensor.", "binary_sensor.", "media_player.", "switch.",
            "select.", "number.", "datetime.", "climate.", "input_",
        )):
            self._enqueue()

    @callback
    def _handle_doorbell_press(self, entity_id: str, pressed_at: datetime) -> None:
        strategy = self.manager.data.get("dashboards", {}).get("default", {}).get("config", {})
        if strategy.get("notification_doorbell") is not True:
            return
        registry = er.async_get(self.hass)
        visitor = registry.async_get(entity_id)
        if not visitor or visitor.platform != "reolink" or visitor.translation_key != "visitor":
            return
        selected = strategy.get("doorbell_recipients", "").strip()
        targets = selected.split(",") if selected else self._recipients()
        recipients = list(dict.fromkeys(
            target.strip() for target in targets
            if re.fullmatch(r"notify\.mobile_app_[a-z0-9_]+", target.strip())
        ))
        if not recipients:
            return
        camera_entries = ()
        device = None
        if visitor.device_id:
            previous = self._last_doorbell_press.get(visitor.device_id)
            # A direct and an NVR entry can report the same physical button.
            if previous and previous[0] != entity_id and abs(pressed_at - previous[1]) <= DOORBELL_ALIAS_WINDOW:
                return
            self._last_doorbell_press[visitor.device_id] = (entity_id, pressed_at)
            device = dr.async_get(self.hass).async_get(visitor.device_id)
            camera_entries = er.async_entries_for_device(registry, visitor.device_id)
        camera_id = doorbell_camera(
            camera_entries, self.hass.states.get, strategy.get("doorbell_camera", "")
        )
        name = (device.name_by_user or device.name) if device else ""
        payload = doorbell_payload(entity_id, name, camera_id)
        press_key = f"doorbell:{entity_id}:{pressed_at.isoformat()}"
        self.entry.async_create_background_task(
            self.hass, self._ring_phones(recipients, payload, press_key),
            "smartphone_dashboard_doorbell",
        )

    async def _ring_phones(
        self, recipients: list[str], payload: dict[str, Any], press_key: str
    ) -> None:
        async def ring(recipient: str) -> None:
            try:
                await self._async_notify(
                    recipient, recipient.removeprefix("notify."), payload, event_key=press_key
                )
            except Exception as err:
                _LOGGER.warning("Türklingel konnte %s nicht benachrichtigen: %s", recipient, err)

        await asyncio.gather(*(ring(recipient) for recipient in recipients))

    @callback
    def _enqueue(self) -> None:
        if self._queue.empty(): self._queue.put_nowait(None)

    @callback
    def queue_refresh(self) -> None:
        """Re-evaluate activities immediately after backend settings change."""
        self._enqueue()

    def _recipients(self) -> list[str]:
        return [
            item
            for item in dict.fromkeys(
                value.strip()
                for value in self._state(
                    "input_text.smartphone_benachrichtigung_empfaenger"
                ).split(",")
            )
            if item.startswith("notify.") and item != "notify.persistent_notification"
        ]

    async def _async_notify(
        self, recipient: str, service: str, payload: dict[str, Any], *, event_key: str | None = None
    ) -> bool:
        """Send once through a local circuit breaker before Companion limits apply."""
        if not recipient.startswith("notify.mobile_app_"):
            await self.hass.services.async_call(
                "notify", service, payload, blocking=True
            )
            return True
        # A doorbell press, a test and the periodic worker can target the same phone.
        async with self._mobile_send_locks.setdefault(recipient, asyncio.Lock()):
            return await self._async_mobile_notify(recipient, service, payload, event_key)

    async def _async_mobile_notify(
        self, recipient: str, service: str, payload: dict[str, Any], event_key: str | None
    ) -> bool:
        now = time.monotonic()
        signature = event_key or hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
        ).hexdigest()
        signature_key = (recipient, signature)
        last_sent = self._mobile_payload_sent_at.get(signature_key, 0)
        if last_sent and now - last_sent < MOBILE_PUSH_DUPLICATE_INTERVAL:
            return False
        history = [
            sent_at for sent_at in self._mobile_send_times.get(recipient, [])
            if now - sent_at < 24 * 60 * 60
        ]
        recent_hour = sum(now - sent_at < 60 * 60 for sent_at in history)
        if recent_hour >= MOBILE_PUSH_HOURLY_LIMIT or len(history) >= MOBILE_PUSH_DAILY_LIMIT:
            raise RuntimeError(
                "Lokaler Push-Schutz aktiv: zu viele Companion-Aktualisierungen"
            )
        await self.hass.services.async_call(
            "notify", service, payload, blocking=True
        )
        history.append(now)
        self._mobile_send_times[recipient] = history
        self._mobile_payload_sent_at[signature_key] = now
        self._mobile_payload_sent_at = {
            key: sent_at for key, sent_at in self._mobile_payload_sent_at.items()
            if now - sent_at < MOBILE_PUSH_DUPLICATE_INTERVAL
        }
        return True

    def _test_alert_designs(self, group: str) -> list[tuple[str, dict[str, object]]]:
        """Return deterministic samples for visually checking every alert design."""
        designs: list[tuple[str, dict[str, object]]] = []
        if group in ("all", "messages"):
            waste_date = (dt_util.now() + timedelta(days=1)).strftime("%d.%m.")
            designs.extend((
                ("battery", {"fingerprint": "battery:test", "message": "🔋 Flur · Bewegungsmelder: 5%"}),
                ("contact", {"fingerprint": "contact:test", "message": "🚪 Küche · Fenster seit 18 Minuten offen"}),
                ("co2", {"fingerprint": "co2:test", "message": "💨 Wohnzimmer · Kohlendioxid: 1.180 ppm"}),
                ("waste_yellow", {"fingerprint": "waste:test-yellow", "message": f"🗑️ Gelbe Tonne: morgen · {waste_date}"}),
                ("waste_paper", {"fingerprint": "waste:test-paper", "message": f"🗑️ Papier: morgen · {waste_date}"}),
                ("waste_bio", {"fingerprint": "waste:test-bio", "message": f"🗑️ Biomüll: morgen · {waste_date}"}),
                ("waste_residual", {"fingerprint": "waste:test-residual", "message": f"🗑️ Restmüll: morgen · {waste_date}"}),
                ("ups", {"fingerprint": "ups:test", "message": "🔌 USV läuft auf Batterie"}),
                ("frost", {"fingerprint": "frost:test", "message": "❄️ Außen · Temperatur: −2 °C"}),
                ("nina", {"fingerprint": "nina:test", "message": "⚠️ Amtliche Warnung vor starkem Gewitter"}),
            ))
        if group in ("all", "parcels"):
            now = dt_util.now()
            planned_from = (now + timedelta(days=1)).replace(
                hour=14, minute=0, second=0, microsecond=0
            )
            planned_to = planned_from.replace(hour=16)
            parcel_samples = (
                ("parcel_transit", "in_transit", "Technikshop"),
                ("parcel_delivery", "out_for_delivery", "Versandhaus"),
                ("parcel_pickup", "at_pickup_point", "Abholung"),
                ("parcel_problem", "problem", "Mustershop"),
            )
            for slug, status, sender in parcel_samples:
                alert = parcel_alert({
                    "carrier": "Paketdienst",
                    "barcode": f"test-{status}",
                    "sender": sender,
                    "status": status,
                    "delivered": False,
                    "pickup_point": "Paketshop Musterstraße" if status == "at_pickup_point" else "",
                    "planned_from": planned_from.isoformat(),
                    "planned_to": planned_to.isoformat(),
                }, now)
                if alert is not None:
                    designs.append((slug, alert))
        return designs

    def _test_recipients(self, recipient: str = "") -> list[str]:
        candidates = [recipient] if recipient else self._recipients()
        return [
            item for item in dict.fromkeys(candidates)
            if item.startswith("notify.mobile_app_")
        ]

    async def async_send_test_designs(
        self, recipient: str = "", group: str = "all"
    ) -> int:
        """Send real Companion Live Activities for visual verification."""
        recipients = self._test_recipients(recipient)
        if not recipients:
            raise ValueError("Kein Mobile-App-Benachrichtigungsdienst konfiguriert")
        sent = 0
        for target in recipients:
            now = time.monotonic()
            if now - self._test_design_sent_at.get(target, 0) < 120:
                raise ValueError(
                    "Designvorschau wurde gerade gesendet. Bitte zwei Minuten warten."
                )
            self._test_design_sent_at[target] = now
            service = target.removeprefix("notify.")
            for slug, alert in self._test_alert_designs(group):
                presentation = live_activity_presentation(alert)
                await self._async_notify(
                    target,
                    service,
                    {
                        "title": live_activity_title(alert),
                        "message": presentation["message"],
                        "data": mobile_live_activity_data(
                            [alert],
                            tag=f"smartphone_dashboard_test_{slug}",
                            silent=True,
                            recipient=target,
                            relevance_score=0.2,
                        ),
                    },
                )
                sent += 1
            if group in ("all", "media"):
                media_entry = {
                    "title": "Wohnzimmer",
                    "message": "Beispieltitel · Beispielinterpret",
                    "icon": "mdi:music",
                    "color": "#5E5CE6",
                    "url": media_dashboard_url("media_player.test"),
                }
                await self._async_notify(
                    target,
                    service,
                    {
                        "title": "Wohnzimmer",
                        "message": media_entry["message"],
                        "data": mobile_media_activity_data(
                            media_entry,
                            tag="smartphone_dashboard_test_media",
                            silent=True,
                        ),
                    },
                )
                sent += 1
            if group in ("all", "appliances"):
                samples = (
                    ("dishwasher", "Spülmaschine", "Eco 50 °C", 62, 48),
                    ("washer", "Waschmaschine", "Pflegeleicht", 35, 72),
                    ("dryer", "Trockner", "Schranktrocken", 78, 24),
                    ("oven", "Backofen", "Heißluft 180 °C", 50, 18),
                )
                for kind, name, program, progress, remaining in samples:
                    entry = appliance_activity_presentation(
                        f"test-{kind}", name, kind, "running",
                        program=program, progress=progress,
                        remaining_minutes=remaining,
                    )
                    await self._async_notify(
                        target,
                        service,
                        {
                            "title": name,
                            "message": entry["message"],
                            "data": mobile_appliance_activity_data(
                                entry,
                                tag=f"smartphone_dashboard_test_{kind}",
                                silent=True,
                            ),
                        },
                    )
                    sent += 1
        return sent

    async def async_clear_test_designs(self, recipient: str = "") -> int:
        """End all Live Activities created by the design test action."""
        recipients = self._test_recipients(recipient)
        if not recipients:
            raise ValueError("Kein Mobile-App-Benachrichtigungsdienst konfiguriert")
        cleared = 0
        for target in recipients:
            service = target.removeprefix("notify.")
            for tag in TEST_ACTIVITY_TAGS:
                await self._async_notify(
                    target,
                    service,
                    {"message": "clear_notification", "data": mobile_live_clear_data(tag)},
                )
                cleared += 1
        return cleared

    @callback
    def _notification_action(self, event: Event) -> None:
        parsed = parse_mobile_action(event.data.get("action"))
        if not parsed:
            return
        self._pending_actions.append(parsed)
        self._enqueue()

    @callback
    def queue_dashboard_action(self, action: str, recipient_token: str) -> bool:
        """Queue a mute action opened from one recipient's Live Activity."""
        recipient = next(
            (
                candidate
                for candidate in self._recipients()
                if candidate.startswith("notify.mobile_app_")
                and notification_recipient_token(candidate) == recipient_token
            ),
            None,
        )
        if recipient is None or action not in ("snooze", "mute"):
            return False
        digest = alert_set_digest(normalized_alerts(self.evaluate()))
        self._pending_actions.append({
            "kind": action,
            "recipient_token": recipient_token,
            "digest": digest,
        })
        self._enqueue()
        return True

    @staticmethod
    def _next_media_tag(entity_id: str, previous: str = "") -> str:
        generation = 1 if previous.endswith("_0") else 0
        return media_live_activity_tag(entity_id, generation)

    @staticmethod
    def _next_appliance_tag(device_id: str, previous: str = "") -> str:
        generation = 1 if previous.endswith("_0") else 0
        return appliance_live_activity_tag(device_id, generation)

    def _state(self, entity_id: str, default: str = "") -> str:
        dashboards = self.manager.data.get("dashboards", {})
        strategy = dashboards.get("default", {}).get("config", {})
        key = LEGACY_TO_CONFIG.get(entity_id, "")
        seeded_fields = self.manager.data.get("migration", {}).get("seeded_fields", [])
        if (self.manager.data.get("migration", {}).get("seeded") or entity_id in seeded_fields) and key in strategy:
            value = strategy[key]
            return ("on" if value else "off") if isinstance(value, bool) else str(value)
        state = self.hass.states.get(entity_id)
        if state and state.state not in ("unknown", "unavailable"): return state.state
        value = strategy.get(key, default)
        if isinstance(value, bool): return "on" if value else "off"
        return str(value) if value is not None else default

    def _enabled(self, suffix: str) -> bool:
        return self._state(f"input_boolean.smartphone_meldung_{suffix}", "on") == "on"

    def _number(self, entity_id, default, minimum, maximum):
        try: value = float(self._state(entity_id, str(default)))
        except (TypeError, ValueError): value = default
        if not math.isfinite(value): value = default
        return min(maximum, max(minimum, value))

    def _entity_context(self, entity_id: str):
        entity_entry = er.async_get(self.hass).async_get(entity_id)
        device = dr.async_get(self.hass).async_get(entity_entry.device_id) if entity_entry and entity_entry.device_id else None
        area_id = (entity_entry.area_id if entity_entry else None) or (
            dr.async_get_effective_area_id(self.hass, device) if device else None
        )
        return entity_entry, device, area_id

    def _entity_label(self, entity_id: str, attributes: dict[str, Any]) -> str:
        entity_entry, device, area_id = self._entity_context(entity_id)
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        entity_name = (
            (entity_entry.name or entity_entry.original_name) if entity_entry else None
        ) or attributes.get("friendly_name") or entity_id
        device_name = (device.name_by_user or device.name) if device else None
        return area_entity_label(area.name if area else None, entity_name, device_name, entity_id)

    def _dashboard_entity_enabled(self, entity_id: str, *, allow_hidden: bool = False) -> bool:
        """Apply the same registry visibility policy as the dashboard."""
        entity_entry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        return dashboard_entity_enabled(
            entity_entry.disabled_by if entity_entry else None,
            entity_entry.hidden_by if entity_entry else None,
            state.attributes.get("hidden") if state else False,
            allow_hidden=allow_hidden,
        )

    def evaluate(self) -> list[dict[str, object]]:
        alerts: list[dict[str, object]] = []
        co2_by_location: dict[str, tuple[float, State]] = {}
        battery_limit = self._number("input_number.smartphone_batterie_grenzwert", DEFAULTS["battery"], 1, 100)
        battery_exclusions = {x.strip() for x in self._state("input_text.smartphone_batterie_ausnahmen").split(",") if x.strip()}
        contact_minutes = self._number("input_number.smartphone_kontakt_minuten", DEFAULTS["contact"], 1, 1440)
        co2_enabled = self._enabled("co2")
        co2_limit = self._number("input_number.smartphone_co2_grenzwert", DEFAULTS["co2"], 400, 5000)
        now = dt_util.now()
        for state in self.hass.states.async_all():
            entity_id, attrs = state.entity_id, state.attributes
            if self._enabled("batterien") and entity_id.startswith("sensor.") and entity_id not in battery_exclusions and self._dashboard_entity_enabled(entity_id, allow_hidden=True) and is_battery_level_sensor(entity_id, attrs):
                try:
                    value = float(state.state)
                    if value <= battery_limit:
                        title = self._entity_label(entity_id, attrs)
                        alerts.append({
                            "fingerprint": f"battery:{entity_id}", "entity_id": entity_id,
                            "title": title, "detail": f"{value:g}%",
                            "critical": value <= max(1, battery_limit / 2),
                            "message": f"🔋 {title}: {value:g}%",
                        })
                except ValueError: pass
            if self._enabled("kontakte") and self._dashboard_entity_enabled(entity_id) and entity_id.startswith("binary_sensor.") and (attrs.get("device_class") in ("door", "window", "opening") or "contact" in entity_id or "kontakt" in entity_id) and state.state == "on":
                minutes = (now - state.last_changed).total_seconds() / 60
                if minutes >= contact_minutes:
                    title = self._entity_label(entity_id, attrs)
                    alerts.append({
                        "fingerprint": f"contact:{entity_id}", "entity_id": entity_id,
                        "title": title, "detail": f"Seit {minutes:.0f} Minuten offen",
                        "message": f"🚪 {title} ist seit {minutes:.0f} Minuten offen",
                    })
            if (
                co2_enabled and entity_id.startswith("sensor.")
                and (attrs.get("device_class") == "carbon_dioxide"
                     or re.search(r"co2|co₂|kohlendioxid", f"{entity_id} {attrs.get('friendly_name', '')}", re.I))
                and str(attrs.get("unit_of_measurement") or "ppm").casefold() == "ppm"
                and self._dashboard_entity_enabled(entity_id)
            ):
                try:
                    value = float(state.state)
                except ValueError:
                    continue
                if not math.isfinite(value) or value < co2_limit:
                    continue
                entry, _, area_id = self._entity_context(entity_id)
                device_id = entry.device_id if entry else None
                location = f"area:{area_id}" if area_id else f"device:{device_id}" if device_id else entity_id
                previous = co2_by_location.get(location)
                if previous is None or value > previous[0] or (value == previous[0] and entity_id < previous[1].entity_id):
                    co2_by_location[location] = (value, state)
        for location, (value, state) in co2_by_location.items():
            title = self._entity_label(state.entity_id, state.attributes)
            alerts.append({
                "fingerprint": f"co2:{location}", "entity_id": state.entity_id,
                "title": title, "detail": f"{value:g} ppm",
                "message": f"💨 {title}: {value:g} ppm",
            })
        alerts.extend(self._configured_alerts(now))
        alerts.extend(self._parcel_alerts(now))
        return alerts

    def _parcel_alerts(self, now: datetime) -> list[dict[str, object]]:
        """Read the shared ha-parcel-integrations contract without carrier coupling."""
        strategy = self.manager.data.get("dashboards", {}).get("default", {}).get("config", {})
        if strategy.get("notification_parcels", True) is False:
            return []
        sensor_states = [
            state for state in self.hass.states.async_all("sensor")
            if isinstance(state.attributes.get("parcels"), list)
            and state.state not in ("unknown", "unavailable")
            and self._dashboard_entity_enabled(state.entity_id)
        ]
        content_by_barcode: dict[str, tuple[str, str]] = {}
        for state in sensor_states:
            source_parcels = state.attributes["parcels"]
            for parcel in source_parcels:
                if not isinstance(parcel, dict):
                    continue
                barcode = str(parcel.get("barcode") or "").strip()
                content = parcel_content_label(parcel)
                if barcode and content:
                    content_by_barcode.setdefault(barcode, (content, state.entity_id))
        candidates = [
            state for state in sensor_states
            if not re.search(r"(?:^|_)outgoing|delivered", state.entity_id, re.IGNORECASE)
        ]
        incoming = [
            state for state in candidates
            if re.search(r"incoming.*parcel|parcel.*incoming", state.entity_id, re.IGNORECASE)
        ]
        candidates = sorted(incoming or candidates, key=lambda state: state.entity_id)
        ranked_alerts: list[tuple[tuple[int, float, str], dict[str, object]]] = []
        for state in candidates:
            for parcel in state.attributes.get("parcels", []):
                if not isinstance(parcel, dict):
                    continue
                enriched = dict(parcel)
                barcode = str(parcel.get("barcode") or "").strip()
                content_source = None
                if barcode and not parcel_content_label(enriched):
                    content = content_by_barcode.get(barcode)
                    if content:
                        enriched["content_title"], content_source = content
                alert = parcel_alert(enriched, now)
                if alert is None:
                    continue
                alert["entity_id"] = state.entity_id
                if content_source and content_source != state.entity_id:
                    alert["related_entity_id"] = content_source
                ranked_alerts.append((parcel_sort_key(enriched, now), alert))
        if not ranked_alerts:
            return []
        return [min(ranked_alerts, key=lambda item: item[0])[1]]

    def _configured_alerts(self, now: datetime) -> list[dict[str, object]]:
        alerts = []
        strategy = self.manager.data.get("dashboards", {}).get("default", {}).get("config", {})
        try:
            waste_days = int(strategy.get("waste_days", DEFAULTS["waste_days"]))
        except (TypeError, ValueError):
            waste_days = DEFAULTS["waste_days"]
        waste_days = min(30, max(0, waste_days))
        for entity_id in filter(None, map(str.strip, self._state("input_text.smartphone_abfall_sensoren").split(","))):
            state = self.hass.states.get(entity_id)
            if self._enabled("abfall") and state and self._dashboard_entity_enabled(entity_id):
                details = waste_collection_details(state.state, state.attributes, state.attributes.get("friendly_name", entity_id), now.date())
                if isinstance(details["days"], int) and 0 <= details["days"] <= waste_days:
                    fingerprint_date = details["date"] or str(state.state)
                    alerts.append({
                        "fingerprint": f"waste:{entity_id}:{fingerprint_date}", "entity_id": entity_id,
                        "title": details["type"], "detail": f"Nächster Termin: {details['date_label']}",
                        "message": f"🗑️ {details['type']}: {details['date_label']}",
                    })
        for entity_id in filter(None, map(str.strip, self._state("input_text.smartphone_usv_sensoren").split(","))):
            state = self.hass.states.get(entity_id)
            if not (self._enabled("usv") and state and self._dashboard_entity_enabled(entity_id)):
                continue
            label = self._entity_label(entity_id, state.attributes)
            for condition in ups_alert_conditions(
                entity_id,
                state.state,
                state.attributes.get("device_class"),
                state.attributes.get("friendly_name"),
            ):
                alerts.append({
                    "fingerprint": f"ups:{entity_id}:{condition['code']}",
                    "entity_id": entity_id, "title": label, "detail": condition["message"],
                    "message": f"🔌 {label}: {condition['message']}",
                })
        frost_id = self._state("input_text.smartphone_frost_sensor")
        frost = self.hass.states.get(frost_id)
        if self._enabled("frost") and frost and self._dashboard_entity_enabled(frost_id):
            try:
                value = float(frost.state); limit = self._number("input_number.smartphone_frost_grenzwert", DEFAULTS["frost"], -30, 20)
                if value <= limit:
                    title = self._entity_label(frost_id, frost.attributes)
                    alerts.append({
                        "fingerprint": f"frost:{frost_id}", "entity_id": frost_id,
                        "title": title, "detail": f"{value:g} °C",
                        "message": f"❄️ {title}: {value:g} °C",
                    })
            except ValueError: pass
        pattern = self._state("input_text.smartphone_nina_muster", DEFAULTS["nina"])
        if self._enabled("nina") and valid_nina_glob(pattern):
            for state in self.hass.states.async_all("binary_sensor"):
                if state.state == "on" and self._dashboard_entity_enabled(state.entity_id) and fnmatch.fnmatchcase(state.entity_id, pattern):
                    attrs = state.attributes
                    detail = attrs.get("headline") or attrs.get("event") or attrs.get("description") or attrs.get("friendly_name", state.entity_id)
                    severity = attrs.get("severity", "")
                    identifier = attrs.get("identifier", "")
                    fingerprint_source = f"{state.entity_id}:{identifier}:{detail}:{severity}:{attrs.get('onset',attrs.get('start',''))}:{attrs.get('expires',attrs.get('expires_at',''))}"
                    alerts.append({
                        "fingerprint": f"nina:{hashlib.sha256(fingerprint_source.encode()).hexdigest()[:24]}",
                        "entity_id": state.entity_id, "title": str(detail),
                        "detail": str(attrs.get("description") or ""),
                        "instruction": str(attrs.get("instruction") or ""),
                        "message": f"⚠️ {detail}" + (f" ({severity})" if severity else ""),
                    })
        return alerts

    def _active_media_entries(self) -> list[dict[str, str]]:
        """Return visible, configured players that are currently playing."""
        strategy = self.manager.data.get("dashboards", {}).get("default", {}).get("config", {})
        if strategy.get("notification_media", True) is False:
            return []
        feature = strategy.get("features", {}).get("media", {})
        if not isinstance(feature, dict):
            feature = {}
        if feature.get("enabled") is False:
            return []
        media_hash = str(feature.get("hash") or "#medien").strip()
        if not re.fullmatch(r"#[a-zA-Z0-9][a-zA-Z0-9_-]*", media_hash):
            media_hash = "#medien"
        excluded = {
            str(entity_id) for entity_id in feature.get("excluded_entities", [])
            if isinstance(entity_id, str)
        }
        manual = {
            str(entity_id) for entity_id in feature.get("entities", [])
            if isinstance(entity_id, str) and entity_id.startswith("media_player.")
        }
        if feature.get("auto_discover", True) is False:
            candidate_ids = manual
        else:
            candidate_ids = {
                state.entity_id for state in self.hass.states.async_all("media_player")
            } | manual
        candidate_ids = {
            entity_id for entity_id in candidate_ids
            if entity_id not in excluded and self._dashboard_entity_enabled(entity_id)
        }
        playing_ids = {
            entity_id for entity_id in candidate_ids
            if (state := self.hass.states.get(entity_id))
            and state.state in ("playing", "buffering")
        }
        entries: list[dict[str, str]] = []
        for entity_id in sorted(playing_ids):
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            group_members = state.attributes.get("group_members")
            if isinstance(group_members, (list, tuple)):
                visible_group = [
                    str(member) for member in group_members if str(member) in playing_ids
                ]
                if visible_group and entity_id != visible_group[0]:
                    continue
            entry = media_activity_presentation(
                entity_id,
                self._entity_label(entity_id, state.attributes),
                state.attributes,
            )
            entry["url"] = media_dashboard_url(entity_id, media_hash)
            entries.append(entry)
        # One remote in the Dynamic Island is useful; several simultaneous
        # player remotes make the Lock Screen noisy and multiply push traffic.
        return entries[:1]

    @staticmethod
    def _appliance_remaining_minutes(state, descriptor: str, now: datetime) -> int | None:
        """Interpret duration and end-time sensors used by common integrations."""
        value = state.state if hasattr(state, "state") else state
        attributes = state.attributes if hasattr(state, "attributes") else {}
        raw = str(value or "").strip()
        if not raw or raw.casefold() in ("unknown", "unavailable", "none", "null"):
            return None
        device_class = str(attributes.get("device_class") or "").casefold()
        if device_class == "timestamp" or re.search(r"finish|end.?time|fertig", descriptor):
            parsed = dt_util.parse_datetime(raw)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=now.tzinfo)
                return max(0, int(math.ceil((parsed - now).total_seconds() / 60)))
        match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})", raw)
        if match:
            hours = int(match.group(1) or 0)
            return hours * 60 + int(match.group(2)) + (1 if int(match.group(3)) else 0)
        iso_duration = re.fullmatch(
            r"P(?:(\d+(?:\.\d+)?)D)?T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?",
            raw,
            re.IGNORECASE,
        )
        if iso_duration:
            days, hours, minutes, seconds = (
                float(value or 0) for value in iso_duration.groups()
            )
            return max(0, int(math.ceil(days * 1440 + hours * 60 + minutes + seconds / 60)))
        try:
            numeric = float(raw.replace(",", "."))
        except ValueError:
            return None
        unit = str(attributes.get("unit_of_measurement") or "").casefold()
        if unit in ("s", "sec", "second", "seconds", "sek", "sekunden"):
            numeric /= 60
        elif unit in ("ms", "millisecond", "milliseconds"):
            numeric /= 60000
        elif unit in ("h", "hr", "hour", "hours", "std", "stunden"):
            numeric *= 60
        return max(0, int(math.ceil(numeric)))

    def _active_appliance_entries(self) -> list[dict[str, object]]:
        """Discover running appliances and create one entry per physical device."""
        strategy = self.manager.data.get("dashboards", {}).get("default", {}).get("config", {})
        if strategy.get("notification_appliances", True) is False:
            return []
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)
        grouped: dict[str, list[tuple[Any, str]]] = {}
        washdata_devices: dict[str, dict[str, Any]] = {}
        device_ids: dict[str, str] = {}
        child_ids: dict[str, list[str]] = {}
        for state in self.hass.states.async_all():
            if not state.entity_id.startswith(("sensor.", "binary_sensor.", "select.", "input_select.")):
                continue
            entity_entry = entity_registry.async_get(state.entity_id)
            if not entity_entry or not entity_entry.device_id:
                continue
            if not self._dashboard_entity_enabled(state.entity_id, allow_hidden=True):
                continue
            device_id = entity_entry.device_id
            if entity_entry.platform == "ha_washdata":
                washdata_key = entity_entry.translation_key or entity_entry.unique_id.removeprefix(
                    f"{entity_entry.config_entry_id}_"
                )
                washdata_devices.setdefault(device_id, {})[washdata_key] = state
                grouped.setdefault(device_id, [])
                continue
            descriptor = " ".join(filter(None, (
                state.entity_id,
                entity_entry.name,
                entity_entry.original_name,
                str(state.attributes.get("friendly_name") or ""),
            ))).casefold()
            if device_id not in device_ids:
                device = device_registry.async_get(device_id)
                parent_id = getattr(device, "parent_device_id", None)
                device_ids[device_id] = parent_id or device_id
                if parent_id:
                    child_ids.setdefault(parent_id, []).append(device_id)
            grouped.setdefault(device_ids[device_id], []).append((state, descriptor))

        appliance_groups: list[list[_ApplianceSource]] = []
        for device_id, candidates in sorted(grouped.items()):
            device = device_registry.async_get(device_id)
            if device is None:
                continue
            device_name = str(device.name_by_user or device.name or "").strip()
            washdata = washdata_devices.get(device_id, {})
            if washdata:
                cycle = washdata.get("washer_state")
                icon = cycle.attributes.get("icon") if cycle else None
                kind = appliance_kind(icon or device_name)
            else:
                device_descriptor = " ".join(filter(None, (
                    device_name, device.model, device.manufacturer,
                    *(descriptor for _, descriptor in candidates),
                )))
                kind = appliance_kind(device_descriptor)
            if not kind:
                continue
            area_id = dr.async_get_effective_area_id(self.hass, device)
            source = _ApplianceSource(device, kind, area_id, candidates, washdata)
            matches = [
                group for group in appliance_groups
                if group[0].kind == kind and all(
                    same_appliance_device(device, other.device, same_area=area_id == other.area_id)
                    for other in group
                )
            ]
            if len(matches) == 1:
                matches[0].append(source)
            else:
                appliance_groups.append([source])

        now = dt_util.now()
        entries: list[dict[str, object]] = []
        active_device_ids: set[str] = set()
        for group in appliance_groups:
            primary = next((source for source in group if source.washdata), group[0])
            device_id = primary.device.id
            device_name = str(primary.device.name_by_user or primary.device.name or "").strip()
            washdata = primary.washdata
            if washdata:
                status_state = washdata.get("washer_state")
                if status_state is not None:
                    phase = {
                        "running": "active", "ending": "active",
                        "paused": "paused", "user_paused": "paused",
                    }.get(status_state.state)
                else:
                    status_state = washdata.get("running")
                    phase = "active" if status_state and status_state.state == "on" else None
                candidates = [
                    (state, key) for key, state in washdata.items()
                    if key in ("cycle_progress", "time_remaining", "elapsed_time", "total_duration", "washer_program")
                ]
            else:
                candidates = [item for source in group for item in source.states]
                status_candidates: list[tuple[int, Any, str]] = []
                for state, descriptor in candidates:
                    score = appliance_status_score(state.entity_id, descriptor, state.state, state.attributes)
                    if score is not None and (phase := appliance_phase(state.state)):
                        status_candidates.append((score, state, phase))
                if not status_candidates:
                    continue
                _score, status_state, phase = max(status_candidates, key=lambda item: item[0])
            if phase not in ("active", "paused", "error"):
                continue

            progress: float | None = None
            progress_is_percent = False
            remaining: int | None = None
            elapsed: int | None = None
            duration: int | None = None
            program: object = ""
            for key in ("progress", "program_progress", "percentage"):
                if key in status_state.attributes:
                    try:
                        progress = float(status_state.attributes[key])
                    except (TypeError, ValueError):
                        pass
                    if progress is not None:
                        break
            for key in ("remaining_time", "remaining_program_time", "time_remaining"):
                if key in status_state.attributes:
                    remaining = self._appliance_remaining_minutes(
                        status_state.attributes[key], key, now
                    )
                    if remaining is not None:
                        break
            for key in ("elapsed_time", "elapsed_program_time", "time_elapsed"):
                if key in status_state.attributes:
                    elapsed = self._appliance_remaining_minutes(
                        status_state.attributes[key], key, now
                    )
                    if elapsed is not None:
                        break
            for key in ("duration", "program_duration", "total_time", "program_time"):
                if key in status_state.attributes:
                    duration = self._appliance_remaining_minutes(
                        status_state.attributes[key], key, now
                    )
                    if duration is not None:
                        break
            for key in ("current_program", "active_program", "program_name", "program", "current_program_guess"):
                if status_state.attributes.get(key) not in (None, "", "unknown", "unavailable", "off", "starting", "detecting..."):
                    program = status_state.attributes[key]
                    break

            for state, descriptor in candidates:
                if progress is None and re.search(r"progress|fortschritt|percent|percentage", descriptor):
                    try:
                        progress = float(state.state.replace(",", "."))
                        progress_is_percent = state.attributes.get("unit_of_measurement") == "%"
                    except (TypeError, ValueError):
                        pass
                if remaining is None and re.search(r"remaining.*time|time.*remaining|restzeit|program.*remaining|remaining.*program|finish.?time|end.?time", descriptor):
                    remaining = self._appliance_remaining_minutes(state, descriptor, now)
                if elapsed is None and re.search(r"elapsed.*time|time.*elapsed|laufzeit|verstrichen", descriptor):
                    elapsed = self._appliance_remaining_minutes(state, descriptor, now)
                if duration is None and re.search(r"program.*duration|duration|total.*time|gesamtzeit|programmlaufzeit", descriptor) and not re.search(r"remaining|restzeit|elapsed", descriptor):
                    duration = self._appliance_remaining_minutes(state, descriptor, now)
                if not program and re.search(r"washer_program|current.*program|active.*program|selected.*program|program.*name|gew[äa]hltes.*programm|aktuelles.*programm", descriptor) and not re.search(r"progress|state|status", descriptor):
                    if state.state not in ("unknown", "unavailable", "none", "", "off", "starting", "detecting..."):
                        program = state.state

            if remaining is not None and remaining > 0:
                self._appliance_remaining_baselines[device_id] = max(
                    float(remaining),
                    self._appliance_remaining_baselines.get(device_id, 0.0),
                )
            progress = appliance_progress_percent(
                progress,
                is_percent=progress_is_percent,
                remaining_minutes=remaining,
                elapsed_minutes=elapsed,
                duration_minutes=duration,
                observed_total_minutes=self._appliance_remaining_baselines.get(device_id),
            )

            area_id = next((source.area_id for source in group if source.area_id), None)
            popup = f"raum-{area_id}" if area_id else ""
            url = dashboard_popup_url(popup) if popup else "/handy/handy"
            entry = appliance_activity_presentation(
                device_id,
                device_name,
                primary.kind,
                phase,
                program=program,
                progress=progress,
                remaining_minutes=remaining,
                url=url,
            )
            entry["device_aliases"] = sorted(
                {source.device.id for source in group if source is not primary} |
                {child_id for source in group for child_id in child_ids.get(source.device.id, ())}
            )
            entries.append(entry)
            active_device_ids.add(device_id)
        self._appliance_remaining_baselines = {
            device_id: baseline
            for device_id, baseline in self._appliance_remaining_baselines.items()
            if device_id in active_device_ids
        }
        return sorted(entries, key=lambda entry: str(entry["title"]).casefold())[:2]

    async def _sync_persistent_notification(self, alerts: list[dict[str, object]]) -> None:
        message = aggregate_alert_message(alerts, bullet="- ") if alerts else ""
        if message == self._persistent_message:
            return
        if alerts:
            await self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "notification_id": PERSISTENT_NOTIFICATION_ID,
                    "title": NOTIFICATION_TITLE,
                    "message": message,
                },
                blocking=True,
            )
        else:
            await self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": PERSISTENT_NOTIFICATION_ID},
                blocking=True,
            )
        self._persistent_message = message

    async def _sync_media_live_activities(
        self,
        entries: list[dict[str, str]],
        recipients: list[str],
        media_digest_map: dict[str, dict[str, str]],
        media_tag_map: dict[str, dict[str, str]],
        media_started_map: dict[str, dict[str, float]],
        errors: list[str],
        active_retry_keys: set[tuple[str, str]],
        now_epoch: float,
    ) -> None:
        """Reconcile independently updating media-player Live Activities."""
        desired_entries = {entry["entity_id"]: entry for entry in entries}
        all_recipients = set(recipients) | set(media_tag_map)
        for recipient in all_recipients:
            if not recipient.startswith("notify.mobile_app_"):
                media_digest_map.pop(recipient, None)
                media_tag_map.pop(recipient, None)
                media_started_map.pop(recipient, None)
                continue
            service = recipient.removeprefix("notify.")
            desired = desired_entries if recipient in recipients else {}
            digests = media_digest_map.setdefault(recipient, {})
            tags = media_tag_map.setdefault(recipient, {})
            started = media_started_map.setdefault(recipient, {})

            for entity_id in set(tags) - set(desired):
                tag = tags[entity_id]
                clear_key = (recipient, f"media-clear:{tag}")
                active_retry_keys.add(clear_key)
                if self._retry_after.get(clear_key, 0) > time.monotonic():
                    continue
                try:
                    await self._async_notify(
                        recipient, service,
                        {"message": "clear_notification", "data": mobile_live_clear_data(tag)},
                    )
                    tags.pop(entity_id, None)
                    digests.pop(entity_id, None)
                    started.pop(entity_id, None)
                    self._retry_after.pop(clear_key, None)
                    self._retry_count.pop(clear_key, None)
                except Exception as err:
                    count = min(6, self._retry_count.get(clear_key, 0) + 1)
                    self._retry_count[clear_key] = count
                    self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                    errors.append(f"{recipient}: Medien-Live-Activity entfernen: {err}")

            for entity_id, entry in desired.items():
                tag = tags.get(entity_id) or media_live_activity_tag(entity_id)
                started_at = started.get(entity_id, 0)
                renewal_due = started_at > 0 and now_epoch - started_at >= LIVE_ACTIVITY_RENEW_AFTER
                if renewal_due:
                    clear_key = (recipient, f"media-renew:{tag}")
                    active_retry_keys.add(clear_key)
                    if self._retry_after.get(clear_key, 0) > time.monotonic():
                        continue
                    try:
                        await self._async_notify(
                            recipient, service,
                            {"message": "clear_notification", "data": mobile_live_clear_data(tag)},
                        )
                        tag = self._next_media_tag(entity_id, tag)
                        tags[entity_id] = tag
                        digests.pop(entity_id, None)
                        started.pop(entity_id, None)
                        started_at = 0
                        self._retry_after.pop(clear_key, None)
                        self._retry_count.pop(clear_key, None)
                    except Exception as err:
                        count = min(6, self._retry_count.get(clear_key, 0) + 1)
                        self._retry_count[clear_key] = count
                        self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                        errors.append(f"{recipient}: Medien-Live-Activity erneuern: {err}")
                        continue
                if digests.get(entity_id) == entry["digest"] and not renewal_due:
                    continue
                live_key = (recipient, f"media:{tag}:{entry['digest']}")
                active_retry_keys.add(live_key)
                if self._retry_after.get(live_key, 0) > time.monotonic():
                    continue
                payload = {
                    "title": entry["title"],
                    "message": entry["message"],
                    "data": mobile_media_activity_data(entry, tag=tag, silent=True),
                }
                try:
                    await self._async_notify(recipient, service, payload)
                    tags[entity_id] = tag
                    digests[entity_id] = entry["digest"]
                    started.setdefault(entity_id, now_epoch)
                    self._retry_after.pop(live_key, None)
                    self._retry_count.pop(live_key, None)
                except Exception as err:
                    count = min(6, self._retry_count.get(live_key, 0) + 1)
                    self._retry_count[live_key] = count
                    self._retry_after[live_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                    errors.append(f"{recipient}: Medien-Live-Activity: {err}")

            if not tags:
                media_tag_map.pop(recipient, None)
            if not digests:
                media_digest_map.pop(recipient, None)
            if not started:
                media_started_map.pop(recipient, None)

    async def _sync_appliance_live_activities(
        self,
        entries: list[dict[str, object]],
        recipients: list[str],
        digest_map: dict[str, dict[str, str]],
        tag_map: dict[str, dict[str, str]],
        started_map: dict[str, dict[str, float]],
        errors: list[str],
        active_retry_keys: set[tuple[str, str]],
        now_epoch: float,
    ) -> None:
        """Reconcile independently updating household-appliance activities."""
        desired_entries = {str(entry["entity_id"]): entry for entry in entries}
        all_recipients = set(recipients) | set(tag_map)
        for recipient in all_recipients:
            if not recipient.startswith("notify.mobile_app_"):
                digest_map.pop(recipient, None)
                tag_map.pop(recipient, None)
                started_map.pop(recipient, None)
                continue
            service = recipient.removeprefix("notify.")
            desired = desired_entries if recipient in recipients else {}
            digests = digest_map.setdefault(recipient, {})
            tags = tag_map.setdefault(recipient, {})
            started = started_map.setdefault(recipient, {})

            # Keep an existing activity when a child or duplicate registry entry
            # becomes part of the physical device group.
            for device_id, entry in desired.items():
                if device_id in tags:
                    continue
                alias = next((item for item in entry.get("device_aliases", []) if item in tags), None)
                if alias is not None:
                    tags[device_id] = tags.pop(alias)
                    digests.pop(alias, None)
                    started[device_id] = started.pop(alias, now_epoch)

            for device_id in set(tags) - set(desired):
                tag = tags[device_id]
                clear_key = (recipient, f"appliance-clear:{tag}")
                active_retry_keys.add(clear_key)
                if self._retry_after.get(clear_key, 0) > time.monotonic():
                    continue
                try:
                    await self._async_notify(
                        recipient, service,
                        {"message": "clear_notification", "data": mobile_live_clear_data(tag)},
                    )
                    tags.pop(device_id, None)
                    digests.pop(device_id, None)
                    started.pop(device_id, None)
                    self._retry_after.pop(clear_key, None)
                    self._retry_count.pop(clear_key, None)
                except Exception as err:
                    count = min(6, self._retry_count.get(clear_key, 0) + 1)
                    self._retry_count[clear_key] = count
                    self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                    errors.append(f"{recipient}: Geräte-Live-Activity entfernen: {err}")

            for device_id, entry in desired.items():
                tag = tags.get(device_id) or appliance_live_activity_tag(device_id)
                started_at = started.get(device_id, 0)
                renewal_due = started_at > 0 and now_epoch - started_at >= LIVE_ACTIVITY_RENEW_AFTER
                if renewal_due:
                    clear_key = (recipient, f"appliance-renew:{tag}")
                    active_retry_keys.add(clear_key)
                    if self._retry_after.get(clear_key, 0) > time.monotonic():
                        continue
                    try:
                        await self._async_notify(
                            recipient, service,
                            {"message": "clear_notification", "data": mobile_live_clear_data(tag)},
                        )
                        tag = self._next_appliance_tag(device_id, tag)
                        tags[device_id] = tag
                        digests.pop(device_id, None)
                        started.pop(device_id, None)
                        started_at = 0
                        self._retry_after.pop(clear_key, None)
                        self._retry_count.pop(clear_key, None)
                    except Exception as err:
                        count = min(6, self._retry_count.get(clear_key, 0) + 1)
                        self._retry_count[clear_key] = count
                        self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                        errors.append(f"{recipient}: Geräte-Live-Activity erneuern: {err}")
                        continue
                if digests.get(device_id) == entry["digest"] and not renewal_due:
                    continue
                live_key = (recipient, f"appliance:{tag}:{entry['digest']}")
                active_retry_keys.add(live_key)
                if self._retry_after.get(live_key, 0) > time.monotonic():
                    continue
                payload = {
                    "title": entry["title"],
                    "message": entry["message"],
                    "data": mobile_appliance_activity_data(entry, tag=tag, silent=True),
                }
                try:
                    await self._async_notify(recipient, service, payload)
                    tags[device_id] = tag
                    digests[device_id] = str(entry["digest"])
                    started.setdefault(device_id, now_epoch)
                    self._retry_after.pop(live_key, None)
                    self._retry_count.pop(live_key, None)
                except Exception as err:
                    count = min(6, self._retry_count.get(live_key, 0) + 1)
                    self._retry_count[live_key] = count
                    self._retry_after[live_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                    errors.append(f"{recipient}: Geräte-Live-Activity: {err}")

            if not tags:
                tag_map.pop(recipient, None)
            if not digests:
                digest_map.pop(recipient, None)
            if not started:
                started_map.pop(recipient, None)

    async def _run(self) -> None:
        while True:
            try: await asyncio.wait_for(self._queue.get(), timeout=60)
            except asyncio.TimeoutError: pass
            await asyncio.sleep(0.5)
            try:
                try:
                    alerts = normalized_alerts(self.evaluate())
                except Exception:
                    self._publish_alerts(None)
                    raise
                self._publish_alerts(alerts)
                media_entries = self._active_media_entries()
                appliance_entries = self._active_appliance_entries()
                fingerprints = [alert["fingerprint"] for alert in alerts]
                digest = alert_set_digest(alerts)
                digest_token = f"{DIGEST_PREFIX}{digest}" if digest else ""
                recipients = self._recipients()
                notification_state = self.manager.data.get("notifications", {})
                stored_deliveries = notification_state.get("delivered_by_recipient", {})
                delivered_map = {
                    key: list(value)
                    for key, value in stored_deliveries.items()
                    if key in recipients and isinstance(value, list)
                }
                live_digest_map = {
                    key: str(value)
                    for key, value in notification_state.get(
                        "live_digest_by_recipient", {}
                    ).items()
                    if isinstance(key, str) and isinstance(value, str)
                }
                live_tag_map: dict[str, list[str]] = {}
                for key, value in notification_state.get(
                    "live_tag_by_recipient", {}
                ).items():
                    if not isinstance(key, str):
                        continue
                    if isinstance(value, str):
                        # Migrate the single activity used before payload v3.
                        live_tag_map[key] = [value]
                    elif isinstance(value, list):
                        tags = [tag for tag in value if isinstance(tag, str) and tag]
                        if tags:
                            live_tag_map[key] = tags
                live_started_map = {
                    key: float(value)
                    for key, value in notification_state.get(
                        "live_started_at_by_recipient", {}
                    ).items()
                    if isinstance(key, str) and isinstance(value, (int, float))
                }
                live_updated_map = {
                    key: float(value)
                    for key, value in notification_state.get(
                        "live_updated_at_by_recipient", {}
                    ).items()
                    if isinstance(key, str) and isinstance(value, (int, float))
                }
                alert_fingerprint_map = {
                    key: [item for item in value if isinstance(item, str)]
                    for key, value in notification_state.get(
                        "alert_fingerprints_by_recipient", {}
                    ).items()
                    if isinstance(key, str) and isinstance(value, list)
                }
                media_digest_map = {
                    recipient: {
                        entity_id: str(digest_value)
                        for entity_id, digest_value in values.items()
                        if isinstance(entity_id, str) and isinstance(digest_value, str)
                    }
                    for recipient, values in notification_state.get(
                        "media_digest_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                media_tag_map = {
                    recipient: {
                        entity_id: str(tag)
                        for entity_id, tag in values.items()
                        if isinstance(entity_id, str) and isinstance(tag, str) and tag
                    }
                    for recipient, values in notification_state.get(
                        "media_tag_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                media_started_map = {
                    recipient: {
                        entity_id: float(started_at)
                        for entity_id, started_at in values.items()
                        if isinstance(entity_id, str) and isinstance(started_at, (int, float))
                    }
                    for recipient, values in notification_state.get(
                        "media_started_at_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                appliance_digest_map = {
                    recipient: {
                        device_id: str(digest_value)
                        for device_id, digest_value in values.items()
                        if isinstance(device_id, str) and isinstance(digest_value, str)
                    }
                    for recipient, values in notification_state.get(
                        "appliance_digest_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                appliance_tag_map = {
                    recipient: {
                        device_id: str(tag)
                        for device_id, tag in values.items()
                        if isinstance(device_id, str) and isinstance(tag, str) and tag
                    }
                    for recipient, values in notification_state.get(
                        "appliance_tag_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                appliance_started_map = {
                    recipient: {
                        device_id: float(started_at)
                        for device_id, started_at in values.items()
                        if isinstance(device_id, str) and isinstance(started_at, (int, float))
                    }
                    for recipient, values in notification_state.get(
                        "appliance_started_at_by_recipient", {}
                    ).items()
                    if isinstance(recipient, str) and isinstance(values, dict)
                }
                snooze_until_map = {
                    key: float(value)
                    for key, value in notification_state.get(
                        "snooze_until_by_recipient", {}
                    ).items()
                    if key in recipients and isinstance(value, (int, float))
                }
                muted_digest_map = {
                    key: str(value)
                    for key, value in notification_state.get(
                        "muted_digest_by_recipient", {}
                    ).items()
                    if key in recipients and isinstance(value, str)
                }
                pending_actions, self._pending_actions = self._pending_actions, []
                for action in pending_actions:
                    recipient = next(
                        (
                            candidate
                            for candidate in recipients
                            if notification_recipient_token(candidate)
                            == action["recipient_token"]
                        ),
                        None,
                    )
                    if recipient is None:
                        continue
                    if action["kind"] == "snooze":
                        snooze_until_map[recipient] = time.time() + SNOOZE_SECONDS
                        muted_digest_map.pop(recipient, None)
                    elif action["digest"]:
                        muted_digest_map[recipient] = action["digest"]
                        snooze_until_map.pop(recipient, None)
                errors = []
                try:
                    await self._sync_persistent_notification(alerts)
                except Exception as err:
                    errors.append(f"Persistent Notification: {err}")
                active_retry_keys = set()
                now_epoch = time.time()
                for recipient in recipients:
                    delivered = delivered_map.setdefault(recipient, [])
                    previous_digest = next(
                        (item for item in delivered if item.startswith(DIGEST_PREFIX)), ""
                    )
                    service = recipient.removeprefix("notify.")
                    mobile_app = service.startswith("mobile_app_")
                    snooze_was_present = recipient in snooze_until_map
                    snoozed = snooze_until_map.get(recipient, 0) > now_epoch
                    snooze_expired = snooze_was_present and not snoozed
                    if snooze_expired:
                        snooze_until_map.pop(recipient, None)
                    if muted_digest_map.get(recipient) not in (None, digest):
                        muted_digest_map.pop(recipient, None)
                    muted = bool(digest) and muted_digest_map.get(recipient) == digest
                    if alerts:
                        previous_fingerprints = set(
                            alert_fingerprint_map.get(recipient, [])
                        )
                        if mobile_app and not snoozed and not muted:
                            entries = live_activity_entries(alerts)
                            audible_fingerprint = next(
                                (
                                    entry["fingerprint"]
                                    for entry in entries
                                    if alert_is_urgent(entry)
                                    and entry["fingerprint"] not in previous_fingerprints
                                ),
                                "",
                            )
                            content_digest = alert_content_digest(entries)
                            live_payload_digest = (
                                f"{LIVE_ACTIVITY_PAYLOAD_VERSION}:{alert_set_digest(entries)}:{content_digest}"
                            )
                            previous_live_tags = live_tag_map.get(recipient, [])
                            live_started = live_started_map.get(recipient, 0)
                            live_updated = live_updated_map.get(recipient, 0)
                            previous_live_payload = live_digest_map.get(recipient, "")
                            previous_live_parts = previous_live_payload.split(":", 2)
                            same_payload_version = (
                                len(previous_live_parts) >= 1
                                and previous_live_parts[0]
                                == LIVE_ACTIVITY_PAYLOAD_VERSION
                            )
                            renewal_due = (
                                live_started > 0
                                and now_epoch - live_started >= LIVE_ACTIVITY_RENEW_AFTER
                            )
                            content_changed = (
                                previous_live_payload != live_payload_digest
                            )
                            content_update_due = (
                                live_updated <= 0
                                or now_epoch - live_updated
                                >= LIVE_ACTIVITY_CONTENT_UPDATE_INTERVAL
                            )
                            generation_started = (
                                live_started if live_started and not renewal_due else now_epoch
                            )
                            target_tags = [
                                alert_live_activity_tag(entry, int(generation_started * 1000))
                                for entry in entries
                            ]
                            live_due = (
                                set(previous_live_tags) != set(target_tags)
                                or not same_payload_version
                                or (content_changed and content_update_due)
                            )
                            if live_due:
                                active_tags = set(previous_live_tags)
                                clear_succeeded = True
                                for old_tag in (tag for tag in previous_live_tags if tag not in target_tags):
                                    clear_key = (recipient, f"replace-live:{old_tag}")
                                    active_retry_keys.add(clear_key)
                                    if self._retry_after.get(clear_key, 0) > time.monotonic():
                                        clear_succeeded = False
                                        continue
                                    try:
                                        await self._async_notify(
                                            recipient, service,
                                            {"message": "clear_notification", "data": mobile_live_clear_data(old_tag)},
                                        )
                                        active_tags.discard(old_tag)
                                        self._retry_after.pop(clear_key, None)
                                        self._retry_count.pop(clear_key, None)
                                    except Exception as err:
                                        clear_succeeded = False
                                        count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                        self._retry_count[clear_key] = count
                                        self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                        errors.append(f"{recipient}: Alte Live Activity entfernen: {err}")

                                if clear_succeeded:
                                    sent_tags: list[str] = []
                                    for index, (entry, live_tag) in enumerate(
                                        zip(entries, target_tags, strict=True), start=1
                                    ):
                                        live_key = (
                                            recipient,
                                            f"live:{live_tag}",
                                        )
                                        active_retry_keys.add(live_key)
                                        presentation = live_activity_presentation(entry)
                                        audible = (
                                            entry["fingerprint"]
                                            == audible_fingerprint
                                            and live_tag not in active_tags
                                        )
                                        live_payload = {
                                            "title": live_activity_title(entry),
                                            "message": presentation["message"],
                                            "data": mobile_live_activity_data(
                                                [entry],
                                                tag=live_tag,
                                                silent=not audible,
                                                recipient=recipient,
                                                critical_text=live_activity_critical_text(entry),
                                                relevance_score=live_activity_relevance(entry),
                                            ),
                                        }
                                        if self._retry_after.get(live_key, 0) > time.monotonic():
                                            continue
                                        try:
                                            await self._async_notify(
                                                recipient, service, live_payload
                                            )
                                            active_tags.add(live_tag)
                                            sent_tags.append(live_tag)
                                            self._retry_after.pop(live_key, None)
                                            self._retry_count.pop(live_key, None)
                                        except Exception as err:
                                            count = min(6, self._retry_count.get(live_key, 0) + 1)
                                            self._retry_count[live_key] = count
                                            self._retry_after[live_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                            errors.append(f"{recipient}: Live Activity {index}: {err}")
                                    if entries:
                                        live_started_map[recipient] = generation_started
                                    if len(sent_tags) == len(entries):
                                        live_digest_map[recipient] = live_payload_digest
                                        live_updated_map[recipient] = now_epoch
                                if active_tags:
                                    live_tag_map[recipient] = sorted(active_tags)
                                else:
                                    live_tag_map.pop(recipient, None)
                                    if not entries:
                                        live_started_map.pop(recipient, None)

                        # Remember which situations have already requested
                        # attention, even while the user has temporarily muted
                        # their phone. Reopening the same alert stays quiet.
                        alert_fingerprint_map[recipient] = fingerprints

                        if mobile_app and (snoozed or muted):
                            live_tags = live_tag_map.get(recipient, [])
                            if live_tags:
                                all_cleared = True
                                for live_tag in live_tags:
                                    clear_key = (recipient, f"muted-live:{live_tag}")
                                    active_retry_keys.add(clear_key)
                                    if self._retry_after.get(clear_key, 0) > time.monotonic():
                                        all_cleared = False
                                        continue
                                    try:
                                        await self._async_notify(
                                            recipient, service,
                                            {"message": "clear_notification", "data": mobile_live_clear_data(live_tag)},
                                        )
                                        self._retry_after.pop(clear_key, None)
                                        self._retry_count.pop(clear_key, None)
                                    except Exception as err:
                                        all_cleared = False
                                        count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                        self._retry_count[clear_key] = count
                                        self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                        errors.append(f"{recipient}: Live Activity stummschalten: {err}")
                                if all_cleared:
                                    live_digest_map.pop(recipient, None)
                                    live_tag_map.pop(recipient, None)
                                    live_started_map.pop(recipient, None)
                                    live_updated_map.pop(recipient, None)

                        if mobile_app:
                            if delivered:
                                clear_key = (recipient, "retire-standard")
                                active_retry_keys.add(clear_key)
                                if self._retry_after.get(clear_key, 0) <= time.monotonic():
                                    try:
                                        await self._async_notify(
                                            recipient, service,
                                            {"message": "clear_notification", "data": mobile_clear_data()},
                                        )
                                        delivered_map[recipient] = []
                                        self._retry_after.pop(clear_key, None)
                                        self._retry_count.pop(clear_key, None)
                                    except Exception as err:
                                        count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                        self._retry_count[clear_key] = count
                                        self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                        errors.append(f"{recipient}: Alte Mitteilung entfernen: {err}")
                            continue

                        if previous_digest != digest_token:
                            retry_key = (recipient, digest_token)
                            active_retry_keys.add(retry_key)
                            if self._retry_after.get(retry_key, 0) > time.monotonic():
                                errors.append(f"{recipient}: Zustellung wartet auf erneuten Versuch")
                            else:
                                payload: dict[str, Any] = {
                                    "title": NOTIFICATION_TITLE,
                                    "message": aggregate_alert_message(
                                        alerts, max_characters=1800
                                    ),
                                }
                                try:
                                    await self._async_notify(recipient, service, payload)
                                    delivered_map[recipient] = [digest_token, *fingerprints]
                                    self._retry_after.pop(retry_key, None)
                                    self._retry_count.pop(retry_key, None)
                                except Exception as err:
                                    count = min(6, self._retry_count.get(retry_key, 0) + 1)
                                    self._retry_count[retry_key] = count
                                    self._retry_after[retry_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                    errors.append(f"{recipient}: {err}")
                    else:
                        alert_fingerprint_map.pop(recipient, None)
                        snooze_until_map.pop(recipient, None)
                        muted_digest_map.pop(recipient, None)
                        if not mobile_app:
                            delivered_map[recipient] = []
                            live_digest_map.pop(recipient, None)
                            live_tag_map.pop(recipient, None)
                            live_started_map.pop(recipient, None)
                            live_updated_map.pop(recipient, None)
                            continue
                        if delivered:
                            clear_key = (recipient, CLEAR_DIGEST)
                            active_retry_keys.add(clear_key)
                            if self._retry_after.get(clear_key, 0) <= time.monotonic():
                                try:
                                    await self._async_notify(
                                        recipient, service,
                                        {"message": "clear_notification", "data": mobile_clear_data()},
                                    )
                                    delivered_map[recipient] = []
                                    self._retry_after.pop(clear_key, None)
                                    self._retry_count.pop(clear_key, None)
                                except Exception as err:
                                    count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                    self._retry_count[clear_key] = count
                                    self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                    errors.append(f"{recipient}: Entfernen: {err}")
                        live_tags = live_tag_map.get(recipient, [])
                        if live_tags:
                            all_cleared = True
                            for live_tag in live_tags:
                                live_clear_key = (recipient, f"live-clear:{live_tag}")
                                active_retry_keys.add(live_clear_key)
                                if self._retry_after.get(live_clear_key, 0) > time.monotonic():
                                    all_cleared = False
                                    continue
                                try:
                                    await self._async_notify(
                                        recipient, service,
                                        {"message": "clear_notification", "data": mobile_live_clear_data(live_tag)},
                                    )
                                    self._retry_after.pop(live_clear_key, None)
                                    self._retry_count.pop(live_clear_key, None)
                                except Exception as err:
                                    all_cleared = False
                                    count = min(6, self._retry_count.get(live_clear_key, 0) + 1)
                                    self._retry_count[live_clear_key] = count
                                    self._retry_after[live_clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                    errors.append(f"{recipient}: Live Activity entfernen: {err}")
                            if all_cleared:
                                live_digest_map.pop(recipient, None)
                                live_tag_map.pop(recipient, None)
                                live_started_map.pop(recipient, None)
                                live_updated_map.pop(recipient, None)

                removed_recipients = (
                    set(stored_deliveries)
                    | set(live_tag_map)
                    | set(alert_fingerprint_map)
                ) - set(recipients)
                for recipient in removed_recipients:
                    alert_fingerprint_map.pop(recipient, None)
                    if not recipient.startswith("notify.mobile_app_"):
                        live_digest_map.pop(recipient, None)
                        live_tag_map.pop(recipient, None)
                        live_started_map.pop(recipient, None)
                        live_updated_map.pop(recipient, None)
                        continue
                    service = recipient.removeprefix("notify.")
                    delivered = stored_deliveries.get(recipient, [])
                    if delivered:
                        clear_key = (recipient, "removed-standard")
                        active_retry_keys.add(clear_key)
                        if self._retry_after.get(clear_key, 0) <= time.monotonic():
                            try:
                                await self._async_notify(
                                    recipient, service,
                                    {"message": "clear_notification", "data": mobile_clear_data()},
                                )
                                self._retry_after.pop(clear_key, None)
                                self._retry_count.pop(clear_key, None)
                            except Exception as err:
                                delivered_map[recipient] = list(delivered)
                                count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                self._retry_count[clear_key] = count
                                self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                errors.append(f"{recipient}: Entfernen: {err}")
                    live_tags = live_tag_map.get(recipient, [])
                    if live_tags:
                        all_cleared = True
                        for live_tag in live_tags:
                            clear_key = (recipient, f"removed-live:{live_tag}")
                            active_retry_keys.add(clear_key)
                            if self._retry_after.get(clear_key, 0) > time.monotonic():
                                all_cleared = False
                                continue
                            try:
                                await self._async_notify(
                                    recipient, service,
                                    {"message": "clear_notification", "data": mobile_live_clear_data(live_tag)},
                                )
                                self._retry_after.pop(clear_key, None)
                                self._retry_count.pop(clear_key, None)
                            except Exception as err:
                                all_cleared = False
                                count = min(6, self._retry_count.get(clear_key, 0) + 1)
                                self._retry_count[clear_key] = count
                                self._retry_after[clear_key] = time.monotonic() + min(3600, 30 * (2 ** (count - 1)))
                                errors.append(f"{recipient}: Live Activity entfernen: {err}")
                        if all_cleared:
                            live_digest_map.pop(recipient, None)
                            live_tag_map.pop(recipient, None)
                            live_started_map.pop(recipient, None)
                            live_updated_map.pop(recipient, None)
                await self._sync_media_live_activities(
                    media_entries,
                    recipients,
                    media_digest_map,
                    media_tag_map,
                    media_started_map,
                    errors,
                    active_retry_keys,
                    now_epoch,
                )
                await self._sync_appliance_live_activities(
                    appliance_entries,
                    recipients,
                    appliance_digest_map,
                    appliance_tag_map,
                    appliance_started_map,
                    errors,
                    active_retry_keys,
                    now_epoch,
                )
                self._retry_after = {
                    key: value for key, value in self._retry_after.items()
                    if key in active_retry_keys
                }
                self._retry_count = {
                    key: value for key, value in self._retry_count.items()
                    if key in active_retry_keys
                }
                await self.manager.async_update_notification_status(
                    delivered_map,
                    {
                        "active": not errors,
                        "alerts": len(alerts),
                        "recipients": recipients,
                        "persistent_notification_id": PERSISTENT_NOTIFICATION_ID,
                        "live_activities": sum(len(tags) for tags in live_tag_map.values()),
                        "media_live_activities": sum(len(tags) for tags in media_tag_map.values()),
                        "appliance_live_activities": sum(len(tags) for tags in appliance_tag_map.values()),
                        "errors": errors[-10:],
                    },
                    {
                        "live_digest_by_recipient": live_digest_map,
                        "live_tag_by_recipient": live_tag_map,
                        "live_started_at_by_recipient": live_started_map,
                        "live_updated_at_by_recipient": live_updated_map,
                        "alert_fingerprints_by_recipient": alert_fingerprint_map,
                        "media_digest_by_recipient": media_digest_map,
                        "media_tag_by_recipient": media_tag_map,
                        "media_started_at_by_recipient": media_started_map,
                        "appliance_digest_by_recipient": appliance_digest_map,
                        "appliance_tag_by_recipient": appliance_tag_map,
                        "appliance_started_at_by_recipient": appliance_started_map,
                        "snooze_until_by_recipient": snooze_until_map,
                        "muted_digest_by_recipient": muted_digest_map,
                    },
                )
            except asyncio.CancelledError: raise
            except Exception as err:
                _LOGGER.exception("Notification-Auswertung fehlgeschlagen")
                try: await self.manager.async_update_notification_status(self.manager.data.get("notifications", {}).get("delivered_by_recipient", {}), {"active": False, "alerts": 0, "recipients": [], "errors": [str(err)]})
                except Exception: _LOGGER.exception("Notification-Health konnte nicht gespeichert werden")
