"""Automated tests for ShubhAI webhook, security, deduplication, and leads API."""

import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from app.ai_engine import AIResponse
from app.config import Settings, get_settings
from app.database import get_lead, get_recent_messages, init_db
from app.main import app, rate_limiter

TEST_VERIFY_TOKEN = "test-verify-token"
TEST_APP_SECRET = "test-meta-app-secret"
TEST_ADMIN_KEY = "test-admin-api-key"
TEST_OWNER_NUMBER = "919800000001"
TEST_CUSTOMER_NUMBER = "919800001234"


def _sign_body(raw_body: bytes, secret: str = TEST_APP_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_text_webhook_payload(
    message_id: str,
    text: str,
    sender: str = TEST_CUSTOMER_NUMBER,
    name: str = "Aarav Patel",
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "contacts": [
                                {"profile": {"name": name}, "wa_id": sender}
                            ],
                            "messages": [
                                {
                                    "from": sender,
                                    "id": message_id,
                                    "timestamp": "1735689600",
                                    "text": {"body": text},
                                    "type": "text",
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


def _make_status_webhook_payload() -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "123456789",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [
                                {
                                    "id": "wamid.STATUS1",
                                    "status": "delivered",
                                    "timestamp": "1735689605",
                                    "recipient_id": TEST_CUSTOMER_NUMBER,
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }


@pytest.fixture
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_shubhai.db"
    settings = Settings(
        app_env="testing",
        verify_token=TEST_VERIFY_TOKEN,
        meta_app_secret=TEST_APP_SECRET,
        whatsapp_access_token="dummy-access-token",
        whatsapp_phone_number_id="1000000001",
        owner_whatsapp_number=TEST_OWNER_NUMBER,
        gemini_api_key="dummy-gemini-key",
        admin_api_key=TEST_ADMIN_KEY,
        database_path=str(db_file),
        venue_config_path="venue_config.json",
        dev_skip_signature=False,
        max_message_length=1000,
        rate_limit_max_messages=15,
        rate_limit_window_seconds=60,
    )
    init_db(settings.database_path)
    rate_limiter.reset()
    rate_limiter.max_requests = settings.rate_limit_max_messages
    rate_limiter.window_seconds = settings.rate_limit_window_seconds

    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    app.dependency_overrides[get_settings] = lambda: settings

    mock_ai = AsyncMock(
        return_value=AIResponse(
            reply_text="Namaste! Hum aapki shaadi ke liye madad kar sakte hain. Date aur guests kitne honge?",
            event_type="Wedding",
            event_date=None,
            guest_count=None,
        )
    )
    mock_send = AsyncMock(return_value=True)
    monkeypatch.setattr("app.main.generate_reply", mock_ai)
    monkeypatch.setattr("app.main.send_text_message", mock_send)

    with TestClient(app) as client:
        yield {
            "client": client,
            "settings": settings,
            "mock_ai": mock_ai,
            "mock_send": mock_send,
        }

    app.dependency_overrides.clear()
    rate_limiter.reset()


def test_health_check_and_security_headers(test_env):
    client = test_env["client"]
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"


def test_webhook_verification_success(test_env):
    client = test_env["client"]
    resp = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": TEST_VERIFY_TOKEN,
            "hub.challenge": "987654321",
        },
    )
    assert resp.status_code == 200
    assert resp.text == "987654321"


def test_webhook_verification_invalid_token_returns_403(test_env):
    client = test_env["client"]
    resp = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong-token",
            "hub.challenge": "987654321",
        },
    )
    assert resp.status_code == 403


def test_webhook_verification_invalid_mode_returns_403(test_env):
    client = test_env["client"]
    resp = client.get(
        "/webhook",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": TEST_VERIFY_TOKEN,
            "hub.challenge": "987654321",
        },
    )
    assert resp.status_code == 403


def test_post_webhook_missing_signature_returns_403(test_env):
    client = test_env["client"]
    raw_body = json.dumps(_make_text_webhook_payload("wamid.NO_SIG", "Hi")).encode("utf-8")
    resp = client.post(
        "/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 403
    test_env["mock_ai"].assert_not_awaited()
    test_env["mock_send"].assert_not_awaited()


def test_post_webhook_invalid_signature_returns_403(test_env):
    client = test_env["client"]
    raw_body = json.dumps(_make_text_webhook_payload("wamid.BAD_SIG", "Hi")).encode("utf-8")
    resp = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(raw_body, secret="wrong-secret"),
        },
    )
    assert resp.status_code == 403
    test_env["mock_ai"].assert_not_awaited()


def test_post_webhook_valid_signed_message_saves_lead_and_replies(test_env):
    client = test_env["client"]
    settings = test_env["settings"]
    payload = _make_text_webhook_payload("wamid.MSG1", "Hi, need lawn for a wedding")
    raw_body = json.dumps(payload).encode("utf-8")

    resp = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(raw_body),
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    test_env["mock_ai"].assert_awaited_once()
    test_env["mock_send"].assert_awaited_once()
    send_args = test_env["mock_send"].await_args.args
    assert send_args[0] == TEST_CUSTOMER_NUMBER

    lead = get_lead(settings.database_path, TEST_CUSTOMER_NUMBER)
    assert lead is not None
    assert lead["customer_name"] == "Aarav Patel"
    assert lead["event_type"] == "Wedding"
    assert lead["owner_notified"] == 0

    messages = get_recent_messages(settings.database_path, TEST_CUSTOMER_NUMBER, limit=10)
    assert len(messages) == 2
    assert messages[0]["direction"] == "inbound"
    assert messages[1]["direction"] == "outbound"


def test_post_webhook_deduplicates_duplicate_message_id(test_env):
    client = test_env["client"]
    payload = _make_text_webhook_payload("wamid.DUP1", "Wedding inquiry")
    raw_body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": _sign_body(raw_body),
    }

    r1 = client.post("/webhook", content=raw_body, headers=headers)
    r2 = client.post("/webhook", content=raw_body, headers=headers)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert test_env["mock_ai"].await_count == 1
    assert test_env["mock_send"].await_count == 1


def test_post_webhook_ignores_status_updates(test_env):
    client = test_env["client"]
    raw_body = json.dumps(_make_status_webhook_payload()).encode("utf-8")
    resp = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_body(raw_body),
        },
    )
    assert resp.status_code == 200
    test_env["mock_ai"].assert_not_awaited()
    test_env["mock_send"].assert_not_awaited()


def test_post_webhook_notifies_owner_once_when_date_and_guests_captured(test_env):
    client = test_env["client"]
    settings = test_env["settings"]
    test_env["mock_ai"].return_value = AIResponse(
        reply_text="Thank you! Our manager will confirm availability for 15 Dec shortly.",
        event_type="Wedding",
        event_date="15 Dec 2026",
        guest_count=450,
    )

    # First message captures both date & guest_count -> triggers reply + owner alert
    body1 = json.dumps(_make_text_webhook_payload("wamid.QUAL1", "15 Dec 2026, 450 guests")).encode("utf-8")
    r1 = client.post(
        "/webhook",
        content=body1,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_body(body1)},
    )
    assert r1.status_code == 200
    assert test_env["mock_send"].await_count == 2
    recipients = [call.args[0] for call in test_env["mock_send"].await_args_list]
    assert recipients == [TEST_CUSTOMER_NUMBER, TEST_OWNER_NUMBER]

    lead = get_lead(settings.database_path, TEST_CUSTOMER_NUMBER)
    assert lead["owner_notified"] == 1
    assert lead["guest_count"] == 450

    # Follow-up message must NOT trigger a second owner alert
    body2 = json.dumps(_make_text_webhook_payload("wamid.QUAL2", "Do you have parking?")).encode("utf-8")
    r2 = client.post(
        "/webhook",
        content=body2,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_body(body2)},
    )
    assert r2.status_code == 200
    assert test_env["mock_send"].await_count == 3
    assert test_env["mock_send"].await_args_list[2].args[0] == TEST_CUSTOMER_NUMBER


def test_post_webhook_caps_message_length(test_env):
    client = test_env["client"]
    long_text = "A" * 1500
    body = json.dumps(_make_text_webhook_payload("wamid.LONG1", long_text)).encode("utf-8")
    resp = client.post(
        "/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_body(body)},
    )
    assert resp.status_code == 200
    passed_text = test_env["mock_ai"].await_args.kwargs["user_message"]
    assert len(passed_text) == 1000


def test_leads_endpoint_requires_valid_api_key(test_env):
    client = test_env["client"]

    # Missing API key
    r_missing = client.get("/leads")
    assert r_missing.status_code == 403

    # Wrong API key
    r_wrong = client.get("/leads", headers={"X-API-Key": "wrong-key"})
    assert r_wrong.status_code == 403

    # Create a lead first via webhook
    body = json.dumps(_make_text_webhook_payload("wamid.LEAD1", "Engagement inquiry")).encode("utf-8")
    client.post(
        "/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_body(body)},
    )

    # Valid API key
    r_ok = client.get("/leads", headers={"X-API-Key": TEST_ADMIN_KEY})
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["count"] == 1
    assert data["leads"][0]["phone"] == TEST_CUSTOMER_NUMBER


def test_production_settings_fail_fast():
    with pytest.raises(ValueError):
        Settings(_env_file=None, app_env="production", verify_token="only-one-set")

    with pytest.raises(ValueError):
        Settings(
            _env_file=None,
            app_env="production",
            verify_token="v",
            meta_app_secret="s",
            whatsapp_access_token="t",
            whatsapp_phone_number_id="p",
            owner_whatsapp_number="919800000001",
            gemini_api_key="g",
            admin_api_key="a",
            dev_skip_signature=True,
        )
