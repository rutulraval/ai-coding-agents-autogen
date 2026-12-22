"""Notification integrations (official Meta WhatsApp Cloud API)."""

from automation_platform.notifications.whatsapp import (
    SendOutcome,
    WhatsAppNotifier,
    format_alert_message,
    format_match_notification,
    make_idempotency_key,
    normalize_e164,
)

__all__ = [
    "SendOutcome",
    "WhatsAppNotifier",
    "format_alert_message",
    "format_match_notification",
    "make_idempotency_key",
    "normalize_e164",
]
