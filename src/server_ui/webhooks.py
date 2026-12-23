"""Webhook list and dialogs in the Settings tab."""

import asyncio
import logging

from faicons import icon_svg
from shiny import reactive, render, ui

from src.baseconfig import CONFIG, set_language
from src.notify import (
    REQUEST_TIMEOUT_MAX,
    delete_webhook,
    event_choices,
    get_webhook,
    load_webhooks,
    normalize_hook,
    save_webhook,
    send_test,
    template_variables,
)
from src.server_ui.context import SessionContext
from src.server_ui.helpers import collapsible_section
from src.server_ui.state import reload_trigger_webhooks

_ = set_language(CONFIG["LANGUAGE"])


def headers_to_text(headers: dict) -> str:
    """One ``Key: Value`` per line."""
    return "\n".join(f"{k}: {v}" for k, v in headers.items())


def headers_from_text(text: str) -> dict:
    """Parse ``Key: Value`` lines and skip everything else."""
    pairs = (line.partition(":") for line in (text or "").splitlines())
    return {k.strip(): v.strip() for k, sep, v in pairs if sep and k.strip()}


def webhooks_section():
    """Collapsible section for the Settings tab."""
    return collapsible_section(
        "webhooks_settings",
        _("Webhooks"),
        _("Notify other services when something happens at the flap."),
        ui.div(
            ui.br(),
            ui.input_switch("btnWebhooksEnabled", _("Enable webhooks"), CONFIG["WEBHOOKS_ENABLED"]),
            ui.help_text(_("When this is off, Kittyhack sends no webhooks at all.")),
            ui.hr(),
            ui.output_ui("ui_webhooks_list"),
            ui.div(
                ui.input_action_button(
                    "btn_add_webhook",
                    _("Add webhook"),
                    icon=icon_svg("plus"),
                    class_="btn-outline-secondary kh-wrap-btn",
                ),
                ui.input_action_button(
                    "btn_show_webhook_variables",
                    _("Show variables"),
                    icon=icon_svg("circle-info"),
                    class_="btn-outline-secondary kh-wrap-btn",
                ),
                class_="kh-webhook-actions",
            ),
            ui.br(),
            class_="generic-container align-left",
            style_="padding-left: 1rem !important; padding-right: 1rem !important;",
        ),
    )


def webhook_card(hook: dict):
    """One webhook: name and status, address, events, buttons."""
    labels = event_choices()
    hook_id = hook["id"]
    status = (
        ui.span(_("Active"), class_="badge text-bg-success")
        if hook["enabled"]
        else ui.span(_("Off"), class_="badge text-bg-secondary")
    )
    events = [ui.span(labels.get(e, e), class_="badge kh-webhook-event") for e in hook["events"]]
    return ui.div(
        ui.div(ui.span(hook["name"], class_="kh-webhook-name"), status, class_="kh-webhook-header"),
        ui.div(
            ui.span(hook["method"], class_="badge text-bg-secondary"),
            ui.tags.code(hook["url"]),
            class_="kh-webhook-url",
        ),
        ui.div(*(events or [ui.tags.em(_("No events selected"))]), class_="kh-webhook-events"),
        ui.div(
            ui.input_action_button(
                f"webhook_edit_{hook_id}", _("Edit"), icon=icon_svg("pencil"), class_="btn-outline-secondary btn-sm"
            ),
            ui.input_action_button(
                f"webhook_test_{hook_id}", _("Test"), icon=icon_svg("bolt"), class_="btn-outline-secondary btn-sm"
            ),
            ui.input_action_button(
                f"webhook_delete_{hook_id}", _("Delete"), icon=icon_svg("trash"), class_="btn-outline-danger btn-sm"
            ),
            class_="kh-webhook-actions",
        ),
        class_="kh-webhook-card" + ("" if hook["enabled"] else " kh-webhook-off"),
    )


def webhook_dialog(hook: dict | None):
    """Dialog to add a webhook, or to edit ``hook``."""
    h = normalize_hook(hook or {"name": " "})
    return ui.modal(
        ui.div(
            ui.input_switch("hook_enabled", _("Active"), h["enabled"]),
            ui.input_text("hook_name", _("Name"), value=h["name"] if hook else "", width="100%"),
            ui.input_text(
                "hook_url",
                _("Address (URL)"),
                value=h["url"],
                placeholder="https://example.com/hook?cat={cat_name}",
                width="100%",
            ),
            ui.input_checkbox_group(
                "hook_events", _("Send on these events"), choices=event_choices(), selected=h["events"], width="100%"
            ),
            ui.row(
                ui.column(
                    6, ui.input_select("hook_method", _("Method"), ["GET", "POST"], selected=h["method"], width="100%")
                ),
                ui.column(
                    6,
                    ui.input_numeric(
                        "hook_timeout",
                        _("Timeout in seconds"),
                        value=h["timeout_seconds"],
                        min=1,
                        max=REQUEST_TIMEOUT_MAX,
                        width="100%",
                    ),
                ),
            ),
            ui.panel_conditional(
                "input.hook_method === 'POST'",
                ui.input_text_area(
                    "hook_payload",
                    _("Content"),
                    value=h["payload_template"],
                    placeholder='{"cat": "{cat_name}", "event": "{event_pretty}"}',
                    width="100%",
                    rows=4,
                ),
            ),
            ui.input_text_area(
                "hook_headers",
                _("Headers, one per line (optional)"),
                value=headers_to_text(h["headers"]),
                placeholder="Authorization: Bearer abc123",
                width="100%",
                rows=2,
            ),
            ui.help_text(
                _(
                    "You can use variables such as {cat_name} in the address, content and headers. "
                    "“Show variables” in the settings lists all of them."
                )
            ),
        ),
        title=_("Edit webhook") if hook else _("Add webhook"),
        easy_close=False,
        footer=ui.div(
            ui.input_action_button("btn_save_webhook", _("Save"), class_="btn-primary"),
            ui.input_action_button("btn_test_webhook_draft", _("Test")),
            ui.input_action_button("btn_modal_cancel", _("Cancel")),
            class_="kh-webhook-actions",
        ),
        size="l",
    )


def register_webhooks(input, output, session, ctx: SessionContext):
    """Register the webhook list and its dialogs."""
    registered_ids: set[str] = set()
    edited_id = reactive.Value(None)
    pending_delete_id = reactive.Value(None)

    def _changed():
        reload_trigger_webhooks.set(reload_trigger_webhooks.get() + 1)

    def _read_form() -> dict | None:
        """Webhook from the dialog, or None (with a hint) if the address is unusable."""
        url = (input.hook_url() or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            ui.notification_show(
                _("Enter an address that starts with http:// or https://."), duration=5, type="warning"
            )
            return None
        return {
            "id": edited_id.get(),
            "enabled": input.hook_enabled(),
            "name": input.hook_name(),
            "url": url,
            "method": input.hook_method(),
            "events": list(input.hook_events() or []),
            "headers": headers_from_text(input.hook_headers()),
            "payload_template": input.hook_payload(),
            "timeout_seconds": input.hook_timeout(),
        }

    async def _run_test(hook: dict):
        # In a thread: waiting for the endpoint must not freeze the web UI.
        ok, status = await asyncio.to_thread(send_test, hook)
        ui.notification_show(
            (_("Test sent: {}") if ok else _("Test failed: {}")).format(status),
            type="message" if ok else "error",
            duration=8,
        )

    @output
    @render.ui
    def ui_webhooks_list():
        reload_trigger_webhooks.get()
        hooks = load_webhooks()
        if not hooks:
            return ui.p(ui.tags.em(_("No webhooks yet.")))
        return ui.div(*[webhook_card(h) for h in hooks], class_="kh-webhook-list")

    def _register_card(hook_id: str):
        @reactive.effect
        @reactive.event(input[f"webhook_edit_{hook_id}"])
        def _on_edit():
            hook = get_webhook(hook_id)
            if hook:
                edited_id.set(hook_id)
                ui.modal_show(webhook_dialog(hook))

        @reactive.effect
        @reactive.event(input[f"webhook_test_{hook_id}"])
        async def _on_test():
            hook = get_webhook(hook_id)
            if hook:
                await _run_test(hook)

        @reactive.effect
        @reactive.event(input[f"webhook_delete_{hook_id}"])
        def _on_delete():
            hook = get_webhook(hook_id)
            if not hook:
                return
            pending_delete_id.set(hook_id)
            ui.modal_show(
                ui.modal(
                    _("Delete the webhook “{}”?").format(hook["name"]),
                    title=_("Delete webhook"),
                    easy_close=False,
                    footer=ui.div(
                        ui.input_action_button("btn_modal_webhook_delete_ok", _("Delete")),
                        ui.input_action_button("btn_modal_cancel", _("Cancel")),
                    ),
                )
            )

    @reactive.effect
    def _register_new_cards():
        reload_trigger_webhooks.get()
        for hook in load_webhooks():
            if hook["id"] not in registered_ids:
                registered_ids.add(hook["id"])
                _register_card(hook["id"])

    @reactive.effect
    @reactive.event(input.btn_add_webhook)
    def on_add_webhook():
        edited_id.set(None)
        ui.modal_show(webhook_dialog(None))

    @reactive.effect
    @reactive.event(input.btn_test_webhook_draft)
    async def on_test_webhook_draft():
        hook = _read_form()
        if hook:
            await _run_test(hook)

    @reactive.effect
    @reactive.event(input.btn_save_webhook, ignore_init=True)
    def on_save_webhook():
        hook = _read_form()
        if not hook:
            return
        try:
            save_webhook(hook)
        except Exception as e:
            logging.exception("[WEBHOOK] save failed")
            ui.notification_show(
                _("The webhook could not be saved: ") + str(e), duration=10, type="error"
            )
            return
        ui.modal_remove()
        ui.notification_show(_("Webhook saved."), duration=5, type="message")
        _changed()

    @reactive.effect
    @reactive.event(input.btn_modal_webhook_delete_ok, ignore_init=True)
    def on_delete_webhook():
        ui.modal_remove()
        try:
            delete_webhook(pending_delete_id.get())
        except Exception as e:
            logging.exception("[WEBHOOK] delete failed")
            ui.notification_show(
                _("The webhook could not be deleted: ") + str(e), duration=10, type="error"
            )
            return
        ui.notification_show(_("Webhook deleted."), duration=5, type="message")
        _changed()

    @reactive.effect
    @reactive.event(input.btn_show_webhook_variables)
    def on_show_webhook_variables():
        ui.modal_show(
            ui.modal(
                ui.p(_("Kittyhack replaces these variables in the address, content and headers.")),
                ui.tags.dl(
                    *[
                        ui.div(
                            ui.tags.dt(ui.tags.code("{" + name + "}")),
                            ui.tags.dd(description, ui.div(_("Example: {}").format(example), class_="kh-inline-hint")),
                        )
                        for name, description, example in template_variables()
                    ],
                    class_="kh-webhook-variables",
                ),
                title=_("Webhook variables"),
                easy_close=True,
                size="l",
                footer=ui.input_action_button("btn_modal_cancel", _("Close")),
            )
        )
