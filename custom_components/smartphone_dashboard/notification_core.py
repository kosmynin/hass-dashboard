"""Pure notification helpers shared by runtime and tests."""
from __future__ import annotations
from collections.abc import Mapping
from datetime import date, datetime
import hashlib
import math
import re
from urllib.parse import quote

MOBILE_NOTIFICATION_TAG = "smartphone_dashboard_alerts"
MOBILE_NOTIFICATION_GROUP = "smartphone_dashboard"
MOBILE_LIVE_ACTIVITY_TAG_PREFIX = "smartphone_dashboard_live"
MOBILE_MEDIA_ACTIVITY_TAG_PREFIX = "smartphone_dashboard_media"
MOBILE_APPLIANCE_ACTIVITY_TAG_PREFIX = "smartphone_dashboard_appliance"
MOBILE_DASHBOARD_PATH = "/handy/handy"
MOBILE_ACTION_PREFIX = "SMARTPHONE_DASHBOARD"
ALERT_POPUP_BY_CATEGORY = {
    "battery": "meldung-batterien",
    "contact": "meldung-kontakte",
    "co2": "meldung-co2",
    "waste": "meldung-abfall",
    "ups": "meldung-usv",
    "frost": "meldung-frost",
    "nina": "meldung-nina",
    "parcel": "meldung-pakete",
}

PARCEL_STATUS_PROGRESS = {
    "registered": 1,
    "in_transit": 2,
    "out_for_delivery": 3,
    "at_pickup_point": 4,
    "returning": 2,
    "problem": 2,
    "unknown": 1,
}

PARCEL_STATUS_CRITICAL_TEXT = {
    "registered": "Erfasst",
    "in_transit": "Unterwegs",
    "out_for_delivery": "Heute",
    "at_pickup_point": "Abholbereit",
    "delivered": "Zugestellt",
    "returning": "Rückweg",
    "problem": "Problem",
    "unknown": "Offen",
}

def parcel_display_label(sender: object, carrier: object = None) -> str:
    """Return a readable parcel label without scraper placeholders."""
    def clean(value: object) -> str:
        text = re.sub(r"\s+", " ", str(value or "").replace("\u200b", " ")).strip()
        placeholder = re.search(
            r"\(\s*(?:not\s+sel(?:ected)?|not\s+set|none|null|unknown|n/?a)\b",
            text,
            re.IGNORECASE,
        )
        if placeholder:
            text = text[:placeholder.start()]
        elif text.count("(") > text.count(")"):
            text = text[:text.rfind("(")]
        text = text.strip(" \t\r\n-–—·,:;()")
        return "" if text.casefold() in {
            "none", "null", "unknown", "unbekannt", "not set", "not selected", "n/a"
        } else text

    clean_sender = clean(sender)
    clean_carrier = clean(carrier)
    return clean_sender or clean_carrier or "Paket"

def parcel_content_label(parcel: Mapping[str, object]) -> str:
    """Return a compact item label, including Amazon's ``raw.items`` field."""
    raw = parcel.get("raw")
    raw_items = raw.get("items") if isinstance(raw, Mapping) else None
    candidates = (
        parcel.get("content_title"),
        parcel.get("contents"),
        parcel.get("items"),
        raw_items,
    )
    items: list[str] = []
    for candidate in candidates:
        values = candidate if isinstance(candidate, (list, tuple)) else [candidate]
        for value in values:
            if isinstance(value, Mapping):
                value = value.get("title") or value.get("name")
            if not isinstance(value, str):
                continue
            text = re.sub(r"\s+", " ", value.replace("\u200b", " ")).strip()
            if text and text.casefold() not in {item.casefold() for item in items}:
                items.append(text)
        if items:
            break
    if not items:
        return ""
    return items[0] if len(items) == 1 else f"{items[0]} + {len(items) - 1} weitere"

UPS_NORMAL_STATES = frozenset((
    "online", "on", "ok", "normal", "ol", "connected", "available", "mains", "line",
))
UPS_IGNORED_STATES = frozenset(("", "unknown", "unavailable", "none"))
UPS_PROBLEM_DEVICE_CLASSES = frozenset(("problem", "safety", "smoke", "tamper", "moisture"))
UPS_HISTORY_DEVICE_CLASSES = frozenset(("date", "timestamp"))
UPS_STATUS_LABELS = {
    "ONBATT": "Batteriebetrieb",
    "LOWBATT": "Batteriestand kritisch",
    "REPLACEBATT": "Batterie ersetzen",
    "NOBATT": "Keine Batterie erkannt",
    "OVERLOAD": "USV überlastet",
    "COMMLOST": "Verbindung zur USV verloren",
    "SHUTTINGDOWN": "USV wird heruntergefahren",
    "SLAVEDOWN": "Untergeordnete USV nicht erreichbar",
    "CAL": "Selbsttest läuft",
    "TRIM": "Eingangsspannung wird abgesenkt",
    "BOOST": "Eingangsspannung wird angehoben",
    "CHARGING": "Batterie wird geladen",
}
UPS_NORMAL_STATUS_FLAGS = frozenset((
    "ONLINE", "ON", "OK", "NORMAL", "OL", "CONNECTED", "AVAILABLE",
    "MAINS", "LINE", "NOALARM", "SLAVE",
))
BATTERY_VOLTAGE_UNITS = frozenset(("v", "mv", "kv"))

def dashboard_entity_enabled(
    disabled_by: object = None,
    hidden_by: object = None,
    state_hidden: object = False,
    *,
    allow_hidden: bool = False,
) -> bool:
    """Apply the common dashboard/notification visibility policy."""
    if disabled_by:
        return False
    return allow_hidden or not hidden_by and state_hidden is not True

def is_battery_level_sensor(entity_id: str, attributes: Mapping[str, object]) -> bool:
    """Identify battery percentages while rejecting battery-voltage sensors."""
    device_class = str(attributes.get("device_class") or "").strip().lower()
    unit = str(attributes.get("unit_of_measurement") or "").strip().lower().replace(" ", "")
    descriptor = " ".join((
        entity_id,
        str(attributes.get("friendly_name") or ""),
        str(attributes.get("name") or ""),
    )).casefold()
    battery_voltage = re.search(
        r"(?:battery|batterie|akku).{0,12}(?:voltage|spannung)|(?:voltage|spannung).{0,12}(?:battery|batterie|akku)",
        descriptor,
    )
    if device_class == "voltage" or unit in BATTERY_VOLTAGE_UNITS or battery_voltage:
        return False
    named_battery = bool(re.search(r"battery|batterie", entity_id, re.IGNORECASE))
    return device_class == "battery" or (named_battery and unit in ("", "%", "percent"))

def normalized_alerts(alerts: list[Mapping[str, object]]) -> list[dict[str, object]]:
    """Return valid alerts once per fingerprint while preserving display order."""
    result: list[dict[str, object]] = []
    seen: set[str] = set()
    for alert in alerts:
        fingerprint = str(alert.get("fingerprint") or "").strip()
        message = str(alert.get("message") or "").strip()
        if not fingerprint or not message or fingerprint in seen:
            continue
        seen.add(fingerprint)
        normalized: dict[str, object] = {
            "fingerprint": fingerprint,
            "message": message,
        }
        for key in (
            "entity_id",
            "related_entity_id",
            "title",
            "detail",
            "instruction",
            "critical",
            "critical_text",
            "progress",
            "progress_max",
            "progress_bar_direction",
        ):
            if key in alert:
                normalized[key] = alert[key]
        result.append(normalized)
    return result

def alert_set_digest(alerts: list[Mapping[str, object]]) -> str:
    """Create a stable signature for the currently active alert set."""
    fingerprints = sorted(alert["fingerprint"] for alert in normalized_alerts(alerts))
    return hashlib.sha256("\0".join(fingerprints).encode()).hexdigest()[:32] if fingerprints else ""

def alert_content_digest(alerts: list[Mapping[str, object]]) -> str:
    """Track displayed values separately from the stable alert identity."""
    normalized = normalized_alerts(alerts)
    content = "\0".join(
        f"{alert['fingerprint']}\n{alert['message']}" for alert in normalized
    )
    return hashlib.sha256(content.encode()).hexdigest()[:32] if content else ""

def alert_category(alert: Mapping[str, object]) -> str:
    """Return the stable category prefix used across dashboard and phone UI."""
    return str(alert.get("fingerprint") or "").partition(":")[0].casefold()

def alert_is_urgent(alert: Mapping[str, object]) -> bool:
    """Only safety and power-failure states may request audible attention."""
    return alert_category(alert) in {"nina", "ups"}

def live_activity_critical_text(alert: Mapping[str, object]) -> str:
    """Create useful compact-island text instead of an unexplained fraction."""
    explicit = str(alert.get("critical_text") or "").strip()
    if explicit:
        return explicit
    message = str(alert.get("message") or "").strip()
    category = alert_category(alert)
    patterns = {
        "battery": r"(-?\d+(?:[.,]\d+)?\s*%)",
        "co2": r"(-?\d[\d. ]*\s*ppm)",
        "contact": r"(\d+\s*(?:Min\.|Minuten|Std\.))",
        "frost": r"(-?\d+(?:[.,]\d+)?\s*°C)",
        "waste": r"\b(heute|morgen|in\s+\d+\s+Tagen)\b",
    }
    match = re.search(patterns.get(category, r"$^"), message, re.IGNORECASE)
    if match:
        value = match.group(1).replace("Minuten", "Min.")
        return value.capitalize() if category == "waste" else value
    return {
        "nina": "Warnung",
        "ups": "Prüfen",
        "parcel": "Paket",
        "summary": "Mehr",
    }.get(category, "Aktiv")

def live_activity_relevance(alert: Mapping[str, object]) -> float:
    """Order concurrent activities by what needs attention now."""
    return {
        "nina": 1.0,
        "ups": 0.95,
        "contact": 0.82,
        "co2": 0.78,
        "frost": 0.70,
        "battery": 0.62,
        "parcel": 0.58,
        "waste": 0.42,
        "summary": 0.35,
    }.get(alert_category(alert), 0.5)

def parcel_alert(
    parcel: Mapping[str, object],
    now: datetime | None = None,
) -> dict[str, object] | None:
    """Turn one canonical parcel-contract entry into a German active alert."""
    status = str(parcel.get("status") or "unknown").strip().casefold()
    if parcel.get("delivered") is True or status == "delivered":
        return None
    carrier = str(parcel.get("carrier") or "Paketdienst").strip()
    barcode = str(parcel.get("barcode") or "").strip()
    sender = str(parcel.get("sender") or "").strip()
    pickup_point = str(parcel.get("pickup_point") or "").strip()
    label = parcel_content_label(parcel) or parcel_display_label(sender, carrier)
    # The Live Activity already presents the normalized state prominently via
    # ``critical_text`` (for example "Erfasst" or "Unterwegs"). Repeating the
    # raw status in the message wastes the limited compact-view space.
    details: list[str] = []
    if status == "at_pickup_point" and pickup_point:
        details.append(pickup_point)

    reference = now or datetime.now().astimezone()
    if reference.tzinfo is None:
        reference = reference.astimezone()
    reference_timezone = reference.tzinfo

    def parse_timestamp(value: object) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=reference_timezone)
            return parsed.astimezone(reference_timezone)
        except (TypeError, ValueError):
            return None

    planned_from = parse_timestamp(parcel.get("planned_from"))
    planned_to = parse_timestamp(parcel.get("planned_to"))
    if planned_from:
        day_delta = (planned_from.date() - reference.date()).days
        day = (
            "heute" if day_delta == 0
            else "morgen" if day_delta == 1
            else planned_from.strftime("%d.%m.")
        )
        if planned_to and planned_to.date() == planned_from.date():
            window = f"{day} {planned_from:%H:%M}–{planned_to:%H:%M}"
        elif planned_from.hour or planned_from.minute:
            window = f"{day} {planned_from:%H:%M}"
        else:
            window = day
        details.append(window)
    identity = barcode or hashlib.sha256(
        "\0".join((carrier, sender, str(parcel.get("planned_from") or ""))).encode()
    ).hexdigest()[:16]
    progress = PARCEL_STATUS_PROGRESS.get(status, PARCEL_STATUS_PROGRESS["unknown"])
    return {
        "fingerprint": f"parcel:{carrier.casefold()}:{identity}",
        "title": "Nächstes Paket",
        "detail": " · ".join(
            [{"registered": "Registriert", "out_for_delivery": "In Zustellung"}.get(
                status, PARCEL_STATUS_CRITICAL_TEXT.get(status, "Status unbekannt")
            ), *details, label]
        ),
        "message": f"📦 {label}" + (f": {' · '.join(details)}" if details else ""),
        "critical_text": PARCEL_STATUS_CRITICAL_TEXT.get(
            status, PARCEL_STATUS_CRITICAL_TEXT["unknown"]
        ),
        "progress": progress,
        "progress_max": 4,
        "progress_bar_direction": "increasing",
    }

def parcel_sort_key(
    parcel: Mapping[str, object],
    now: datetime | None = None,
) -> tuple[int, float, str]:
    """Rank the most relevant/nearest active parcel deterministically."""
    status = str(parcel.get("status") or "unknown").strip().casefold()
    immediate_priority = {
        "at_pickup_point": 0,
        "out_for_delivery": 1,
        "problem": 2,
    }
    if status in immediate_priority:
        group = immediate_priority[status]
    elif parcel.get("planned_from") or parcel.get("planned_to"):
        group = 3
    else:
        group = {
            "in_transit": 4,
            "returning": 5,
            "registered": 6,
            "unknown": 7,
        }.get(status, 7)
    reference = now or datetime.now().astimezone()
    timestamp = float("inf")
    for value in (parcel.get("planned_from"), parcel.get("planned_to")):
        if not value:
            continue
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=reference.tzinfo)
            timestamp = parsed.timestamp()
            break
        except (TypeError, ValueError):
            continue
    identity = "\0".join((
        str(parcel.get("carrier") or ""),
        str(parcel.get("barcode") or ""),
        str(parcel.get("sender") or ""),
    )).casefold()
    return group, timestamp, identity

def aggregate_alert_message(
    alerts: list[Mapping[str, object]],
    bullet: str = "• ",
    max_characters: int | None = None,
) -> str:
    """Format one readable aggregate and optionally limit mobile payload size."""
    message = "\n".join(f"{bullet}{alert['message']}" for alert in normalized_alerts(alerts))
    if not max_characters or len(message) <= max_characters:
        return message
    shortened = message[: max(1, max_characters - 2)].rsplit("\n", 1)[0].rstrip()
    return f"{shortened}\n…" if shortened else "…"

def notification_recipient_token(recipient: str) -> str:
    """Return a short opaque identifier suitable for notification action IDs."""
    return hashlib.sha256(recipient.encode()).hexdigest()[:12]

def mobile_dashboard_url(recipient: str = "") -> str:
    """Open the aggregate alert popup and identify the originating device."""
    return dashboard_popup_url("meldungen", recipient)

def dashboard_popup_url(popup: str, recipient: str = "") -> str:
    """Build a Companion-safe popup link with a query fallback for fragments."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", popup):
        popup = "meldungen"
    parameters = [f"sd_popup={quote(popup, safe='')}"]
    if recipient:
        parameters.append(f"sd_recipient={notification_recipient_token(recipient)}")
    return f"{MOBILE_DASHBOARD_PATH}?{'&'.join(parameters)}#{popup}"

def alert_dashboard_url(alert: Mapping[str, object], recipient: str = "") -> str:
    """Open the detail popup matching one alert category."""
    category = str(alert.get("fingerprint") or "").partition(":")[0].casefold()
    return dashboard_popup_url(ALERT_POPUP_BY_CATEGORY.get(category, "meldungen"), recipient)

def mobile_action_ids(recipient: str, digest: str) -> dict[str, str]:
    """Build recipient- and alert-set-specific actionable notification IDs."""
    token = notification_recipient_token(recipient)
    safe_digest = re.sub(r"[^a-f0-9]", "", digest.casefold())[:32] or "none"
    return {
        "snooze": f"{MOBILE_ACTION_PREFIX}_SNOOZE_30_{token}_{safe_digest}",
        "mute": f"{MOBILE_ACTION_PREFIX}_MUTE_SET_{token}_{safe_digest}",
    }

def parse_mobile_action(action: object) -> dict[str, str] | None:
    """Parse one action created by :func:`mobile_action_ids`."""
    value = str(action or "")
    match = re.fullmatch(
        rf"{MOBILE_ACTION_PREFIX}_(SNOOZE_30|MUTE_SET)_([a-f0-9]{{12}})_([a-f0-9]{{1,32}}|none)",
        value,
    )
    if not match:
        return None
    kind, recipient_token, digest = match.groups()
    return {
        "kind": "snooze" if kind == "SNOOZE_30" else "mute",
        "recipient_token": recipient_token,
        "digest": "" if digest == "none" else digest,
    }

def mobile_notification_data(
    alert_count: int,
    passive: bool = False,
    *,
    recipient: str = "",
    digest: str = "",
) -> dict[str, object]:
    """Build replacement metadata understood by the iOS Companion app."""
    count = max(0, int(alert_count))
    subtitle = f"{count} aktive Meldung" if count == 1 else f"{count} aktive Meldungen"
    data: dict[str, object] = {
        "tag": MOBILE_NOTIFICATION_TAG,
        "group": MOBILE_NOTIFICATION_GROUP,
        "subtitle": subtitle,
        "url": mobile_dashboard_url(recipient),
        "clickAction": mobile_dashboard_url(recipient),
        "push": {
            "interruption-level": "passive" if passive else "active",
            "badge": count,
            **({"sound": "none"} if passive else {}),
        },
    }
    if recipient:
        actions = mobile_action_ids(recipient, digest)
        data["actions"] = [
            {
                "action": "URI",
                "title": "Details",
                "uri": mobile_dashboard_url(recipient),
                "icon": "sfsymbols:list.bullet",
            },
            {
                "action": actions["snooze"],
                "title": "30 Min. stumm",
                "icon": "sfsymbols:bell.slash",
            },
            {
                "action": actions["mute"],
                "title": "Bis Änderung stumm",
                "icon": "sfsymbols:bell.slash.circle",
            },
        ]
    return data

def live_activity_message(alerts: list[Mapping[str, object]], limit: int = 4) -> str:
    """Create the compact, glanceable body used on the Lock Screen."""
    normalized = normalized_alerts(alerts)
    visible = [alert["message"] for alert in normalized[: max(1, limit)]]
    remaining = len(normalized) - len(visible)
    if remaining:
        visible.append(f"+{remaining} weitere")
    return "\n".join(visible)

def live_activity_entries(
    alerts: list[Mapping[str, object]], limit: int = 3
) -> list[dict[str, object]]:
    """Split independent alerts into independently readable Live Activities."""
    normalized = [
        alert for alert in normalized_alerts(alerts)
        if not (
            str(alert.get("fingerprint") or "").startswith("parcel:")
            and str(alert.get("critical_text") or "").casefold() == "erfasst"
        )
    ]
    # Keep safety alerts visible when the lock-screen slots are full.
    normalized.sort(key=lambda alert: not alert_is_urgent(alert))
    maximum = max(1, limit)
    if len(normalized) <= maximum:
        return normalized
    visible = normalized[: maximum - 1]
    remaining = len(normalized) - len(visible)
    return [
        *visible,
        {
            "fingerprint": "summary:more",
            "message": f"+{remaining} weitere Meldungen – für Details öffnen",
        },
    ]

def alert_live_activity_tag(alert: Mapping[str, object], generation: int) -> str:
    """Keep one tag per condition and rotate it only for an activity renewal."""
    identity = f"{alert['fingerprint']}\0{live_activity_title(alert)}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    return f"{MOBILE_LIVE_ACTIVITY_TAG_PREFIX}_{generation}_{digest}"

def live_activity_presentation(alert: Mapping[str, object]) -> dict[str, str]:
    """Return Bubble-Card-like icon, color and text for one Live Activity."""
    fingerprint = str(alert.get("fingerprint") or "").strip().casefold()
    message = str(alert.get("message") or "").strip()
    message = re.sub(r"^(?:🔋|🚪|💨|🗑️?|🔌|❄️?|⚠️|📦)\s*", "", message)
    category = fingerprint.partition(":")[0]
    presentations = {
        "battery": ("mdi:battery-alert", "#FF9F0A"),
        "contact": ("mdi:door-open", "#FF9F0A"),
        "co2": ("mdi:molecule-co2", "#A2AA52"),
        "ups": ("mdi:power-plug-battery", "#FF9F0A"),
        "frost": ("mdi:snowflake-alert", "#64D2FF"),
        "nina": ("mdi:alert-outline", "#FF453A"),
        "parcel": ("mdi:package-variant-closed", "#0A84FF"),
        "summary": ("mdi:bell-badge-outline", "#FF9F0A"),
    }
    if category == "parcel":
        descriptor = f"{message} {alert.get('critical_text') or ''}".casefold()
        if any(term in descriptor for term in ("problem", "rücksendung", "rückweg")):
            icon, color = "mdi:package-variant-remove", "#FF453A"
        elif "in zustellung" in descriptor or "heute" in descriptor:
            icon, color = "mdi:truck-delivery", "#30D158"
        elif "abholbereit" in descriptor:
            icon, color = "mdi:package-variant", "#FF9F0A"
        elif "unterwegs" in descriptor:
            icon, color = "mdi:truck-fast", "#0A84FF"
        else:
            icon, color = "mdi:package-variant-closed", "#0A84FF"
    elif category == "waste":
        descriptor = message.casefold()
        if re.search(r"gelb|wertstoff|verpack", descriptor):
            icon, color = "mdi:trash-can-outline", "#FFD700"
        elif re.search(r"papier|pappe|blau", descriptor):
            icon, color = "mdi:trash-can-outline", "#4169E1"
        elif re.search(r"bio|braun|organisch", descriptor):
            icon, color = "mdi:trash-can-outline", "#8B4513"
        elif re.search(r"rest|grau", descriptor):
            icon, color = "mdi:trash-can-outline", "#8E8E93"
        else:
            icon, color = "mdi:trash-can-outline", "#FF9F0A"
    else:
        icon, color = presentations.get(
            category, ("mdi:bell-badge-outline", "#FF9F0A")
        )
    return {"message": message, "icon": icon, "color": color}

def dashboard_alert_rows(alerts, can_read) -> list[dict[str, str]] | None:
    """Expose display data only if every source of the message is readable."""
    if alerts is None:
        return None
    rows = []
    for alert in alerts:
        entity_id = alert.get("entity_id")
        related = alert.get("related_entity_id")
        if not isinstance(entity_id, str) or not can_read(entity_id):
            continue
        if related and (not isinstance(related, str) or not can_read(related)):
            continue
        category = alert_category(alert)
        if category not in ALERT_POPUP_BY_CATEGORY:
            continue
        presentation = live_activity_presentation(alert)
        rows.append({
            "id": hashlib.sha256(str(alert["fingerprint"]).encode()).hexdigest()[:24],
            "category": category,
            "title": str(alert.get("title") or presentation["message"]),
            "detail": str(alert.get("detail") or ""),
            "instruction": str(alert.get("instruction") or ""),
            "icon": presentation["icon"],
            "color": "#FF453A" if alert.get("critical") else presentation["color"],
        })
    return rows

def live_activity_title(alert: Mapping[str, object]) -> str:
    """Return a short German category title for the Live Activity header."""
    category = str(alert.get("fingerprint") or "").partition(":")[0].casefold()
    return {
        "battery": "Batterie",
        "contact": "Kontakt",
        "co2": "CO₂",
        "waste": "Abfall",
        "ups": "USV",
        "frost": "Frost",
        "nina": "Warnung",
        "parcel": "Paket",
        "summary": "Meldungen",
    }.get(category, "Meldung")

def mobile_live_activity_data(
    alerts: list[Mapping[str, object]],
    *,
    tag: str = MOBILE_LIVE_ACTIVITY_TAG_PREFIX,
    silent: bool = False,
    recipient: str = "",
    critical_text: str | None = None,
    relevance_score: float | None = None,
) -> dict[str, object]:
    """Build a Home Assistant Companion Live Activity / Live Update payload."""
    normalized = normalized_alerts(alerts)
    count = len(normalized)
    urgent = any(alert_is_urgent(alert) for alert in normalized)
    presentation_alert = next(
        (alert for alert in normalized if alert["fingerprint"].startswith("nina:")),
        normalized[0] if normalized else {},
    )
    presentation = live_activity_presentation(presentation_alert)
    destination = alert_dashboard_url(presentation_alert, recipient)
    color = presentation["color"]
    fingerprint = str(presentation_alert.get("fingerprint") or "")
    critical = str(
        presentation_alert.get("critical_text")
        or critical_text
        or live_activity_critical_text(presentation_alert)
        or count
    )
    data: dict[str, object] = {
        "tag": tag,
        "live_update": True,
        "critical_text": critical,
        "notification_icon": presentation["icon"],
        "notification_icon_color": color,
        "color": color,
        "background_color": "#101820" if fingerprint.startswith("parcel:") else "#1C1C1E",
        "text_color": "#FFFFFF",
        "relevance_score": relevance_score if relevance_score is not None else (1.0 if urgent else 0.8),
        "sticky": True,
        "alert_once": silent,
        "url": destination,
        "clickAction": destination,
    }
    try:
        progress = int(presentation_alert.get("progress"))
        progress_max = int(presentation_alert.get("progress_max"))
    except (TypeError, ValueError):
        progress = progress_max = 0
    if progress_max > 0:
        data.update({
            "progress": min(progress_max, max(0, progress)),
            "progress_max": progress_max,
            "progress_bar_color": color,
            "progress_bar_direction": str(
                presentation_alert.get("progress_bar_direction") or "increasing"
            ),
        })
    if silent:
        data["silent"] = True
        # ``silent`` lowers update priority, but does not silence the initial
        # start on iOS. Explicitly suppress the system sound as well.
        data["push"] = {"sound": "none", "interruption-level": "passive"}
    elif urgent:
        data["push"] = {
            "sound": "default",
            "interruption-level": "time-sensitive",
        }
    return data

def mobile_clear_data() -> dict[str, object]:
    """Build the iOS payload that clears the replaced aggregate notification."""
    return {
        "tag": MOBILE_NOTIFICATION_TAG,
        "group": MOBILE_NOTIFICATION_GROUP,
        "push": {"badge": 0},
    }

def mobile_live_clear_data(tag: str = MOBILE_LIVE_ACTIVITY_TAG_PREFIX) -> dict[str, object]:
    """Build the payload that ends the current Live Activity / Live Update."""
    return {"tag": tag}

def media_activity_presentation(
    entity_id: str,
    player_name: object,
    attributes: Mapping[str, object],
) -> dict[str, str]:
    """Create a concise media-player Live Activity presentation."""
    name = str(player_name or attributes.get("friendly_name") or entity_id).strip()
    title = str(
        attributes.get("media_title")
        or attributes.get("media_series_title")
        or attributes.get("media_channel")
        or attributes.get("app_name")
        or "Wiedergabe aktiv"
    ).strip()
    detail_parts = [
        str(attributes.get(key) or "").strip()
        for key in ("media_artist", "media_album_name")
    ]
    details = [part for part in detail_parts if part and part.casefold() != title.casefold()]
    message = " · ".join(dict.fromkeys([title, *details]))
    content_type = " ".join((
        str(attributes.get("media_content_type") or ""),
        str(attributes.get("app_name") or ""),
    )).casefold()
    configured_icon = str(attributes.get("icon") or "").strip()
    if configured_icon.startswith("mdi:"):
        icon = configured_icon
    elif "podcast" in content_type:
        icon = "mdi:podcast"
    elif re.search(r"radio|channel", content_type):
        icon = "mdi:radio"
    elif re.search(r"movie|video|tv|episode", content_type):
        icon = "mdi:television-play"
    elif re.search(r"music|audio|track", content_type):
        icon = "mdi:music"
    else:
        icon = "mdi:speaker-play"
    identity = "\0".join((
        entity_id,
        name,
        title,
        *details,
        str(attributes.get("media_content_id") or ""),
        str(attributes.get("app_name") or ""),
    ))
    return {
        "entity_id": entity_id,
        "title": name,
        "message": message,
        "icon": icon,
        "color": "#5E5CE6",
        "digest": hashlib.sha256(identity.encode()).hexdigest()[:24],
    }

def media_live_activity_tag(entity_id: str, generation: int = 0) -> str:
    """Return a short, stable and entity-specific media Live Activity tag."""
    token = hashlib.sha256(entity_id.encode()).hexdigest()[:12]
    return f"{MOBILE_MEDIA_ACTIVITY_TAG_PREFIX}_{token}_{generation % 2}"

def media_dashboard_url(entity_id: str, media_hash: str = "#medien") -> str:
    """Open the media popup with the originating player selected as its remote."""
    if not re.fullmatch(r"media_player\.[a-zA-Z0-9_]+", entity_id):
        entity_id = ""
    if not re.fullmatch(r"#[a-zA-Z0-9][a-zA-Z0-9_-]*", media_hash):
        media_hash = "#medien"
    parameters = [f"sd_popup={quote(media_hash.removeprefix('#'), safe='')}"]
    if entity_id:
        parameters.append(f"sd_media={quote(entity_id, safe='')}")
    return f"{MOBILE_DASHBOARD_PATH}?{'&'.join(parameters)}{media_hash}"

def mobile_media_activity_data(
    entry: Mapping[str, object],
    *,
    tag: str,
    silent: bool = False,
) -> dict[str, object]:
    """Build the Companion payload for one active media player."""
    url = str(entry.get("url") or f"{MOBILE_DASHBOARD_PATH}#medien")
    color = str(entry.get("color") or "#5E5CE6")
    data: dict[str, object] = {
        "tag": tag,
        "live_update": True,
        "critical_text": "▶",
        "notification_icon": str(entry.get("icon") or "mdi:speaker-play"),
        "notification_icon_color": color,
        "color": color,
        "background_color": "#1C1C1E",
        "text_color": "#FFFFFF",
        "relevance_score": 0.45,
        "sticky": True,
        "alert_once": silent,
        "url": url,
        "clickAction": url,
    }
    if silent:
        data["silent"] = True
        data["push"] = {"sound": "none", "interruption-level": "passive"}
    return data

APPLIANCE_PRESENTATIONS = {
    "dishwasher": ("Spülmaschine", "mdi:dishwasher", "#0A84FF"),
    "washer": ("Waschmaschine", "mdi:washing-machine", "#0A84FF"),
    "dryer": ("Trockner", "mdi:tumble-dryer", "#FF9F0A"),
    "oven": ("Backofen", "mdi:stove", "#FF453A"),
}

def appliance_kind(descriptor: object) -> str:
    """Identify supported program-driven household appliances."""
    value = str(descriptor or "").casefold()
    patterns = (
        ("dishwasher", r"dish[ _-]?washer|sp[üu]lmaschine|spuelmaschine|geschirrsp[üu]ler|geschirrspueler"),
        ("washer", r"washing[ _-]?machine|(^|[^a-z])washer([^a-z]|$)|waschmaschine"),
        ("dryer", r"tumble[ _-]?dryer|(^|[^a-z])dryer([^a-z]|$)|w[äa]schetrockner|waeschetrockner|(^|[^a-z])trockner([^a-z]|$)"),
        ("oven", r"(^|[^a-z])oven([^a-z]|$)|backofen"),
    )
    return next((kind for kind, pattern in patterns if re.search(pattern, value)), "")

def same_appliance_device(left, right, *, same_area: bool) -> bool:
    """Match registry entries for one appliance without collapsing distinct devices."""
    def normalized(value: object) -> str:
        return " ".join(str(value or "").casefold().split())

    left_ids = left.identifiers
    right_ids = right.identifiers
    left_connections = left.connections
    right_connections = right.connections
    if left_ids & right_ids or left_connections & right_connections:
        return True

    left_serial = normalized(left.serial_number)
    right_serial = normalized(right.serial_number)
    left_maker = normalized(left.manufacturer)
    right_maker = normalized(right.manufacturer)
    same_maker = not left_maker or not right_maker or left_maker == right_maker
    unknown_serials = {"", "0", "unknown", "unavailable", "none", "n/a"}
    if left_serial not in unknown_serials and right_serial not in unknown_serials:
        return same_maker and left_serial == right_serial

    # Two IDs in the same namespace identify separate appliances.
    for first, second in ((left_ids, right_ids), (left_connections, right_connections)):
        if {kind for kind, _ in first} & {kind for kind, _ in second}:
            return False

    left_name = normalized(left.name_by_user or left.name)
    right_name = normalized(right.name_by_user or right.name)
    left_model = normalized(left.model)
    right_model = normalized(right.model)
    return (
        same_area and bool(left_name) and left_name == right_name and same_maker
        and (not left_model or not right_model or left_model == right_model)
    )

def appliance_phase(value: object) -> str:
    """Normalize common integration-specific operation states."""
    state = re.sub(r"[^a-z0-9äöü]+", " ", str(value or "").casefold()).strip()
    if not state or state in {"unknown", "unavailable", "none", "null"}:
        return ""
    if re.search(r"\b(error|fault|problem|action required|störung|stoerung|fehler)\b", state):
        return "error"
    if re.search(r"\b(pause|paused|pausiert|hold)\b", state):
        return "paused"
    if re.search(r"\b(off|idle|inactive|ready|standby|finished|finish|complete|completed|end|ended|aus|bereit|fertig|beendet)\b", state):
        return "inactive"
    if re.search(r"\b(delayed start|scheduled|pending|start delayed|zeitvorwahl)\b", state):
        return "scheduled"
    if re.search(r"\b(run|running|active|on|washing|drying|heat|heating|bake|baking|preheat|preheating|cleaning|rinse|rinsing|spinning|in use|aktiv|eingeschaltet|läuft|laeuft|waschen|trocknen|heizen|backen|spülen|spuelen|reinigen|schleudern|betrieb)\b", state):
        return "active"
    return ""

def appliance_status_score(
    entity_id: str, descriptor: str, value: str, attributes: dict[str, object]
) -> int | None:
    """Prefer explicit program status and reject relay and diagnostic flags."""
    if re.search(r"door|t[üu]r|lock|remote|child|warning|alarm|progress|fortschritt|remaining|restzeit|finish.?time|end.?time", descriptor):
        return None
    if entity_id.startswith("binary_sensor."):
        running_flag = attributes.get("device_class") == "running" or re.search(
            r"(?:^|[\W_])(?:running|läuft|laeuft|(?:cycle|program)[ _-]active)(?:$|[\W_])",
            descriptor,
        )
        return 50 if running_flag else None
    if re.search(r"operation|operating|machine.?state|program.?state|cycle.?state", descriptor):
        return 150
    if value in ("on", "off"):
        return None
    if re.search(r"status|zustand|betrieb", descriptor):
        return 100
    if re.search(r"activity|phase|state", descriptor):
        return 50
    return 0

def appliance_progress_percent(
    progress: object = None,
    *,
    is_percent: bool = False,
    remaining_minutes: object = None,
    elapsed_minutes: object = None,
    duration_minutes: object = None,
    observed_total_minutes: object = None,
) -> float | None:
    """Derive appliance progress from percent, elapsed time or learned duration."""
    def number(value: object) -> float | None:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None

    explicit = number(progress)
    if explicit is not None:
        if not is_percent and 0 <= explicit <= 1:
            explicit *= 100
        return max(0.0, min(100.0, explicit))

    remaining = number(remaining_minutes)
    elapsed = number(elapsed_minutes)
    duration = number(duration_minutes)
    observed = number(observed_total_minutes)
    if elapsed is not None and remaining is not None and elapsed + remaining > 0:
        return max(0.0, min(100.0, elapsed * 100 / (elapsed + remaining)))
    total = duration if duration is not None and duration > 0 else observed
    if remaining is not None and total is not None and total > 0:
        return max(0.0, min(100.0, (total - remaining) * 100 / total))
    return None

def appliance_live_activity_tag(device_id: str, generation: int = 0) -> str:
    """Return a short, stable tag for one household appliance."""
    token = hashlib.sha256(device_id.encode()).hexdigest()[:12]
    return f"{MOBILE_APPLIANCE_ACTIVITY_TAG_PREFIX}_{token}_{generation % 2}"

def appliance_activity_presentation(
    device_id: str,
    device_name: object,
    kind: str,
    status: object,
    *,
    program: object = "",
    progress: object = None,
    remaining_minutes: object = None,
    url: str = "",
) -> dict[str, object]:
    """Build a concise, rate-limit-friendly appliance Live Activity."""
    fallback_name, icon, color = APPLIANCE_PRESENTATIONS.get(
        kind, ("Haushaltsgerät", "mdi:progress-wrench", "#0A84FF")
    )
    title = str(device_name or fallback_name).strip() or fallback_name
    phase = appliance_phase(status)
    phase_label = {
        "active": "Läuft", "paused": "Pausiert", "error": "Prüfen",
        "scheduled": "Geplant",
    }.get(phase, str(status or "").strip() or "Aktiv")
    program_label = re.sub(r"[_-]+", " ", str(program or "").strip())
    if "." in program_label and " " not in program_label:
        program_label = program_label.rsplit(".", 1)[-1]
    program_label = re.sub(r"(?<=[a-zäöü])(?=[A-ZÄÖÜ0-9])", " ", program_label).strip()

    numeric_progress = appliance_progress_percent(progress, is_percent=True)
    try:
        numeric_remaining = max(0, int(round(float(remaining_minutes))))
    except (TypeError, ValueError):
        numeric_remaining = None

    details: list[str] = []
    if program_label and appliance_phase(program_label) != "inactive":
        details.append(program_label)
    if numeric_remaining is not None and numeric_remaining > 0:
        hours, minutes = divmod(numeric_remaining, 60)
        remaining_label = f"{hours} Std. {minutes} Min." if hours and minutes else (
            f"{hours} Std." if hours else f"{minutes} Min."
        )
        details.append(f"noch {remaining_label}")
        critical_text = remaining_label
    elif numeric_progress is not None:
        critical_text = f"{numeric_progress:.0f} %"
    else:
        critical_text = phase_label
    message = " · ".join(dict.fromkeys(details)) or phase_label

    # Digest buckets deliberately suppress minute-by-minute push updates while
    # still reflecting meaningful progress roughly every ten minutes/percent.
    progress_bucket = None if numeric_progress is None else int(numeric_progress // 10 * 10)
    remaining_bucket = None if numeric_remaining is None else int((numeric_remaining + 9) // 10 * 10)
    identity = "\0".join(map(str, (
        device_id, title, kind, phase, program_label, progress_bucket, remaining_bucket, url,
    )))
    result: dict[str, object] = {
        "entity_id": device_id,
        "title": title,
        "message": message,
        "critical_text": critical_text,
        "icon": icon,
        "color": color,
        "url": url or MOBILE_DASHBOARD_PATH,
        "digest": hashlib.sha256(identity.encode()).hexdigest()[:24],
    }
    if numeric_progress is not None:
        result.update({
            "progress": int(round(numeric_progress)),
            "progress_max": 100,
            "progress_bar_direction": "increasing",
        })
    return result

def mobile_appliance_activity_data(
    entry: Mapping[str, object], *, tag: str, silent: bool = False
) -> dict[str, object]:
    """Build a Companion payload for one running household appliance."""
    url = str(entry.get("url") or MOBILE_DASHBOARD_PATH)
    color = str(entry.get("color") or "#0A84FF")
    data: dict[str, object] = {
        "tag": tag,
        "live_update": True,
        "critical_text": str(entry.get("critical_text") or "Läuft"),
        "notification_icon": str(entry.get("icon") or "mdi:progress-wrench"),
        "notification_icon_color": color,
        "color": color,
        "background_color": "#1C1C1E",
        "text_color": "#FFFFFF",
        "relevance_score": 0.35,
        "sticky": True,
        "alert_once": silent,
        "url": url,
        "clickAction": url,
    }
    for key in ("progress", "progress_max", "progress_bar_direction"):
        if key in entry:
            data[key] = entry[key]
    if "progress" in data:
        data["progress_bar_color"] = color
    if silent:
        data["silent"] = True
        data["push"] = {"sound": "none", "interruption-level": "passive"}
    return data

def area_entity_label(
    area_name: object,
    entity_name: object,
    device_name: object = None,
    entity_id: object = "",
) -> str:
    """Build a concise area/entity label without repeating the device name."""
    area = str(area_name or "").strip()
    name = str(entity_name or "").strip()
    device = str(device_name or "").strip()
    if not name:
        raw_id = str(entity_id or "")
        name = raw_id.split(".", 1)[-1].replace("_", " ").strip() or raw_id
    for prefix in (device, area):
        if prefix and name.casefold().startswith(f"{prefix} ".casefold()):
            name = name[len(prefix):].strip()
    if area and name.casefold() != area.casefold():
        return f"{area} · {name}"
    return name or area or str(entity_id or "")

def valid_nina_glob(value: str) -> bool:
    return bool(re.fullmatch(r"binary_sensor\.[a-zA-Z0-9_]+\*[a-zA-Z0-9_]*", value))

def ups_alert_conditions(
    entity_id: str,
    state: object,
    device_class: object = None,
    friendly_name: object = None,
) -> list[dict[str, str]]:
    """Split simultaneous UPS status flags into independent German alerts."""
    normalized = str(state).strip().lower()
    if normalized in UPS_IGNORED_STATES:
        return []
    normalized_device_class = str(device_class or "").strip().lower()
    if normalized_device_class in UPS_HISTORY_DEVICE_CLASSES:
        return []
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:[T ]|$)", normalized):
        return []
    descriptor = f"{entity_id} {friendly_name or ''}".lower()
    if re.search(r"(?:umschaltung|letzte[rs]?|last).{0,32}(?:batter|netz|mains|switch)", descriptor):
        return []
    if entity_id.startswith("binary_sensor."):
        if normalized not in ("on", "off"):
            return []
        problem_sensor = normalized_device_class in UPS_PROBLEM_DEVICE_CLASSES
        if normalized != ("on" if problem_sensor else "off"):
            return []
        return [{
            "code": f"binary-{normalized}",
            "message": "Problem erkannt" if problem_sensor else "Verbindung unterbrochen",
        }]

    raw = re.sub(r"\s+", " ", str(state or "").strip()).upper()
    replacements = {
        "ON BATTERY": "ONBATT", "LOW BATTERY": "LOWBATT",
        "REPLACE BATTERY": "REPLACEBATT", "NO BATTERY": "NOBATT",
        "COMM LOST": "COMMLOST", "COMMUNICATION LOST": "COMMLOST",
        "SHUTTING DOWN": "SHUTTINGDOWN", "SLAVE DOWN": "SLAVEDOWN",
        "BATTERY LOW": "LOWBATT", "BATTERY MISSING": "NOBATT",
        "BATTERY REPLACE": "REPLACEBATT",
        "NO ALARM": "NOALARM", "BATTERY": "ONBATT",
    }
    for phrase, token in replacements.items():
        raw = re.sub(rf"\b{re.escape(phrase)}\b", token, raw)
    tokens = re.findall(r"[A-Z][A-Z0-9_]*", raw)
    conditions: list[dict[str, str]] = []
    unknown: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token in seen or token in UPS_NORMAL_STATUS_FLAGS:
            continue
        seen.add(token)
        if token in UPS_STATUS_LABELS:
            conditions.append({"code": token.casefold(), "message": UPS_STATUS_LABELS[token]})
        else:
            unknown.append(token)
    if conditions:
        conditions.extend(
            {"code": token.casefold(), "message": token}
            for token in unknown
        )
        return conditions
    if not unknown or normalized in UPS_NORMAL_STATES:
        return []
    return [{
        "code": hashlib.sha256(normalized.encode()).hexdigest()[:12],
        "message": str(state).strip(),
    }]

def ups_state_is_alert(entity_id: str, state: object, device_class: object = None, friendly_name: object = None) -> bool:
    """Interpret common UPS status and binary sensor conventions consistently."""
    return bool(ups_alert_conditions(entity_id, state, device_class, friendly_name))

def _waste_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            return None
    match = re.search(r"(?:^|\D)(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\D|$)", text)
    if match:
        try:
            day, month, year = (int(part) for part in match.groups())
            return date(year, month, day)
        except ValueError:
            return None
    return None

def _waste_types(value: object) -> str:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    parts = [
        part.strip()
        for item in values
        for part in re.split(r"\s*[,;]\s*", str(item or ""))
        if part.strip()
    ]
    names: list[str] = []
    seen: set[str] = set()
    for part in parts:
        name = re.sub(
            r"\s*[-–—]?\s*(?:alle\s*)?(?:(?:2|4|zwei|vier)\s*[- ]?\s*)?w(?:ö|oe|o)chentlich\b.*$",
            "",
            part,
            flags=re.IGNORECASE,
        )
        name = re.sub(
            r"^\s*(?:(?:heute|morgen|today|tomorrow)\s+)?(?:wird|werden)\s+",
            "",
            name,
            flags=re.IGNORECASE,
        )
        name = re.sub(
            r"\s+(?:(?:wird|werden)\s+)?(?:(?:heute|morgen|today|tomorrow|in\s+\d+\s+(?:days?|tag(?:e|en)?))\s+)?(?:abgeholt|geleert|gesammelt|collected|emptied)\s*[.!?]*$",
            "",
            name,
            flags=re.IGNORECASE,
        )
        name = re.sub(
            r"^\s*(?:abholung|leerung)\s*(?:von\s+)?[:\-–—]?\s*",
            "",
            name,
            flags=re.IGNORECASE,
        )
        name = re.sub(
            r"\s*[-–—]?\s*(?:abholung|leerung)\s*[.!?]*$",
            "",
            name,
            flags=re.IGNORECASE,
        ).strip(" .,!?:;-–—/")
        name = re.split(r"\s*/\s*", name, maxsplit=1)[0].strip()
        if re.search(r"gelb", name, flags=re.IGNORECASE) and re.search(
            r"tonne|container|wertstoff|verpack", name, flags=re.IGNORECASE
        ):
            name = "Gelbe Tonne"
        key = name.casefold()
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return ", ".join(names)

def waste_collection_details(
    state: object,
    attributes: Mapping[str, object] | None = None,
    fallback_name: str = "Abfall",
    today: date | None = None,
) -> dict[str, object]:
    """Normalize common Waste Collection Schedule sensor formats."""
    attrs = attributes or {}
    reference_date = today or date.today()
    state_text = str(state or "").strip()
    dated: list[tuple[date, str]] = []
    metadata = {
        "attribution", "last_update", "daysTo", "days_to", "icon", "upcoming",
        "date", "next_date", "start", "start_time", "type", "waste_type",
        "summary", "subject", "types", "friendly_name",
    }
    for key, value in attrs.items():
        if key in metadata:
            continue
        key_date = _waste_date(key)
        value_date = _waste_date(value)
        if key_date:
            dated.append((key_date, _waste_types(value)))
        elif value_date:
            dated.append((value_date, str(key).strip()))
    dated.sort(key=lambda item: item[0])

    upcoming = attrs.get("upcoming")
    first_upcoming = upcoming[0] if isinstance(upcoming, (list, tuple)) and upcoming and isinstance(upcoming[0], Mapping) else {}
    pickup_date = (
        _waste_date(first_upcoming.get("date"))
        or _waste_date(attrs.get("date"))
        or _waste_date(attrs.get("next_date"))
        or _waste_date(attrs.get("start"))
        or _waste_date(attrs.get("start_time"))
        or (dated[0][0] if dated else None)
    )
    waste_type = _waste_types(
        first_upcoming.get("types")
        or (dated[0][1] if dated else None)
        or attrs.get("type")
        or attrs.get("waste_type")
        or attrs.get("summary")
        or attrs.get("subject")
        or attrs.get("types")
    )
    if not waste_type and not re.fullmatch(r"-?\d+(?:\.\d+)?", state_text):
        waste_type = re.sub(
            r"\s+in\s+-?\d+\s+(?:days?|tag(?:e|en)?)(?:\s.*)?$",
            "",
            state_text,
            flags=re.IGNORECASE,
        )
        waste_type = re.sub(r"(?:^|\s)(?:heute|morgen|today|tomorrow)(?:\s|$)", " ", waste_type, flags=re.IGNORECASE).strip()
    if not waste_type:
        waste_type = re.sub(r"^Waste Collection Schedule\s*", "", fallback_name, flags=re.IGNORECASE).strip() or "Abfall"
    waste_type = _waste_types(waste_type) or "Abfall"

    days: int | None = None
    raw_days = first_upcoming.get("daysTo", attrs.get("daysTo", attrs.get("days_to")))
    try:
        days = int(raw_days) if raw_days is not None else None
    except (TypeError, ValueError):
        pass
    if pickup_date:
        days = (pickup_date - reference_date).days
    if days is None:
        match = re.search(r"\bin\s+(-?\d+)\s+(?:days?|tag(?:e|en)?)\b", state_text, flags=re.IGNORECASE)
        if match:
            days = int(match.group(1))
        elif re.fullmatch(r"-?\d+", state_text):
            days = int(state_text)
        elif re.search(r"\b(?:heute|today)\b", state_text, flags=re.IGNORECASE):
            days = 0
        elif re.search(r"\b(?:morgen|tomorrow)\b", state_text, flags=re.IGNORECASE):
            days = 1

    if pickup_date:
        formatted = pickup_date.strftime("%d.%m.")
        date_label = f"heute · {formatted}" if days == 0 else f"morgen · {formatted}" if days == 1 else formatted
    elif days is not None:
        date_label = "heute" if days == 0 else "morgen" if days == 1 else f"in {days} Tagen"
    else:
        date_label = state_text if state_text.lower() not in ("", "unknown", "unavailable") else "Kein Termin verfügbar"
    return {
        "type": waste_type,
        "date": pickup_date.isoformat() if pickup_date else "",
        "date_label": date_label,
        "days": days,
    }

def pending_fingerprints(active: list[str], delivered: list[str]) -> list[str]:
    seen = set(delivered)
    return [fingerprint for fingerprint in dict.fromkeys(active) if fingerprint not in seen]

def retained_fingerprints(active: list[str], delivered: list[str], successful: list[str]) -> list[str]:
    keep = set(delivered) | set(successful)
    return [fingerprint for fingerprint in dict.fromkeys(active) if fingerprint in keep]
