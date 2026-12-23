"""Outgoing webhook notifications for Kittyhack events.

Each webhook has a URL, an HTTP method, the events it listens to, optional
headers and an optional body. URL, headers and body are templates with
``{variable}`` placeholders.

``dispatch_event()`` is called by the backend loop when a motion block ends. It
only starts a thread, so a slow endpoint never delays the door logic.

Webhooks live in ``webhooks.json`` next to ``kittyhack.db`` (mode 0600, like
``api_tokens.json``). The file is gitignored, so it survives updates.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from datetime import datetime, timezone
from time import time
from typing import Any, Iterable
from urllib.parse import quote

import requests

from src.baseconfig import CONFIG, set_language
from src.helper import DateTimeUtil, EventType
from src.paths import kittyhack_root
from src.system import KittyhackUpdater

_ = set_language(CONFIG["LANGUAGE"])

WEBHOOKS_FILE = os.path.join(kittyhack_root(), "webhooks.json")

REQUEST_TIMEOUT_MAX = 30.0
REQUEST_TIMEOUT_DEFAULT = 5.0
_MAX_PAYLOAD_BYTES = 64 * 1024

_PLACEHOLDER = re.compile(r"\{(\w+)\}")
_PREY_EVENTS = {
    EventType.CAT_WENT_INSIDE_WITH_MOUSE,
    EventType.MOTION_OUTSIDE_WITH_MOUSE,
}


def event_choices() -> dict[str, str]:
    """Events a webhook can listen to, with short labels for the UI."""
    return {
        EventType.CAT_WENT_INSIDE: _("Cat came in"),
        EventType.CAT_WENT_PROBABLY_INSIDE: _("Cat probably came in"),
        EventType.CAT_WENT_INSIDE_WITH_MOUSE: _("Cat came in with prey"),
        EventType.CAT_WENT_OUTSIDE: _("Cat went out"),
        EventType.MOTION_OUTSIDE_ONLY: _("Movement outside"),
        EventType.MOTION_OUTSIDE_WITH_MOUSE: _("Prey outside"),
        EventType.MANUALLY_UNLOCKED: _("Unlocked manually during an event"),
        EventType.MANUALLY_LOCKED: _("Locked manually during an event"),
    }


def template_variables() -> list[tuple[str, str, str]]:
    """Placeholders as (name, description, example). Same names as ``_build_context``."""
    return [
        ("event_type", _("Internal event name"), "cat_went_inside"),
        ("event_pretty", _("Event as a sentence"), EventType.to_pretty_string(EventType.CAT_WENT_INSIDE)),
        ("all_events", _("All events of this motion, separated by commas"), "cat_went_inside,entry_per_cat_allowed"),
        ("cat_name", _("Name of the cat, empty if unknown"), "Whiskers"),
        ("cat_rfid", _("RFID tag of the cat, empty if unknown"), "900123456789012"),
        ("cat_rfid_source", _("How the cat was identified: rfid, camera or none"), "rfid"),
        ("prey_detected", _("1 if prey was detected, otherwise 0"), "0"),
        ("motion_block_id", _("Number of the event"), "4281"),
        ("timestamp", _("Time in UTC"), "2026-04-19T14:23:17+00:00"),
        ("timestamp_local", _("Time in your time zone"), "2026-04-19T16:23:17+02:00"),
        ("timestamp_unix", _("Time in Unix seconds"), "1776608597"),
        ("kittyflap_name", _("Hostname of the Kittyflap"), "kittyflap"),
    ]


def render_template(template: str, context: dict[str, Any], escape=str) -> str:
    """Replace ``{name}`` placeholders. Unknown names and other braces stay as they are."""

    def _replace(match: re.Match) -> str:
        name = match.group(1)
        return escape(str(context[name])) if name in context else match.group(0)

    return _PLACEHOLDER.sub(_replace, template or "")


def _json_escape(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def normalize_hook(raw: dict[str, Any]) -> dict[str, Any]:
    """Return a complete webhook record with defaults and valid types."""
    method = str(raw.get("method") or "POST").strip().upper()
    try:
        timeout = float(raw.get("timeout_seconds") or REQUEST_TIMEOUT_DEFAULT)
    except (TypeError, ValueError):
        timeout = REQUEST_TIMEOUT_DEFAULT
    if not 0 < timeout <= REQUEST_TIMEOUT_MAX:
        timeout = REQUEST_TIMEOUT_DEFAULT
    return {
        "id": str(raw.get("id") or secrets.token_hex(8)),
        "enabled": bool(raw.get("enabled", True)),
        "name": str(raw.get("name") or "").strip() or "Webhook",
        "url": str(raw.get("url") or "").strip(),
        "method": method if method in ("GET", "POST") else "POST",
        "events": [str(e) for e in raw.get("events") or []],
        "headers": {str(k): str(v) for k, v in dict(raw.get("headers") or {}).items()},
        "payload_template": str(raw.get("payload_template") or ""),
        "timeout_seconds": timeout,
    }


def _read_webhooks() -> list[dict[str, Any]]:
    """Read the file. Raises if it exists but cannot be read."""
    if not os.path.exists(WEBHOOKS_FILE):
        return []
    with open(WEBHOOKS_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("webhooks.json does not contain a list")
    return [normalize_hook(item) for item in data if isinstance(item, dict)]


def load_webhooks() -> list[dict[str, Any]]:
    """All configured webhooks (empty if there are none or the file is unreadable)."""
    try:
        return _read_webhooks()
    except Exception as e:
        logging.warning(f"[WEBHOOK] Failed to read {WEBHOOKS_FILE}: {e}")
        return []


def get_webhook(hook_id: str) -> dict[str, Any] | None:
    """Return one webhook by id."""
    return next((h for h in load_webhooks() if h["id"] == hook_id), None)


def _write_webhooks(hooks: Iterable[dict[str, Any]]) -> None:
    tmp = WEBHOOKS_FILE + ".tmp"
    # Headers and URLs can contain secrets: never create the file world-readable.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump([normalize_hook(h) for h in hooks], f, indent=2, ensure_ascii=False)
    os.replace(tmp, WEBHOOKS_FILE)


def save_webhook(hook: dict[str, Any]) -> dict[str, Any]:
    """Add a webhook, or replace the one with the same id."""
    hook = normalize_hook(hook)
    # _read_webhooks raises on a broken file, so it is never overwritten.
    hooks = _read_webhooks()
    if any(h["id"] == hook["id"] for h in hooks):
        hooks = [hook if h["id"] == hook["id"] else h for h in hooks]
    else:
        hooks.append(hook)
    _write_webhooks(hooks)
    return hook


def delete_webhook(hook_id: str) -> None:
    """Remove one webhook."""
    _write_webhooks([h for h in _read_webhooks() if h["id"] != hook_id])


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _build_context(
    event_type: str,
    all_events: str,
    cat_name: str,
    cat_rfid: str | None,
    cat_rfid_source: str,
    motion_block_id: int | str,
    event_time: float,
) -> dict[str, Any]:
    utc = datetime.fromtimestamp(event_time, tz=timezone.utc)
    return {
        "event_type": event_type,
        "event_pretty": EventType.to_pretty_string(event_type),
        "all_events": all_events,
        "timestamp": utc.isoformat(timespec="seconds"),
        "timestamp_local": utc.astimezone(DateTimeUtil.get_timezone()).isoformat(timespec="seconds"),
        "timestamp_unix": int(event_time),
        "cat_name": cat_name or "",
        "cat_rfid": cat_rfid or "",
        "cat_rfid_source": cat_rfid_source,
        "prey_detected": int(bool(_PREY_EVENTS & set(all_events.split(",")))),
        "motion_block_id": motion_block_id,
        "kittyflap_name": KittyhackUpdater.get_hostname() or "kittyflap",
    }


def _request(hook: dict[str, Any], context: dict[str, Any]) -> int:
    """Send one webhook and return the HTTP status. Raises on failure."""
    url = render_template(hook["url"], context, lambda v: quote(v, safe=""))
    headers = {k: render_template(v, context) for k, v in hook["headers"].items()}
    if hook["method"] == "GET":
        response = requests.get(url, headers=headers, timeout=hook["timeout_seconds"])
        return response.status_code

    template = hook["payload_template"]
    is_json = template.lstrip()[:1] in ("{", "[")
    body = render_template(template, context, _json_escape if is_json else str).encode("utf-8")
    if len(body) > _MAX_PAYLOAD_BYTES:
        raise ValueError(f"body is larger than {_MAX_PAYLOAD_BYTES} bytes")
    if is_json and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    response = requests.post(url, headers=headers, data=body, timeout=hook["timeout_seconds"])
    return response.status_code


def _send(hook: dict[str, Any], context: dict[str, Any]) -> None:
    """Send one webhook and log the result (without the URL, it may hold a secret)."""
    try:
        status = _request(hook, context)
        level = logging.INFO if 200 <= status < 300 else logging.WARNING
        logging.log(level, f"[WEBHOOK] '{hook['name']}': HTTP {status}")
    except Exception as e:
        logging.warning(f"[WEBHOOK] '{hook['name']}' failed: {type(e).__name__}")


def _dispatch(event: dict[str, Any]) -> None:
    try:
        occurred = set(event["all_events"].split(","))
        hooks = [h for h in load_webhooks() if h["enabled"] and occurred & set(h["events"])]
        if not hooks:
            return
        context = _build_context(**event)
    except Exception as e:
        logging.warning(f"[WEBHOOK] Dispatch failed: {e}")
        return
    for hook in hooks:
        threading.Thread(target=_send, args=(hook, context), daemon=True).start()


def dispatch_event(
    event_type: str,
    all_events: str,
    cat_name: str = "",
    cat_rfid: str | None = None,
    cat_rfid_source: str = "none",
    motion_block_id: int | str = 0,
    event_time: float | None = None,
) -> None:
    """Send every enabled webhook that listens to one of ``all_events``. Never blocks."""
    if not CONFIG["WEBHOOKS_ENABLED"]:
        return
    event = {
        "event_type": str(event_type),
        "all_events": str(all_events),
        "cat_name": cat_name,
        "cat_rfid": cat_rfid,
        "cat_rfid_source": cat_rfid_source,
        "motion_block_id": motion_block_id,
        "event_time": event_time or time(),
    }
    threading.Thread(target=_dispatch, args=(event,), daemon=True).start()


def send_test(hook: dict[str, Any]) -> tuple[bool, str]:
    """Send a webhook with sample values and return (success, short status). Blocks."""
    try:
        context = _build_context(
            event_type=EventType.CAT_WENT_INSIDE,
            all_events=EventType.CAT_WENT_INSIDE,
            cat_name="Whiskers",
            cat_rfid="900123456789012",
            cat_rfid_source="rfid",
            motion_block_id=99999,
            event_time=time(),
        )
        status = _request(normalize_hook(hook), context)
        return 200 <= status < 300, f"HTTP {status}"
    except requests.Timeout:
        return False, _("No answer in time")
    except requests.ConnectionError:
        return False, _("The address cannot be reached")
    except Exception as e:
        return False, str(e)
