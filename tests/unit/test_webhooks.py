"""Outgoing webhooks: templates, storage, sending and the backend hook."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import src.backend.loop as loop_mod
import src.baseconfig as baseconfig
import src.notify as notify
from src.helper import EventType, Result
from tests.helpers.backend_loop_harness import build_loop_context


@pytest.fixture
def hooks_file(tmp_path, monkeypatch):
    path = tmp_path / "webhooks.json"
    monkeypatch.setattr(notify, "WEBHOOKS_FILE", str(path))
    monkeypatch.setitem(baseconfig.CONFIG, "WEBHOOKS_ENABLED", True)
    return path


@pytest.fixture
def endpoint():
    """Local HTTP server that records requests."""
    received = []
    arrived = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
            received.append((self.command, self.path, dict(self.headers), body))
            self.send_response(500 if self.path == "/broken" else 200)
            self.end_headers()
            arrived.set()

        do_GET = do_POST = _handle

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.received, server.arrived = received, arrived
    server.url = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()


def _event(**kwargs):
    return {
        "event_type": EventType.CAT_WENT_INSIDE,
        "all_events": "cat_went_inside,entry_per_cat_allowed",
        "cat_name": "Whiskers",
        "cat_rfid": "900",
        "cat_rfid_source": "rfid",
        "motion_block_id": 7,
        "event_time": 1776608597.0,
        **kwargs,
    }


def test_render_keeps_json_braces_and_unknown_names():
    template = '{"cat": "{cat_name}", "x": "{nope}", "empty": {}}'
    assert notify.render_template(template, {"cat_name": "Whiskers"}) == (
        '{"cat": "Whiskers", "x": "{nope}", "empty": {}}'
    )


def test_every_documented_variable_exists():
    names = {name for name, _description, _example in notify.template_variables()}
    assert names == set(notify._build_context(**_event()))


def test_storage_roundtrip(hooks_file):
    first = notify.save_webhook({"name": "A", "url": "http://a", "events": ["cat_went_inside"]})
    second = notify.save_webhook({"name": "B", "url": "http://b", "method": "get", "timeout_seconds": 999})
    assert second["method"] == "GET"
    assert second["timeout_seconds"] == notify.REQUEST_TIMEOUT_DEFAULT

    notify.save_webhook({**first, "name": "A2"})
    assert [h["name"] for h in notify.load_webhooks()] == ["A2", "B"]

    notify.delete_webhook(first["id"])
    assert [h["name"] for h in notify.load_webhooks()] == ["B"]
    assert notify.get_webhook(first["id"]) is None


def test_unreadable_file_is_not_overwritten(hooks_file):
    hooks_file.write_text("{broken", encoding="utf-8")
    assert notify.load_webhooks() == []
    with pytest.raises(ValueError):
        notify.save_webhook({"url": "http://a"})
    assert hooks_file.read_text(encoding="utf-8") == "{broken"


def test_get_quotes_values_in_url(endpoint):
    hook = notify.normalize_hook(
        {"method": "GET", "url": endpoint.url + "/hook?cat={cat_name}&time={timestamp}"}
    )
    context = notify._build_context(**_event(cat_name="Tom & Jörg"))
    assert notify._request(hook, context) == 200
    query = parse_qs(urlparse(endpoint.received[0][1]).query)
    assert query == {"cat": ["Tom & Jörg"], "time": [context["timestamp"]]}


def test_post_json_is_valid_for_any_name(endpoint):
    hook = notify.normalize_hook(
        {"url": endpoint.url, "payload_template": '{"cat": "{cat_name}"}', "headers": {"X-Block": "{motion_block_id}"}}
    )
    assert notify._request(hook, notify._build_context(**_event(cat_name='The "Boss"'))) == 200
    _method, _path, headers, body = endpoint.received[0]
    assert json.loads(body) == {"cat": 'The "Boss"'}
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Block"] == "7"


def test_send_test_reports_result(endpoint):
    assert notify.send_test({"url": endpoint.url}) == (True, "HTTP 200")
    assert notify.send_test({"url": endpoint.url + "/broken"}) == (False, "HTTP 500")
    ok, _status = notify.send_test({"url": "http://127.0.0.1:1/", "timeout_seconds": 1})
    assert ok is False


def test_dispatch_only_sends_matching_enabled_hooks(hooks_file, endpoint):
    for name, enabled, events in (
        ("yes", True, ["cat_went_inside"]),
        ("off", False, ["cat_went_inside"]),
        ("other", True, ["cat_went_outside"]),
        ("none", True, []),
    ):
        notify.save_webhook(
            {"method": "GET", "url": f"{endpoint.url}/{name}", "enabled": enabled, "events": events}
        )
    notify.dispatch_event(**_event())
    assert endpoint.arrived.wait(10)
    threading.Event().wait(0.3)
    assert [path for _m, path, _h, _b in endpoint.received] == ["/yes"]


def test_dispatch_respects_global_switch(hooks_file, monkeypatch):
    monkeypatch.setitem(baseconfig.CONFIG, "WEBHOOKS_ENABLED", False)
    monkeypatch.setattr(notify, "_dispatch", lambda event: pytest.fail("must not send"))
    notify.dispatch_event(**_event())


def test_backend_loop_dispatches_passage(tmp_kittyhack_db, tmp_config_ini, monkeypatch):
    baseconfig.CONFIG["KITTYHACK_DATABASE_PATH"] = tmp_kittyhack_db
    baseconfig.CONFIG["MOUSE_CHECK_ENABLED"] = False
    baseconfig.CONFIG["IMMEDIATE_LOCK_AFTER_PASSAGE"] = True
    monkeypatch.setattr(loop_mod, "LAZY_CAT_DELAY_PIR_MOTION", 0.0)
    monkeypatch.setattr(
        "src.database.EventsRepo.write_motion_block_to_db", staticmethod(lambda *a, **k: Result(True, ""))
    )
    sent = []
    monkeypatch.setattr(loop_mod, "dispatch_event", lambda **kwargs: sent.append(kwargs))

    harness = build_loop_context(db_path=tmp_kittyhack_db, cat_rfid="CAT001")
    try:
        harness.set_outside(True)
        harness.inject_rfid("CAT001")
        harness.advance(2.0)
        harness.pump(5)
        harness.advance(0.3)
        harness.set_inside(True)
        harness.pump(3)
        harness.set_outside(False)
        harness.set_inside(False)
        for _i in range(10):
            harness.advance(2.0)
            harness.pump(2)
    finally:
        harness.shutdown()

    assert len(sent) == 1
    assert sent[0]["event_type"] == EventType.CAT_WENT_INSIDE
    assert sent[0]["cat_rfid"] == "CAT001"
    assert sent[0]["cat_rfid_source"] == "rfid"
    assert sent[0]["cat_name"]
    assert sent[0]["event_time"] > 0
