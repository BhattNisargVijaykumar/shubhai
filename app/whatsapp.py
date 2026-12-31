"""Async helper for sending WhatsApp messages via Meta Cloud API."""

import asyncio
import logging
from typing import Any

import httpx

from app.config import Settings
from app.security import mask_phone

logger = logging.getLogger(__name__)

_MAX_WHATSAPP_TEXT_LENGTH = 4096
_MAX_RETRIES = 3
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


async def send_text_message(
    to_phone: str,
    body_text: str,
    settings: Settings,
) -> bool:
    """Send a WhatsApp text message with explicit timeout and retries.

    Returns True on success, False on failure. Never raises unhandled exceptions
    so a single delivery failure cannot crash the background worker.
    """
    if not to_phone or not body_text:
        return False

    if not settings.whatsapp_access_token or not settings.whatsapp_phone_number_id:
        logger.warning(
            "WhatsApp credentials not configured; skipping send to %s",
            mask_phone(to_phone),
        )
        return False

    url = (
        f"https://graph.facebook.com/"
        f"{settings.graph_api_version}/{settings.whatsapp_phone_number_id}/messages"
    )
    headers = {
        "Authorization": f"Bearer {settings.whatsapp_access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "text",
        "text": {
            "preview_url": False,
            "body": body_text[:_MAX_WHATSAPP_TEXT_LENGTH],
        },
    }

    timeout = httpx.Timeout(settings.http_timeout_seconds)

    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                response = await client.post(url, headers=headers, json=payload)
                if 200 <= response.status_code < 300:
                    logger.info(
                        "WhatsApp message sent to %s (attempt %d)",
                        mask_phone(to_phone),
                        attempt,
                    )
                    return True

                if response.status_code in _RETRYABLE_STATUS_CODES and attempt < _MAX_RETRIES:
                    backoff = 0.5 * (2 ** (attempt - 1))
                    logger.warning(
                        "Transient WhatsApp API error %d for %s; retrying in %.1fs",
                        response.status_code,
                        mask_phone(to_phone),
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue

                logger.error(
                    "WhatsApp API rejected message to %s with status %d",
                    mask_phone(to_phone),
                    response.status_code,
                )
                return False

            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt < _MAX_RETRIES:
                    backoff = 0.5 * (2 ** (attempt - 1))
                    logger.warning(
                        "WhatsApp network/timeout error (%s) for %s; retrying in %.1fs",
                        type(exc).__name__,
                        mask_phone(to_phone),
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    continue
                logger.error(
                    "WhatsApp send failed after %d attempts for %s: %s",
                    _MAX_RETRIES,
                    mask_phone(to_phone),
                    type(exc).__name__,
                )
                return False
            except Exception as exc:
                logger.error(
                    "Unexpected error sending WhatsApp message to %s: %s",
                    mask_phone(to_phone),
                    type(exc).__name__,
                )
                return False

    return False


def format_owner_alert(lead: dict[str, Any]) -> str:
    """Build a concise WhatsApp summary alert for the venue owner."""
    name = lead.get("customer_name") or "Unknown"
    phone = lead.get("phone") or "Unknown"
    event_type = lead.get("event_type") or "Not specified"
    event_date = lead.get("event_date") or "Not specified"
    guest_count = lead.get("guest_count")
    guest_str = str(guest_count) if guest_count is not None else "Not specified"

    return (
        "New ShubhAI Lead Alert\n"
        f"Name: {name}\n"
        f"Phone: {phone}\n"
        f"Event: {event_type}\n"
        f"Date: {event_date}\n"
        f"Guests: {guest_str}\n"
        "Please check availability and follow up."
    )
