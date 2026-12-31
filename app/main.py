"""FastAPI application entrypoint for ShubhAI WhatsApp AI Receptionist."""

from contextlib import asynccontextmanager
import json
import logging
from typing import Any

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import PlainTextResponse

from app.ai_engine import generate_reply
from app.config import Settings, get_settings
from app.database import (
    claim_owner_notification,
    get_recent_leads,
    get_recent_messages,
    init_db,
    reset_owner_notification,
    save_message,
    try_mark_message_processed,
    upsert_lead,
)
from app.security import (
    InMemoryRateLimiter,
    mask_phone,
    sanitize_user_text,
    verify_meta_signature,
    verify_secret_match,
)
from app.whatsapp import format_owner_alert, send_text_message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

# Module-level rate limiter (reconfigured on startup from settings).
rate_limiter = InMemoryRateLimiter()


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    init_db(settings.database_path)
    rate_limiter.max_requests = settings.rate_limit_max_messages
    rate_limiter.window_seconds = settings.rate_limit_window_seconds
    if settings.dev_skip_signature and settings.is_development:
        logger.warning(
            "DEV_SKIP_SIGNATURE=true is active in development mode. "
            "Webhook HMAC signature verification is DISABLED."
        )
    logger.info("ShubhAI started (env=%s, graph_api=%s)", settings.app_env, settings.graph_api_version)
    yield


app = FastAPI(
    title="ShubhAI — WhatsApp AI Receptionist",
    version="0.1.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next) -> Response:
    """Attach standard security headers to every HTTP response."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def require_admin_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Verify X-API-Key header using constant-time comparison."""
    if not verify_secret_match(x_api_key, settings.admin_api_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing API key.",
        )


def _extract_inbound_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract inbound message envelopes from a Meta WhatsApp webhook payload.

    Delivery/read status updates are logged safely (especially failures) and skipped.
    """
    extracted: list[dict[str, Any]] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            # Log delivery/read status callbacks safely without triggering replies.
            for status_event in value.get("statuses", []) or []:
                status_name = status_event.get("status", "unknown")
                recipient = mask_phone(status_event.get("recipient_id"))
                if status_name == "failed":
                    errors = status_event.get("errors") or []
                    err_summary = "; ".join(
                        f"code={e.get('code')} title={e.get('title')} "
                        f"details={(e.get('error_data') or {}).get('details')}"
                        for e in errors
                    ) or "no error details"
                    logger.error(
                        "WhatsApp delivery FAILED to %s: %s",
                        recipient,
                        err_summary,
                    )
                else:
                    logger.info(
                        "WhatsApp delivery status for %s: %s",
                        recipient,
                        status_name,
                    )

            if not value.get("messages"):
                continue

            contacts_map: dict[str, str] = {}
            for contact in value.get("contacts", []) or []:
                wa_id = contact.get("wa_id")
                name = (contact.get("profile") or {}).get("name")
                if wa_id and name:
                    contacts_map[str(wa_id)] = str(name)

            for msg in value.get("messages", []) or []:
                msg_id = msg.get("id")
                sender = msg.get("from")
                if not msg_id or not sender:
                    continue
                extracted.append(
                    {
                        "id": str(msg_id),
                        "from": str(sender),
                        "type": str(msg.get("type", "")),
                        "text": (msg.get("text") or {}).get("body", ""),
                        "customer_name": contacts_map.get(str(sender)),
                    }
                )
    return extracted


async def process_incoming_message(
    message_id: str,
    sender_phone: str,
    raw_text: str,
    customer_name: str | None,
    settings: Settings,
) -> None:
    """Process one inbound WhatsApp text message in the background."""
    masked = mask_phone(sender_phone)
    try:
        clean_text = sanitize_user_text(raw_text, max_length=settings.max_message_length)
        if not clean_text:
            logger.info("Ignoring empty text message %s from %s", message_id, masked)
            return

        if not rate_limiter.is_allowed(sender_phone):
            logger.warning("Rate limit exceeded for %s; dropping message", masked)
            return

        # Ensure lead exists before writing message row (foreign key constraint).
        current_lead = upsert_lead(
            settings.database_path,
            phone=sender_phone,
            customer_name=customer_name,
        )
        history = get_recent_messages(settings.database_path, sender_phone, limit=10)
        save_message(
            settings.database_path,
            phone=sender_phone,
            direction="inbound",
            content=clean_text,
            meta_message_id=message_id,
        )

        ai_result = await generate_reply(
            user_message=clean_text,
            history=history,
            current_lead=current_lead,
            settings=settings,
        )

        updated_lead = upsert_lead(
            settings.database_path,
            phone=sender_phone,
            event_type=ai_result.event_type,
            event_date=ai_result.event_date,
            guest_count=ai_result.guest_count,
        )
        save_message(
            settings.database_path,
            phone=sender_phone,
            direction="outbound",
            content=ai_result.reply_text,
        )

        await send_text_message(sender_phone, ai_result.reply_text, settings)

        # Notify the venue owner exactly once when both event_date & guest_count are captured.
        if (
            updated_lead.get("event_date")
            and updated_lead.get("guest_count") is not None
            and updated_lead.get("owner_notified") == 0
            and settings.owner_whatsapp_number
        ):
            if claim_owner_notification(settings.database_path, sender_phone):
                alert_text = format_owner_alert(updated_lead)
                sent = await send_text_message(
                    settings.owner_whatsapp_number, alert_text, settings
                )
                if not sent:
                    reset_owner_notification(settings.database_path, sender_phone)
                else:
                    logger.info("Owner notified for lead %s", masked)

    except Exception as exc:
        logger.error(
            "Error processing message %s from %s: %s",
            message_id,
            masked,
            type(exc).__name__,
        )


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Simple liveness check."""
    return {"status": "ok"}


@app.get("/webhook")
async def verify_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    settings: Settings = Depends(get_settings),
) -> PlainTextResponse:
    """Handle Meta webhook verification handshake."""
    if mode == "subscribe" and verify_secret_match(verify_token, settings.verify_token):
        return PlainTextResponse(content=challenge or "", status_code=status.HTTP_200_OK)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Webhook verification failed.",
    )


@app.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Verify Meta signature, deduplicate, and process messages in background."""
    raw_body = await request.body()

    if settings.dev_skip_signature and settings.is_development:
        logger.warning(
            "DEV_SKIP_SIGNATURE enabled in development: skipping X-Hub-Signature-256 check."
        )
    elif not verify_meta_signature(raw_body, x_hub_signature_256, settings.meta_app_secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid webhook signature.",
        )

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload.",
        ) from exc

    if not isinstance(payload, dict):
        return {"status": "ok"}

    for msg in _extract_inbound_messages(payload):
        msg_id = msg["id"]
        if not try_mark_message_processed(settings.database_path, msg_id):
            logger.info("Duplicate message %s skipped", msg_id)
            continue

        if msg["type"] != "text":
            logger.info(
                "Ignoring non-text message type '%s' from %s",
                msg["type"],
                mask_phone(msg["from"]),
            )
            continue

        background_tasks.add_task(
            process_incoming_message,
            message_id=msg_id,
            sender_phone=msg["from"],
            raw_text=msg["text"],
            customer_name=msg["customer_name"],
            settings=settings,
        )

    return {"status": "ok"}


@app.get("/leads", dependencies=[Depends(require_admin_api_key)])
async def list_leads(
    limit: int = Query(default=50, ge=1, le=200),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Return recent captured leads (protected by X-API-Key)."""
    leads = get_recent_leads(settings.database_path, limit=limit)
    return {"count": len(leads), "leads": leads}
