"""Official Meta WhatsApp Cloud API notification client.

NEVER uses unofficial WhatsApp Web automation.
NEVER sends real outbound messages unless WHATSAPP_LIVE_SEND_ENABLED=true.
NEVER marks a notification as 'delivered' merely because the API accepted it;
initial state is 'accepted', upgraded to 'delivered'/'read'/'failed' only via
delivery status webhook updates.
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
import phonenumbers

from automation_platform.config import AppSettings, JobConfig, NotificationConfig
from automation_platform.db.repository import PlatformRepository

logger = logging.getLogger("automation_platform.notifications.whatsapp")


def normalize_e164(number: str, default_country_code: str = "+91") -> str:
    """Validate and format a phone number in strict E.164 format."""
    raw = (number or "").strip()
    if not raw:
        raise ValueError("Phone number cannot be empty")
    cc = default_country_code.strip()
    if not cc.startswith("+"):
        cc = f"+{cc}"
    candidate = raw if raw.startswith("+") else f"{cc}{raw.lstrip('0')}"
    parsed = phonenumbers.parse(candidate, None)
    if not phonenumbers.is_valid_number(parsed):
        raise ValueError(f"Invalid phone number for E.164 format: {number!r}")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def make_idempotency_key(
    job_id: str, notification_type: str, recipient: str, fingerprint: str
) -> str:
    raw = f"{job_id}|{notification_type}|{recipient}|{fingerprint}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def format_match_notification(
    *,
    job_name: str,
    website_url: str,
    new_pdfs_found: int,
    matching_pdfs: int,
    keywords: list[str],
    findings: list[dict[str, Any]],
    timezone_name: str = "Asia/Kolkata",
    language: str = "English",
) -> str:
    """Format a structured summary notification matching the specification example."""
    now_local = datetime.now(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %I:%M %p %Z")
    lines = [
        f"Job: {job_name}",
        f"Website: {website_url}",
        f"New PDFs found: {new_pdfs_found}",
        f"Matching PDFs: {matching_pdfs}",
        f"Keywords: {', '.join(keywords) if keywords else 'All'}",
        f"Language: {language}",
        "Relevant findings:",
    ]
    if findings:
        for item in findings[:10]:
            title = item.get("filename") or item.get("title") or "Document"
            summary = item.get("summary") or "Matching information found"
            pages = item.get("pages")
            page_note = f" (p. {','.join(str(p) for p in pages)})" if pages else ""
            lines.append(f"- {title}{page_note}: {summary[:180]}")
    else:
        lines.append("- None")
    lines.append(f"Execution time: {now_local}")
    return "\n".join(lines)


def format_alert_message(
    *,
    alert_type: str,
    job_name: str,
    details: str,
    timezone_name: str = "Asia/Kolkata",
) -> str:
    now_local = datetime.now(ZoneInfo(timezone_name)).strftime("%Y-%m-%d %I:%M %p %Z")
    return f"[{alert_type.upper()}] Job: {job_name}\n{details}\nTime: {now_local}"


@dataclass
class SendOutcome:
    notification_id: str
    recipient: str
    status: str  # dry_run | accepted | duplicate_skipped | failed | skipped_opt_in
    provider_message_id: Optional[str] = None
    dry_run: bool = True
    error: Optional[str] = None


class WhatsAppNotifier:
    """Official Meta WhatsApp Cloud API notifier with idempotency and dry-run safety."""

    def __init__(
        self,
        repo: PlatformRepository,
        settings: AppSettings,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.repo = repo
        self.settings = settings
        self.transport = transport

    def _credentials(self) -> tuple[str, str]:
        token = os.getenv("WHATSAPP_ACCESS_TOKEN", "").strip()
        phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
        return token, phone_id

    async def notify_job_event(
        self,
        *,
        job_id: str,
        job_config: JobConfig,
        execution_id: Optional[str],
        notification_type: str,  # match | digest | failure | captcha | test
        message_text: str,
        event_fingerprint: str,
        payload: Optional[dict[str, Any]] = None,
        force_dry_run: bool = False,
    ) -> list[SendOutcome]:
        cfg: NotificationConfig = job_config.notification
        if not cfg.enabled and notification_type != "test":
            return []
        if notification_type == "failure" and not cfg.notify_on_failure:
            return []
        if notification_type == "captcha" and not cfg.notify_on_captcha:
            return []

        outcomes: list[SendOutcome] = []
        for raw_num in cfg.recipients:
            try:
                recipient = normalize_e164(raw_num, default_country_code=cfg.default_country_code)
            except ValueError as exc:
                self.repo.record_error(
                    component="whatsapp",
                    error_type="invalid_recipient",
                    message=str(exc),
                    job_id=job_id,
                    execution_id=execution_id,
                    recoverable=False,
                )
                outcomes.append(
                    SendOutcome(
                        notification_id="",
                        recipient=raw_num,
                        status="failed",
                        dry_run=True,
                        error=str(exc),
                    )
                )
                continue

            # Recipient opt-in check when explicit opt-in list is configured
            if cfg.opted_in_recipients:
                normalized_opt_in = set()
                for opt in cfg.opted_in_recipients:
                    try:
                        normalized_opt_in.add(normalize_e164(opt, cfg.default_country_code))
                    except ValueError:
                        continue
                if recipient not in normalized_opt_in:
                    outcomes.append(
                        SendOutcome(
                            notification_id="",
                            recipient=recipient,
                            status="skipped_opt_in",
                            dry_run=True,
                            error="Recipient not in opted_in_recipients list",
                        )
                    )
                    continue

            idem_key = make_idempotency_key(job_id, notification_type, recipient, event_fingerprint)
            existing = self.repo.find_notification_by_idempotency(idem_key)
            if existing:
                outcomes.append(
                    SendOutcome(
                        notification_id=existing["notification_id"],
                        recipient=recipient,
                        status="duplicate_skipped",
                        provider_message_id=existing.get("provider_message_id"),
                        dry_run=bool(existing.get("dry_run", 1)),
                    )
                )
                continue

            use_dry_run = force_dry_run or (not self.settings.whatsapp_live_send_enabled)
            if use_dry_run:
                nid = self.repo.record_notification(
                    {
                        "idempotency_key": idem_key,
                        "job_id": job_id,
                        "execution_id": execution_id,
                        "notification_type": notification_type,
                        "recipient": recipient,
                        "language": cfg.notification_language,
                        "template_name": cfg.template_name,
                        "payload": payload or {},
                        "message_text": message_text,
                        "status": "dry_run",
                        "dry_run": True,
                    }
                )
                outcomes.append(
                    SendOutcome(notification_id=nid, recipient=recipient, status="dry_run", dry_run=True)
                )
                continue

            outcomes.append(
                await self._send_meta_cloud_api(
                    idem_key=idem_key,
                    job_id=job_id,
                    execution_id=execution_id,
                    notification_type=notification_type,
                    recipient=recipient,
                    cfg=cfg,
                    message_text=message_text,
                    payload=payload or {},
                )
            )
        return outcomes

    async def _send_meta_cloud_api(
        self,
        *,
        idem_key: str,
        job_id: str,
        execution_id: Optional[str],
        notification_type: str,
        recipient: str,
        cfg: NotificationConfig,
        message_text: str,
        payload: dict[str, Any],
    ) -> SendOutcome:
        token, phone_id = self._credentials()
        if not token or not phone_id:
            err = "Meta WhatsApp Cloud API credentials (WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID) missing"
            nid = self.repo.record_notification(
                {
                    "idempotency_key": idem_key,
                    "job_id": job_id,
                    "execution_id": execution_id,
                    "notification_type": notification_type,
                    "recipient": recipient,
                    "language": cfg.notification_language,
                    "template_name": cfg.template_name,
                    "payload": payload,
                    "message_text": message_text,
                    "status": "failed",
                    "dry_run": False,
                    "error_message": err,
                }
            )
            return SendOutcome(notification_id=nid, recipient=recipient, status="failed", dry_run=False, error=err)

        # Outside the 24-hour customer service window Meta requires an approved template
        to_digits = recipient.lstrip("+")
        if cfg.within_service_window:
            body: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "to": to_digits,
                "type": "text",
                "text": {"preview_url": False, "body": message_text[:4096]},
            }
        else:
            body = {
                "messaging_product": "whatsapp",
                "to": to_digits,
                "type": "template",
                "template": {
                    "name": cfg.template_name,
                    "language": {"code": cfg.template_language_code},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [{"type": "text", "text": message_text[:1024]}],
                        }
                    ],
                },
            }

        url = f"https://graph.facebook.com/{self.settings.whatsapp_api_version}/{phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.post(url, json=body, headers=headers)
            if resp.status_code >= 400:
                err = f"WhatsApp API HTTP {resp.status_code}: {(resp.text or '')[:240]}"
                nid = self.repo.record_notification(
                    {
                        "idempotency_key": idem_key,
                        "job_id": job_id,
                        "execution_id": execution_id,
                        "notification_type": notification_type,
                        "recipient": recipient,
                        "language": cfg.notification_language,
                        "template_name": cfg.template_name,
                        "payload": payload,
                        "message_text": message_text,
                        "status": "failed",
                        "dry_run": False,
                        "error_message": err,
                    }
                )
                return SendOutcome(notification_id=nid, recipient=recipient, status="failed", dry_run=False, error=err)

            data = resp.json()
            messages = data.get("messages") or []
            provider_msg_id = messages[0].get("id") if messages else None
            # IMPORTANT: accepted != delivered. Delivery is confirmed via webhook.
            nid = self.repo.record_notification(
                {
                    "idempotency_key": idem_key,
                    "job_id": job_id,
                    "execution_id": execution_id,
                    "notification_type": notification_type,
                    "recipient": recipient,
                    "language": cfg.notification_language,
                    "template_name": cfg.template_name,
                    "payload": payload,
                    "message_text": message_text,
                    "status": "accepted",
                    "provider_message_id": provider_msg_id,
                    "dry_run": False,
                }
            )
            return SendOutcome(
                notification_id=nid,
                recipient=recipient,
                status="accepted",
                provider_message_id=provider_msg_id,
                dry_run=False,
            )
        except Exception as exc:
            err = str(exc)
            nid = self.repo.record_notification(
                {
                    "idempotency_key": idem_key,
                    "job_id": job_id,
                    "execution_id": execution_id,
                    "notification_type": notification_type,
                    "recipient": recipient,
                    "language": cfg.notification_language,
                    "template_name": cfg.template_name,
                    "payload": payload,
                    "message_text": message_text,
                    "status": "failed",
                    "dry_run": False,
                    "error_message": err,
                }
            )
            return SendOutcome(notification_id=nid, recipient=recipient, status="failed", dry_run=False, error=err)

    def process_webhook_status_update(self, webhook_payload: dict[str, Any]) -> int:
        """Process Meta WhatsApp Cloud API delivery status webhook callbacks."""
        updated = 0
        for entry in webhook_payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value") or {}
                for status_obj in value.get("statuses", []):
                    msg_id = status_obj.get("id")
                    status = status_obj.get("status")  # sent | delivered | read | failed
                    if msg_id and status in {"sent", "delivered", "read", "failed"}:
                        errors = status_obj.get("errors") or []
                        err_msg = errors[0].get("title") if errors else None
                        self.repo.update_notification_status(
                            status=status,
                            provider_message_id=msg_id,
                            error_message=err_msg,
                        )
                        updated += 1
        return updated
