from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO
import hashlib
import sqlite3
import db_split
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from PIL import Image

import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot as bot_module
import messenger_api
import waysgram_gifts
from messenger_api import build_messenger_router, init_messenger_storage
from telegram_mtproto import TelegramMTProtoGiftCatalog


class FakeBot:
    def __init__(self) -> None:
        self.token = "test-telegram-bot-token"
        self.messages: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


def run(coro):
    return asyncio.run(coro)


def test_preview_png() -> bytes:
    output = BytesIO()
    Image.new("RGBA", (16, 16), (40, 120, 220, 255)).save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "waysgram.sqlite3"
    monkeypatch.setattr(bot_module, "DATABASE_PATH", path)
    auth_store = bot_module.Store(path)
    auth_store.configure_otp_encryption(Fernet.generate_key().decode("ascii"))
    run(auth_store.init())
    run(bot_module.init_admin_storage())
    run(init_messenger_storage(path))
    fake_bot = FakeBot()
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
        )
    )
    return path, auth_store, fake_bot, app


def add_account(api_env, telegram_id: int, username: str = "") -> str:
    path, auth_store, _fake_bot, _app = api_env
    run(auth_store.upsert_user(telegram_id, telegram_id))
    run(auth_store.set_verified(telegram_id, True))
    number = run(auth_store.allocate_number(telegram_id))
    run(bot_module.ensure_account(telegram_id, number, username, f"User {telegram_id}"))
    return number


def add_session(path: Path, telegram_id: int, token: str) -> None:
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute(
            "INSERT INTO api_sessions(token_hash,telegram_id,expires_at,created_at) VALUES(?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), telegram_id, now + 3600, now),
        )


async def client_for(app):
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def test_authbot_code_login_creates_hashed_api_session(api_env) -> None:
    path, auth_store, fake_bot, app = api_env
    number = add_account(api_env, 81001, "alpha")
    add_account(api_env, 81002, "occupied")
    assert run(bot_module.health())["status"] == "online"

    async def scenario() -> None:
        async with await client_for(app) as client:
            denied = await client.get("/api/me")
            assert denied.status_code == 401

            requested = await client.post("/api/auth/request-code", json={"phone": number})
            assert requested.status_code == 200
            assert requested.json()["delivery"] == "AuthWaysGram_bot"
            assert len(fake_bot.messages) == 1
            assert fake_bot.messages[0][0] == 81001

            code, _remaining = await auth_store.latest_code(number)
            verified = await client.post(
                "/api/auth/verify-code",
                json={"phone": number, "code": code},
            )
            assert verified.status_code == 200
            payload = verified.json()
            token = payload["token"]
            assert payload["user"]["id"] == 81001
            assert payload["user"]["phone"] == number

            profile = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
            assert profile.status_code == 200
            assert profile.json()["username"] == "alpha"

            rename = await client.patch(
                "/api/me",
                headers={"Authorization": f"Bearer {token}"},
                json={"display_name": "Alpha Updated"},
            )
            assert rename.status_code == 200
            assert rename.json()["display_name"] == "Alpha Updated"

            updated_profile = await client.put(
                "/api/me",
                headers={"Authorization": f"Bearer {token}"},
                json={"display_name": "Alpha via PUT", "bio": "WaysGram profile"},
            )
            assert updated_profile.status_code == 200
            assert updated_profile.json()["display_name"] == "Alpha via PUT"
            assert updated_profile.json()["bio"] == "WaysGram profile"

            duplicate = await client.patch(
                "/api/me",
                headers={"Authorization": f"Bearer {token}"},
                json={"username": "occupied"},
            )
            assert duplicate.status_code == 409

            refreshed = await client.post(
                "/api/auth/refresh",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert refreshed.status_code == 200

            with db_split.sqlite_connect(path) as db:
                saved_hash = db.execute("SELECT token_hash FROM api_sessions").fetchone()[0]
            assert saved_hash == hashlib.sha256(token.encode()).hexdigest()
            assert saved_hash != token

            logged_out = await client.post(
                "/api/auth/logout",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert logged_out.status_code == 200
            expired = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
            assert expired.status_code == 401

    run(scenario())



def test_refresh_accepts_expired_sessions_only_within_grace(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 81021, "refresh_grace")
    tokens = {
        "one_day": "refresh-one-day-expired",
        "ten_days": "refresh-ten-days-expired",
        "active": "refresh-active-session",
        "untouched": "refresh-untouched-session",
    }
    now = int(time.time())
    for token in tokens.values():
        add_session(path, 81021, token)
    original_untouched_expiry = now + 7200
    with db_split.sqlite_connect(path) as db:
        db.executemany(
            "UPDATE api_sessions SET expires_at=? WHERE token_hash=?",
            [
                (now - 86400, hashlib.sha256(tokens["one_day"].encode()).hexdigest()),
                (now - 10 * 86400, hashlib.sha256(tokens["ten_days"].encode()).hexdigest()),
                (now + 1800, hashlib.sha256(tokens["active"].encode()).hexdigest()),
                (original_untouched_expiry, hashlib.sha256(tokens["untouched"].encode()).hexdigest()),
            ],
        )
        db.commit()

    async def scenario() -> None:
        async with await client_for(app) as client:
            one_day_headers = {"Authorization": f"Bearer {tokens['one_day']}"}
            # Ordinary requests must reject expired sessions without deleting
            # them during the refresh grace period.
            denied = await client.get("/api/me", headers=one_day_headers)
            assert denied.status_code == 401

            recovered = await client.post("/api/auth/refresh", headers=one_day_headers)
            assert recovered.status_code == 200
            assert recovered.json()["status"] == "refreshed"
            assert recovered.json()["expires_at"] >= int(time.time()) + messenger_api.SESSION_TTL - 1

            too_old = await client.post(
                "/api/auth/refresh",
                headers={"Authorization": f"Bearer {tokens['ten_days']}"},
            )
            assert too_old.status_code == 401
            assert too_old.json()["detail"] == "Сессия истекла или недействительна"

            active = await client.post(
                "/api/auth/refresh",
                headers={"Authorization": f"Bearer {tokens['active']}"},
            )
            assert active.status_code == 200

    run(scenario())

    with db_split.sqlite_connect(path) as db:
        expiries = {
            row[0]: row[1]
            for row in db.execute("SELECT token_hash,expires_at FROM api_sessions").fetchall()
        }
    assert expiries[hashlib.sha256(tokens["one_day"].encode()).hexdigest()] >= (
        int(time.time()) + messenger_api.SESSION_TTL - 1
    )
    assert expiries[hashlib.sha256(tokens["active"].encode()).hexdigest()] >= (
        int(time.time()) + messenger_api.SESSION_TTL - 1
    )
    assert expiries[hashlib.sha256(tokens["untouched"].encode()).hexdigest()] == original_untouched_expiry
    assert hashlib.sha256(tokens["ten_days"].encode()).hexdigest() not in expiries


def test_public_account_hides_malformed_virtual_phone_placeholders() -> None:
    account = {
        "telegram_id": 81008,
        "username": "placeholder",
        "display_name": "Placeholder",
        "avatar_media_id": "",
        "bio": "",
        "virtual_number": "+null",
        "stars": 0,
        "grams": 0,
    }
    result = messenger_api._public_account(account, include_phone=True)
    assert result["phone"] == ""

    account["virtual_number"] = "+427712345678"
    result = messenger_api._public_account(account, include_phone=True)
    assert result["phone"] == "+427712345678"


def test_me_recovers_assigned_number_when_account_value_is_unknown(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    user_id = 81009
    number = add_account(api_env, user_id, "number_recovery")
    add_session(path, user_id, "number-recovery-session")
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET virtual_number='Unknown' WHERE telegram_id=?", (user_id,))
        db.commit()

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/me",
                headers={"Authorization": "Bearer number-recovery-session"},
            )
            assert response.status_code == 200
            assert response.json()["phone"] == number

    run(scenario())

def test_new_account_gets_system_welcome_and_balance_notifications(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    run(bot_module.ensure_system_account())
    user_id = 81234
    number = add_account(api_env, user_id, "newbie")
    add_session(path, user_id, "system-welcome-session")

    with db_split.sqlite_connect(path) as db:
        system_account = db.execute(
            "SELECT virtual_number,username,display_name FROM accounts WHERE telegram_id=?",
            (bot_module.SYSTEM_ACCOUNT_ID,),
        ).fetchone()
        welcome = db.execute(
            """SELECT sender_telegram_id,recipient_telegram_id,body FROM messages
               WHERE sender_telegram_id=? AND recipient_telegram_id=?""",
            (bot_module.SYSTEM_ACCOUNT_ID, user_id),
        ).fetchall()

    assert system_account == ("+4277", "waysgram", "WaysGram")
    assert len(welcome) == 1
    assert welcome[0][0:2] == (bot_module.SYSTEM_ACCOUNT_ID, user_id)
    assert welcome[0][2].startswith("Привет 👋")
    assert "Добро пожаловать в WaysGram!" in welcome[0][2]
    assert "—" not in welcome[0][2]

    class FakeAdminMessage:
        def __init__(self, text: str):
            self.text = text
            self.from_user = SimpleNamespace(id=bot_module.ADMIN_ID)

        async def answer(self, *_args, **_kwargs):
            return None

    async def apply_credit(asset: str, amount: int) -> None:
        bot_module.ADMIN_INPUT[bot_module.ADMIN_ID] = ("credit", (asset, user_id))
        await bot_module.admin_text_input(FakeAdminMessage(str(amount)))

    try:
        run(apply_credit("stars", 125))
        run(apply_credit("grams", 7))
    finally:
        bot_module.ADMIN_INPUT.pop(bot_module.ADMIN_ID, None)

    with db_split.sqlite_connect(path) as db:
        notices = db.execute(
            """SELECT body FROM messages WHERE sender_telegram_id=? AND recipient_telegram_id=?
               ORDER BY id ASC""",
            (bot_module.SYSTEM_ACCOUNT_ID, user_id),
        ).fetchall()
        balances = db.execute(
            "SELECT stars,grams FROM accounts WHERE telegram_id=?",
            (user_id,),
        ).fetchone()

    assert len(notices) == 3
    assert "Начислено: +125 Stars" in notices[1][0]
    assert "Текущий баланс: 5125 Stars" in notices[1][0]
    assert "Начислено: +7 Gram" in notices[2][0]
    assert "Текущий баланс: 22 Gram" in notices[2][0]
    assert balances == (5125, 22)

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/conversations",
                headers={"Authorization": "Bearer system-welcome-session"},
            )
            assert response.status_code == 200
            conversations = response.json()["conversations"]
            system_chat = next(item for item in conversations if item["id"] == bot_module.SYSTEM_ACCOUNT_ID)
            assert system_chat["display_name"] == "WaysGram"
            assert system_chat["last_message"].startswith("Баланс пополнен!")

    run(scenario())

    run(bot_module.ensure_account(user_id, number, "newbie", "User 81234"))
    with db_split.sqlite_connect(path) as db:
        count = db.execute(
            "SELECT COUNT(*) FROM messages WHERE sender_telegram_id=? AND recipient_telegram_id=?",
            (bot_module.SYSTEM_ACCOUNT_ID, user_id),
        ).fetchone()[0]
    assert count == 3


def test_direct_message_long_poll_returns_new_message(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89201, "longpoll_sender")
    add_account(api_env, 89202, "longpoll_recipient")
    add_account(api_env, 89203, "longpoll_outsider")
    add_session(path, 89201, "longpoll-sender-session")
    add_session(path, 89202, "longpoll-recipient-session")
    add_session(path, 89203, "longpoll-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer longpoll-sender-session"}
            recipient = {"Authorization": "Bearer longpoll-recipient-session"}
            outsider = {"Authorization": "Bearer longpoll-outsider-session"}

            initial = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89202, "body": "initial"},
            )
            assert initial.status_code == 201
            initial_id = initial.json()["id"]

            sender_conversations = await client.get("/api/conversations", headers=sender)
            assert sender_conversations.status_code == 200
            assert sender_conversations.json()["conversations"][0]["unread_count"] == 0
            assert (await client.get("/api/events?after_id=0", headers=sender)).json()["events"] == []
            assert (await client.get("/api/events?after_id=0", headers=outsider)).json()["events"] == []

            initial_conversations = await client.get("/api/conversations", headers=recipient)
            assert initial_conversations.status_code == 200
            assert initial_conversations.json()["conversations"][0]["unread_count"] == 1

            event_cursor_response = await client.get("/api/events", headers=recipient)
            assert event_cursor_response.status_code == 200
            event_cursor = event_cursor_response.json()["latest_id"]
            pending_events = asyncio.create_task(
                client.get(
                    f"/api/events?after_id={event_cursor}&wait_seconds=20",
                    headers=recipient,
                )
            )
            pending = asyncio.create_task(
                client.get(
                    f"/api/messages?with=89201&after_id={initial_id}&wait_seconds=5",
                    headers=recipient,
                )
            )
            await asyncio.sleep(0.2)
            next_message = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89202, "body": "arrived during long poll"},
            )
            assert next_message.status_code == 201

            response = await asyncio.wait_for(pending, timeout=3)
            assert response.status_code == 200
            messages = response.json()["messages"]
            assert len(messages) == 1
            assert messages[0]["id"] == next_message.json()["id"]
            assert messages[0]["body"] == "arrived during long poll"

            event_response = await asyncio.wait_for(pending_events, timeout=2)
            assert event_response.status_code == 200
            assert any(
                event["kind"] == "new_message"
                and event["scope"] == "dm"
                and event["message_id"] == next_message.json()["id"]
                for event in event_response.json()["events"]
            )
            refreshed_conversations = await client.get("/api/conversations", headers=recipient)
            assert refreshed_conversations.json()["conversations"][0]["unread_count"] == 2
            assert (await client.get(
                f"/api/events?after_id={event_cursor}", headers=sender
            )).json()["events"] == []
            assert (await client.get(
                f"/api/events?after_id={event_cursor}", headers=outsider
            )).json()["events"] == []

            invalid_wait = await client.get(
                f"/api/messages?with=89201&after_id={next_message.json()['id']}&wait_seconds=21",
                headers=recipient,
            )
            assert invalid_wait.status_code == 422

    run(scenario())



 
 
 



def test_mentions_and_hashtag_search_support_chat_links(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89401, "link_sender")
    add_account(api_env, 89402, "find_me")
    add_session(path, 89401, "chat-links-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer chat-links-session"}
            mention = await client.get("/api/users?q=%40find_me", headers=headers)
            assert mention.status_code == 200
            assert any(user["username"] == "find_me" for user in mention.json()["users"])

            sent = await client.post(
                "/api/messages",
                headers=headers,
                json={"recipient_id": 89402, "body": "Hello @find_me #featurecheck"},
            )
            assert sent.status_code == 201

            hashtag = await client.get(
                "/api/messages/search?with=89402&q=%23featurecheck",
                headers=headers,
            )
            assert hashtag.status_code == 200
            assert hashtag.json()["count"] == 1
            assert hashtag.json()["messages"][0]["id"] == sent.json()["id"]

    run(scenario())


def test_message_waits_until_recipient_becomes_online(api_env) -> None:
    _path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89501, "online_sender")
    add_account(api_env, 89502, "online_recipient")
    add_session(_path, 89501, "online-sender-session")
    add_session(_path, 89502, "online-recipient-session")

    async def scenario() -> None:
        for startup_handler in app.router.on_startup:
            await startup_handler()
        try:
            async with await client_for(app) as client:
                sender = {"Authorization": "Bearer online-sender-session"}
                recipient = {"Authorization": "Bearer online-recipient-session"}
                headers = {**sender, "Idempotency-Key": "wait-online-message-key-01"}

                queued = await client.post(
                    "/api/messages/when-online",
                    headers=headers,
                    json={"recipient_id": 89502, "body": "send when I appear online"},
                )
                assert queued.status_code == 201
                assert queued.json()["status"] == "pending"
                assert queued.json()["trigger"] == "when_online"

                with db_split.sqlite_connect(_path) as db:
                    before_online_count = db.execute(
                        """SELECT COUNT(*) FROM messages
                           WHERE sender_telegram_id=? AND recipient_telegram_id=?""",
                        (89501, 89502),
                    ).fetchone()[0]
                assert before_online_count == 0

                # This authenticated request is the recipient's first online activity.
                profile = await client.get("/api/me", headers=recipient)
                assert profile.status_code == 200

                history = None
                for _ in range(12):
                    await asyncio.sleep(0.25)
                    response = await client.get("/api/messages?with=89501", headers=recipient)
                    assert response.status_code == 200
                    messages = response.json()["messages"]
                    if messages:
                        history = messages
                        break
                assert history is not None and len(history) == 1
                assert history[0]["body"] == "send when I appear online"
                assert history[0]["sender_id"] == 89501

                repeated = await client.post(
                    "/api/messages/when-online",
                    headers=headers,
                    json={"recipient_id": 89502, "body": "send when I appear online"},
                )
                assert repeated.status_code == 201
                assert repeated.json()["id"] == queued.json()["id"]

                pending = await client.post(
                    "/api/messages/when-online",
                    headers={**sender, "Idempotency-Key": "cancel-online-message-key"},
                    json={"recipient_id": 89502, "body": "cancel this online message"},
                )
                assert pending.status_code == 201
                cancelled = await client.delete(
                    f"/api/messages/when-online/{pending.json()['id']}",
                    headers=sender,
                )
                assert cancelled.status_code == 200
                assert cancelled.json()["status"] == "cancelled"
        finally:
            for shutdown_handler in reversed(app.router.on_shutdown):
                await shutdown_handler()

    run(scenario())


def test_recurring_scheduled_messages_keep_local_time_across_dst() -> None:
    zone_name = "Europe/Amsterdam"
    zone = ZoneInfo(zone_name)

    before_spring_dst = datetime(2026, 3, 28, 9, 15, tzinfo=zone)
    next_day = messenger_api._next_recurring_scheduled_timestamp(
        int(before_spring_dst.timestamp()),
        int(before_spring_dst.timestamp()) + 60,
        86400,
        zone_name,
    )
    spring_local = datetime.fromtimestamp(next_day, zone)
    assert (spring_local.month, spring_local.day, spring_local.hour, spring_local.minute) == (
        3, 29, 9, 15
    )
    assert spring_local.utcoffset() != before_spring_dst.utcoffset()

    before_autumn_dst = datetime(2026, 10, 24, 9, 15, tzinfo=zone)
    next_week = messenger_api._next_recurring_scheduled_timestamp(
        int(before_autumn_dst.timestamp()),
        int(before_autumn_dst.timestamp()) + 60,
        604800,
        zone_name,
    )
    autumn_local = datetime.fromtimestamp(next_week, zone)
    assert (autumn_local.month, autumn_local.day, autumn_local.hour, autumn_local.minute) == (
        10, 31, 9, 15
    )
    assert autumn_local.utcoffset() != before_autumn_dst.utcoffset()


def test_scheduled_messages_store_and_validate_iana_time_zone(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89301, "timezone_sender")
    add_account(api_env, 89302, "timezone_recipient")
    add_session(path, 89301, "timezone-sender-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer timezone-sender-session"}
            scheduled = await client.post(
                "/api/messages/schedule",
                headers=headers,
                json={
                    "recipient_id": 89302,
                    "body": "timezone reminder",
                    "scheduled_at": int(time.time()) + 60,
                    "repeat_interval_seconds": 86400,
                    "time_zone": "Europe/Amsterdam",
                },
            )
            assert scheduled.status_code == 201
            assert scheduled.json()["time_zone"] == "Europe/Amsterdam"

            listing = await client.get(
                "/api/messages/scheduled?with=89302",
                headers=headers,
            )
            assert listing.status_code == 200
            assert listing.json()["scheduled_messages"][0]["time_zone"] == "Europe/Amsterdam"

            invalid = await client.post(
                "/api/messages/schedule",
                headers=headers,
                json={
                    "recipient_id": 89302,
                    "body": "invalid timezone",
                    "scheduled_at": int(time.time()) + 60,
                    "repeat_interval_seconds": 0,
                    "time_zone": "Mars/Olympus_Mons",
                },
            )
            assert invalid.status_code == 400

            old_client = await client.post(
                "/api/messages/schedule",
                headers=headers,
                json={
                    "recipient_id": 89302,
                    "body": "legacy client timezone",
                    "scheduled_at": int(time.time()) + 60,
                    "repeat_interval_seconds": 0,
                },
            )
            assert old_client.status_code == 201
            assert old_client.json()["time_zone"] == "UTC"

    run(scenario())


def test_scheduled_direct_messages_send_once_and_can_be_cancelled(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89201, "schedule_sender")
    add_account(api_env, 89202, "schedule_recipient")
    add_session(path, 89201, "schedule-sender-session")
    add_session(path, 89202, "schedule-recipient-session")

    async def scenario() -> None:
        await app.router._startup()
        try:
            async with await client_for(app) as client:
                sender = {"Authorization": "Bearer schedule-sender-session"}
                due_at = int(time.time()) + 60
                headers = {
                    **sender,
                    "Idempotency-Key": "scheduled-message-test-001",
                }
                payload = {
                    "recipient_id": 89202,
                    "body": "**scheduled** message",
                    "scheduled_at": due_at,
                    "silent": True,
                }
                scheduled = await client.post(
                    "/api/messages/schedule",
                    headers=headers,
                    json=payload,
                )
                replay = await client.post(
                    "/api/messages/schedule",
                    headers=headers,
                    json=payload,
                )
                assert scheduled.status_code == 201
                assert scheduled.json()["status"] == "pending"
                assert replay.json()["id"] == scheduled.json()["id"]

                scheduled_id = scheduled.json()["id"]
                edit_url = f"/api/messages/scheduled/{scheduled_id}"
                new_time = due_at + 60
                assert (await client.patch(edit_url, headers={
                    "Authorization": "Bearer schedule-recipient-session",
                }, json={"scheduled_at": new_time})).status_code == 404
                for invalid_time in (True, due_at - 120, due_at + 31 * 86400):
                    assert (await client.patch(edit_url, headers=sender,
                                               json={"scheduled_at": invalid_time})).status_code == 400
                assert (await client.patch(edit_url, headers=sender, json={
                    "peer_id": 89201, "scheduled_at": new_time,
                })).status_code == 404
                edited = await client.patch(edit_url, headers=sender, json={
                    "peer_id": 89202, "scheduled_at": new_time,
                })
                assert edited.status_code == 200
                assert edited.json()["scheduled_at"] == new_time
                assert edited.json()["native_id"] == scheduled_id * 2
                assert edited.json()["body"] == payload["body"]
                assert edited.json()["silent"]
                listing = await client.get(
                    "/api/messages/scheduled?with=89202",
                    headers=sender,
                )
                assert listing.status_code == 200
                assert listing.json()["count"] == 1
                assert listing.json()["scheduled_messages"][0]["id"] == scheduled_id
                assert listing.json()["scheduled_messages"][0]["scheduled_at"] == new_time
                assert listing.json()["scheduled_messages"][0]["silent"]

                with db_split.sqlite_connect(path) as db:
                    db.execute(
                        "UPDATE scheduled_messages SET scheduled_at=? WHERE id=?",
                        (int(time.time()) - 1, scheduled_id),
                    )
                    db.commit()

                deadline = time.monotonic() + 4
                history = None
                while time.monotonic() < deadline:
                    history = await client.get(
                        "/api/messages?with=89202",
                        headers=sender,
                    )
                    if history.status_code == 200 and history.json()["messages"]:
                        break
                    await asyncio.sleep(0.1)
                assert history is not None and history.status_code == 200
                assert [item["body"] for item in history.json()["messages"]] == [
                    "**scheduled** message"
                ]

                listing_after_send = await client.get(
                    "/api/messages/scheduled?with=89202",
                    headers=sender,
                )
                assert listing_after_send.json()["count"] == 0

                second = await client.post(
                    "/api/messages/schedule",
                    headers=sender,
                    json={
                        "recipient_id": 89202,
                        "body": "cancel me",
                        "scheduled_at": int(time.time()) + 60,
                    },
                )
                assert second.status_code == 201
                cancelled = await client.delete(
                    f"/api/messages/scheduled/{second.json()['id']}",
                    headers=sender,
                )
                assert cancelled.status_code == 200
                assert cancelled.json()["status"] == "cancelled"

                with db_split.sqlite_connect(path) as db:
                    db.execute(
                        "UPDATE scheduled_messages SET scheduled_at=? WHERE id=?",
                        (int(time.time()) - 1, second.json()["id"]),
                    )
                    db.commit()

                await asyncio.sleep(1.2)
                after_cancel = await client.get(
                    "/api/messages?with=89202",
                    headers=sender,
                )
                assert [item["body"] for item in after_cancel.json()["messages"]] == [
                    "**scheduled** message"
                ]

                assert (await client.patch(edit_url, headers=sender, json={
                    "scheduled_at": int(time.time()) + 60,
                })).status_code == 404

                recurring = await client.post(
                    "/api/messages/schedule",
                    headers=sender,
                    json={
                        "recipient_id": 89202,
                        "body": "daily reminder",
                        "scheduled_at": int(time.time()) + 60,
                        "repeat_interval_seconds": 86400,
                        "silent": True,
                    },
                )
                assert recurring.status_code == 201
                assert recurring.json()["repeat_interval_seconds"] == 86400
                recurring_time = int(time.time()) + 120
                moved = await client.patch(
                    f"/api/messages/scheduled/{recurring.json()['id']}", headers=sender,
                    json={"peer_id": 89202, "scheduled_at": recurring_time},
                )
                assert moved.status_code == 200
                assert moved.json()["scheduled_at"] == recurring_time
                assert moved.json()["repeat_interval_seconds"] == 86400
                assert moved.json()["silent"]
                recurring_url = f"/api/messages/scheduled/{recurring.json()['id']}"
                for invalid in (None, True, 14 * 86400):
                    response = await client.patch(recurring_url, headers=sender, json={
                        "scheduled_at": recurring_time, "repeat_interval_seconds": invalid,
                    })
                    assert response.status_code == 400
                for repeat in (604800, 0, 86400):
                    response = await client.patch(recurring_url, headers=sender, json={
                        "scheduled_at": recurring_time, "repeat_interval_seconds": repeat,
                    })
                    assert response.status_code == 200
                    assert response.json()["repeat_interval_seconds"] == repeat
                    assert response.json()["silent"]
                with db_split.sqlite_connect(path) as db:
                    db.execute(
                        "UPDATE scheduled_messages SET scheduled_at=? WHERE id=?",
                        (int(time.time()) - 1, recurring.json()["id"]),
                    )
                    db.commit()

                deadline = time.monotonic() + 4
                recurring_history = None
                while time.monotonic() < deadline:
                    recurring_history = await client.get(
                        "/api/messages?with=89202",
                        headers=sender,
                    )
                    if recurring_history.status_code == 200 and len(
                        recurring_history.json()["messages"]
                    ) >= 2:
                        break
                    await asyncio.sleep(0.1)
                assert recurring_history is not None
                assert [item["body"] for item in recurring_history.json()["messages"]] == [
                    "**scheduled** message", "daily reminder"
                ]

                recurring_list = await client.get(
                    "/api/messages/scheduled?with=89202",
                    headers=sender,
                )
                assert recurring_list.status_code == 200
                assert recurring_list.json()["count"] == 1
                recurring_item = recurring_list.json()["scheduled_messages"][0]
                assert recurring_item["id"] == recurring.json()["id"]
                assert recurring_item["status"] == "pending"
                assert recurring_item["repeat_interval_seconds"] == 86400
                assert recurring_item["scheduled_at"] >= int(time.time()) + 86390

                recurring_cancel = await client.delete(
                    f"/api/messages/scheduled/{recurring.json()['id']}",
                    headers=sender,
                )
                assert recurring_cancel.status_code == 200
                with db_split.sqlite_connect(path) as db:
                    db.execute(
                        "UPDATE scheduled_messages SET scheduled_at=? WHERE id=?",
                        (int(time.time()) - 1, recurring.json()["id"]),
                    )
                    db.commit()
                await asyncio.sleep(1.2)
                final_history = await client.get(
                    "/api/messages?with=89202",
                    headers=sender,
                )
                assert len(final_history.json()["messages"]) == 2

                invalid_repeat = await client.post(
                    "/api/messages/schedule",
                    headers=sender,
                    json={
                        "recipient_id": 89202,
                        "body": "invalid repeat",
                        "scheduled_at": int(time.time()) + 60,
                        "repeat_interval_seconds": 3600,
                    },
                )
                assert invalid_repeat.status_code == 400

                too_soon = await client.post(
                    "/api/messages/schedule",
                    headers=sender,
                    json={
                        "recipient_id": 89202,
                        "body": "too soon",
                        "scheduled_at": int(time.time()) + 2,
                    },
                )
                assert too_soon.status_code == 400

                too_far = await client.post(
                    "/api/messages/schedule",
                    headers=sender,
                    json={
                        "recipient_id": 89202,
                        "body": "too far",
                        "scheduled_at": int(time.time()) + 31 * 24 * 60 * 60,
                    },
                )
                assert too_far.status_code == 400
        finally:
            await app.router._shutdown()

    run(scenario())


def test_direct_message_forward_preserves_origin_and_is_idempotent(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89301, "forward_original")
    add_account(api_env, 89302, "forward_sender")
    add_account(api_env, 89303, "forward_recipient")
    add_account(api_env, 89304, "forward_outsider")
    for user_id, token in (
        (89301, "forward-original-session"),
        (89302, "forward-sender-session"),
        (89303, "forward-recipient-session"),
        (89304, "forward-outsider-session"),
    ):
        add_session(path, user_id, token)

    async def scenario() -> None:
        async with await client_for(app) as client:
            original_sender = {"Authorization": "Bearer forward-original-session"}
            forward_sender = {"Authorization": "Bearer forward-sender-session"}
            recipient = {"Authorization": "Bearer forward-recipient-session"}
            outsider = {"Authorization": "Bearer forward-outsider-session"}

            original = await client.post(
                "/api/messages",
                headers=original_sender,
                json={"recipient_id": 89302, "body": "message to forward"},
            )
            assert original.status_code == 201
            message_id = original.json()["id"]

            forward_headers = {**forward_sender, "Idempotency-Key": "forward-once-key-0001"}
            forwarded = await client.post(
                f"/api/messages/{message_id}/forward",
                headers=forward_headers,
                json={"recipient_id": 89303},
            )
            assert forwarded.status_code == 201
            payload = forwarded.json()
            assert payload["body"] == "message to forward"
            assert payload["forwarded_from_telegram_id"] == 89301
            assert payload["forwarded_from_message_id"] == message_id

            repeated = await client.post(
                f"/api/messages/{message_id}/forward",
                headers=forward_headers,
                json={"recipient_id": 89303},
            )
            assert repeated.status_code == 201
            assert repeated.json()["id"] == payload["id"]

            denied = await client.post(
                f"/api/messages/{message_id}/forward",
                headers=outsider,
                json={"recipient_id": 89303},
            )
            assert denied.status_code == 404

            history = await client.get("/api/messages?with=89302", headers=recipient)
            assert history.status_code == 200
            forwarded_message = history.json()["messages"][-1]
            assert forwarded_message["id"] == payload["id"]
            assert forwarded_message["forwarded_from_telegram_id"] == 89301

    run(scenario())


def test_direct_messages_preserve_telegram_html_formatting(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89101, "format_sender")
    add_account(api_env, 89102, "format_recipient")
    add_session(path, 89101, "format-sender-session")
    add_session(path, 89102, "format-recipient-session")

    body = (
        "<b>bold</b> <i>italic</i> <u>underlined</u> "
        "<s>struck</s> <tg-spoiler>spoiler</tg-spoiler> <code>monospace</code> "
        "<blockquote>quoted text</blockquote> "
        "<pre>code block</pre> https://example.com/test"
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer format-sender-session"}
            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89102, "body": body},
            )
            assert sent.status_code == 201
            assert sent.json()["body"] == body

            history = await client.get("/api/messages?with=89102", headers=sender)
            assert history.status_code == 200
            assert history.json()["messages"][0]["body"] == body

            exported = await client.get("/api/messages/export?with=89102", headers=sender)
            assert exported.status_code == 200
            assert body in exported.json()["text"]

    run(scenario())

def test_direct_message_export_respects_private_visibility(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89001, "export_sender")
    add_account(api_env, 89002, "export_recipient")
    add_session(path, 89001, "export-sender-session")
    add_session(path, 89002, "export-recipient-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer export-sender-session"}
            recipient = {"Authorization": "Bearer export-recipient-session"}

            first = await client.post(
                "/api/messages", headers=sender,
                json={"recipient_id": 89002, "body": "visible sender message"},
            )
            second = await client.post(
                "/api/messages", headers=recipient,
                json={"recipient_id": 89001, "body": "hidden reply for sender"},
            )
            assert first.status_code == second.status_code == 201

            hidden = await client.delete(
                f"/api/messages/{second.json()['id']}?for=me",
                headers=sender,
            )
            assert hidden.status_code == 200

            sender_export = await client.get(
                "/api/messages/export?with=89002", headers=sender
            )
            recipient_export = await client.get(
                "/api/messages/export?with=89001", headers=recipient
            )
            assert sender_export.status_code == recipient_export.status_code == 200
            assert sender_export.json()["count"] == 1
            assert "visible sender message" in sender_export.json()["text"]
            assert "hidden reply for sender" not in sender_export.json()["text"]
            assert recipient_export.json()["count"] == 2
            assert "hidden reply for sender" in recipient_export.json()["text"]

            missing = await client.get(
                "/api/messages/export?with=89999", headers=sender
            )
            assert missing.status_code == 404

    run(scenario())


def test_clear_direct_message_history_only_hides_messages_for_current_account(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 88901, "clear_sender")
    add_account(api_env, 88902, "clear_recipient")
    add_session(path, 88901, "clear-sender-session")
    add_session(path, 88902, "clear-recipient-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer clear-sender-session"}
            recipient = {"Authorization": "Bearer clear-recipient-session"}

            first = await client.post(
                "/api/messages", headers=sender,
                json={"recipient_id": 88902, "body": "first message"},
            )
            second = await client.post(
                "/api/messages", headers=recipient,
                json={"recipient_id": 88901, "body": "second message"},
            )
            assert first.status_code == second.status_code == 201

            recipient_cursor = await client.get("/api/events", headers=recipient)
            sender_cursor = await client.get("/api/events", headers=sender)
            assert recipient_cursor.status_code == sender_cursor.status_code == 200

            cleared = await client.delete(
                "/api/conversations/88901/messages?for=me",
                headers=recipient,
            )
            assert cleared.status_code == 200
            assert cleared.json()["status"] == "cleared_for_me"
            assert cleared.json()["deleted_count"] == 2

            recipient_history = await client.get("/api/messages?with=88901", headers=recipient)
            sender_history = await client.get("/api/messages?with=88902", headers=sender)
            assert recipient_history.status_code == sender_history.status_code == 200
            assert recipient_history.json()["messages"] == []
            assert [item["body"] for item in sender_history.json()["messages"]] == [
                "first message", "second message"
            ]

            recipient_events = await client.get(
                f"/api/events?after_id={recipient_cursor.json()['latest_id']}",
                headers=recipient,
            )
            sender_events = await client.get(
                f"/api/events?after_id={sender_cursor.json()['latest_id']}",
                headers=sender,
            )
            assert any(event["kind"] == "clear_for_me"
                       for event in recipient_events.json()["events"])
            assert sender_events.json()["events"] == []

            cleared_again = await client.delete(
                "/api/conversations/88901/messages?for=me",
                headers=recipient,
            )
            assert cleared_again.status_code == 200
            assert cleared_again.json()["deleted_count"] == 0

            invalid = await client.delete(
                "/api/conversations/88901/messages?for=unknown",
                headers=recipient,
            )
            assert invalid.status_code == 400

    run(scenario())


def test_direct_message_delete_for_me_is_private_and_consistent(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 88801, "delete_sender")
    add_account(api_env, 88802, "delete_recipient")
    add_account(api_env, 88803, "delete_outsider")
    add_session(path, 88801, "delete-sender-session")
    add_session(path, 88802, "delete-recipient-session")
    add_session(path, 88803, "delete-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer delete-sender-session"}
            recipient = {"Authorization": "Bearer delete-recipient-session"}
            outsider = {"Authorization": "Bearer delete-outsider-session"}

            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 88802, "body": "private deletion check"},
            )
            assert sent.status_code == 201
            message_id = sent.json()["id"]

            pinned = await client.post(
                "/api/pins",
                headers=recipient,
                json={"scope": "dm", "peer_id": 88801, "message_id": message_id},
            )
            assert pinned.status_code == 200

            recipient_event_cursor = await client.get("/api/events", headers=recipient)
            sender_event_cursor = await client.get("/api/events", headers=sender)
            assert recipient_event_cursor.status_code == sender_event_cursor.status_code == 200

            hidden = await client.delete(
                f"/api/messages/{message_id}?for=me",
                headers=recipient,
            )
            assert hidden.status_code == 200
            assert hidden.json()["status"] == "hidden_for_me"

            recipient_events = await client.get(
                f"/api/events?after_id={recipient_event_cursor.json()['latest_id']}",
                headers=recipient,
            )
            sender_events = await client.get(
                f"/api/events?after_id={sender_event_cursor.json()['latest_id']}",
                headers=sender,
            )
            assert recipient_events.status_code == sender_events.status_code == 200
            assert any(event["kind"] == "delete_for_me"
                       for event in recipient_events.json()["events"])
            assert sender_events.json()["events"] == []

            recipient_history = await client.get("/api/messages?with=88801", headers=recipient)
            assert recipient_history.status_code == 200
            assert recipient_history.json()["messages"] == []

            recipient_search = await client.get(
                "/api/messages/search?with=88801&q=private",
                headers=recipient,
            )
            assert recipient_search.status_code == 200
            assert recipient_search.json()["messages"] == []

            recipient_conversations = await client.get("/api/conversations", headers=recipient)
            assert recipient_conversations.status_code == 200
            assert recipient_conversations.json()["conversations"] == []

            recipient_pins = await client.get(
                "/api/pins?scope=dm&peer_id=88801",
                headers=recipient,
            )
            assert recipient_pins.status_code == 200
            assert recipient_pins.json()["pinned_messages"] == []

            sender_history = await client.get("/api/messages?with=88802", headers=sender)
            assert sender_history.status_code == 200
            assert [item["body"] for item in sender_history.json()["messages"]] == [
                "private deletion check"
            ]

            sender_pins = await client.get(
                "/api/pins?scope=dm&peer_id=88802",
                headers=sender,
            )
            assert sender_pins.status_code == 200
            assert len(sender_pins.json()["pinned_messages"]) == 1

            outsider_delete = await client.delete(
                f"/api/messages/{message_id}?for=me",
                headers=outsider,
            )
            assert outsider_delete.status_code == 404

            invalid_mode = await client.delete(
                f"/api/messages/{message_id}?for=everyone",
                headers=recipient,
            )
            assert invalid_mode.status_code == 400

            delete_all = await client.delete(
                f"/api/messages/{message_id}?for=all",
                headers=recipient,
            )
            assert delete_all.status_code == 200
            assert delete_all.json()["status"] == "deleted_for_all"

            sender_after_all = await client.get("/api/messages?with=88802", headers=sender)
            assert sender_after_all.status_code == 200
            assert sender_after_all.json()["messages"] == []

    run(scenario())


def test_silent_direct_messages_skip_push_delivery(api_env, monkeypatch) -> None:
    _path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 88701, "silent_sender")
    add_account(api_env, 88702, "silent_recipient")
    add_session(_path, 88701, "silent-sender-session")
    add_session(_path, 88702, "silent-recipient-session")

    push_credential_checks: list[bool] = []

    def capture_push_setup():
        push_credential_checks.append(True)
        return None

    # deliver_push_notifications is a router-local helper. Observe its first
    # module-level dependency instead of trying to patch the closed-over helper.
    monkeypatch.setattr(messenger_api, "_firebase_service_account", capture_push_setup)

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer silent-sender-session"}
            silent = await client.post(
                "/api/messages",
                headers=headers,
                json={"recipient_id": 88702, "body": "quiet message", "silent": True},
            )
            assert silent.status_code == 201
            assert silent.json()["body"] == "quiet message"
            assert push_credential_checks == []

            normal = await client.post(
                "/api/messages",
                headers=headers,
                json={"recipient_id": 88702, "body": "normal message"},
            )
            assert normal.status_code == 201
            assert len(push_credential_checks) == 1

            invalid = await client.post(
                "/api/messages",
                headers=headers,
                json={"recipient_id": 88702, "body": "invalid flag", "silent": "true"},
            )
            assert invalid.status_code == 400

    run(scenario())


def test_direct_messages_and_channel_permissions(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 82001, "sender")
    add_account(api_env, 82002, "recipient")
    add_account(api_env, 82003, "occupied")
    add_session(path, 82001, "sender-session")
    add_session(path, 82002, "recipient-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer sender-session"}
            recipient = {"Authorization": "Bearer recipient-session"}

            dm_headers = {**sender, "Idempotency-Key": "direct-message-order-0001"}
            sent = await client.post(
                "/api/messages",
                headers=dm_headers,
                json={"recipient_id": 82002, "body": "test message"},
            )
            replay = await client.post(
                "/api/messages",
                headers=dm_headers,
                json={"recipient_id": 82002, "body": "test message"},
            )
            assert sent.status_code == 201
            assert sent.json()["status"] == "sent"
            assert sent.json()["sender_id"] == 82001
            assert replay.json()["id"] == sent.json()["id"]

            inbox = await client.get("/api/conversations", headers=recipient)
            assert inbox.status_code == 200
            conversation = inbox.json()["conversations"][0]
            assert conversation["id"] == 82001
            assert conversation["last_message_id"] == sent.json()["id"]
            assert conversation["unread_count"] == 1
            catchup = await client.get(
                f"/api/messages?with=82001&after_id={conversation['my_read_id']}", headers=recipient,
            )
            assert catchup.status_code == 200
            assert [m["id"] for m in catchup.json()["messages"]] == [sent.json()["id"]]

            changed_replay = await client.post(
                "/api/messages",
                headers=dm_headers,
                json={"recipient_id": 82002, "body": "different body"},
            )
            assert changed_replay.status_code == 409

            history = await client.get(
                "/api/messages?with=82002",
                headers=sender,
            )
            assert history.status_code == 200
            assert len(history.json()["messages"]) == 1
            assert history.json()["messages"][0]["body"] == "test message"

            second = await client.post(
                "/api/messages",
                headers={**sender, "Idempotency-Key": "direct-message-order-0002"},
                json={"recipient_id": 82002, "body": "second message"},
            )
            assert second.status_code == 201

            after_cursor = await client.get(
                f"/api/messages?with=82002&after_id={sent.json()['id']}",
                headers=sender,
            )
            assert [m["body"] for m in after_cursor.json()["messages"]] == ["second message"]

            before_cursor = await client.get(
                f"/api/messages?with=82002&before_id={second.json()['id']}",
                headers=sender,
            )
            assert [m["body"] for m in before_cursor.json()["messages"]] == ["test message"]

            invalid_cursors = await client.get(
                f"/api/messages?with=82002&after_id={sent.json()['id']}&before_id={second.json()['id']}",
                headers=sender,
            )
            assert invalid_cursors.status_code == 400

            conversations = await client.get("/api/conversations", headers=sender)
            assert conversations.status_code == 200
            latest_conversation = conversations.json()["conversations"][0]
            assert latest_conversation["id"] == 82002
            assert latest_conversation["last_sender_id"] == 82001
            assert latest_conversation["last_message"] == "second message"

            created = await client.post(
                "/api/channels",
                headers=sender,
                json={"username": "alpha_news", "title": "Alpha News"},
            )
            assert created.status_code == 201
            channel_id = created.json()["id"]

            initial_admins = await client.get(
                f"/api/channels/{channel_id}/admins",
                headers=sender,
            )
            assert initial_admins.status_code == 200
            assert initial_admins.json()["my_role"] == "owner"
            assert initial_admins.json()["admins"] == []

            channel_headers = {**sender, "Idempotency-Key": "channel-post-order-0001"}
            post = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=channel_headers,
                json={"body": "first post"},
            )
            post_replay = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=channel_headers,
                json={"body": "first post"},
            )
            assert post.status_code == 201
            assert post.json()["status"] == "published"
            assert post_replay.json()["id"] == post.json()["id"]

            forbidden = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=recipient,
                json={"body": "unauthorized post"},
            )
            assert forbidden.status_code == 403

            appointed = await client.post(
                f"/api/channels/{channel_id}/admins",
                headers=sender,
                json={"telegram_id": 82002},
            )
            assert appointed.status_code == 201

            listed_admins = await client.get(
                f"/api/channels/{channel_id}/admins",
                headers=recipient,
            )
            assert listed_admins.status_code == 200
            assert listed_admins.json()["my_role"] == "admin"
            assert listed_admins.json()["admins"][0]["telegram_id"] == 82002
            assert listed_admins.json()["admins"][0]["username"] == "recipient"

            admin_post = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=recipient,
                json={"body": "admin post"},
            )
            assert admin_post.status_code == 201

            denied_owner_action = await client.post(
                f"/api/channels/{channel_id}/admins",
                headers=recipient,
                json={"telegram_id": 82003},
            )
            assert denied_owner_action.status_code == 403

            removed = await client.delete(
                f"/api/channels/{channel_id}/admins/82002",
                headers=sender,
            )
            assert removed.status_code == 200

            admins_after_removal = await client.get(
                f"/api/channels/{channel_id}/admins",
                headers=sender,
            )
            assert admins_after_removal.status_code == 200
            assert admins_after_removal.json()["admins"] == []

            forbidden_again = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=recipient,
                json={"body": "after removal"},
            )
            assert forbidden_again.status_code == 403

            channel_history = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=recipient,
            )
            assert channel_history.status_code == 200
            assert len(channel_history.json()["messages"]) == 2
            assert channel_history.json()["messages"][0]["body"] == "first post"
            assert channel_history.json()["messages"][1]["body"] == "admin post"

            denied_delete = await client.delete(
                f"/api/channels/{channel_id}",
                headers=recipient,
            )
            assert denied_delete.status_code == 404
            owner_delete = await client.delete(
                f"/api/channels/{channel_id}",
                headers=sender,
            )
            assert owner_delete.status_code == 200
            remaining = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=sender,
            )
            assert remaining.status_code == 404

    run(scenario())


def test_image_upload_direct_message_and_private_download(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89001, "image_sender")
    add_account(api_env, 89002, "image_recipient")
    add_account(api_env, 89003, "image_intruder")
    add_session(path, 89001, "image-sender-session")
    add_session(path, 89002, "image-recipient-session")
    add_session(path, 89003, "image-intruder-session")

    image_buffer = BytesIO()
    Image.new("RGB", (4, 3), (30, 100, 180)).save(image_buffer, format="PNG")
    image_bytes = image_buffer.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer image-sender-session"}
            recipient = {"Authorization": "Bearer image-recipient-session"}
            intruder = {"Authorization": "Bearer image-intruder-session"}

            invalid = await client.post(
                "/api/media/images",
                headers={**sender, "Content-Type": "image/png"},
                content=b"not an image",
            )
            assert invalid.status_code == 415

            uploaded = await client.post(
                "/api/media/images",
                headers={**sender, "Content-Type": "image/png"},
                content=image_bytes,
            )
            assert uploaded.status_code == 201
            media = uploaded.json()
            assert len(media["id"]) == 32
            assert media["mime_type"] == "image/png"
            assert media["size_bytes"] > 0

            wrong_owner = await client.post(
                "/api/messages",
                headers=recipient,
                json={"recipient_id": 89001, "media_id": media["id"]},
            )
            assert wrong_owner.status_code == 404

            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89002, "media_id": media["id"]},
            )
            assert sent.status_code == 201
            assert sent.json()["body"] == "Изображение"
            assert sent.json()["media_id"] == media["id"]

            history = await client.get("/api/messages?with=89001", headers=recipient)
            assert history.status_code == 200
            assert history.json()["messages"][0]["media_id"] == media["id"]

            downloaded = await client.get(media["url"], headers=recipient)
            assert downloaded.status_code == 200
            assert downloaded.headers["content-type"].startswith("image/png")
            with Image.open(BytesIO(downloaded.content)) as normalized_image:
                assert normalized_image.size == (4, 3)
                assert normalized_image.convert("RGB").getpixel((0, 0)) == (30, 100, 180)

            denied = await client.get(media["url"], headers=intruder)
            assert denied.status_code == 404

    run(scenario())


def test_image_attachments_in_group_and_channel_messages(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89101, "media_owner")
    add_account(api_env, 89102, "media_member")
    add_account(api_env, 89103, "media_observer")
    add_session(path, 89101, "media-owner-session")
    add_session(path, 89102, "media-member-session")
    add_session(path, 89103, "media-observer-session")

    image_buffer = BytesIO()
    Image.new("RGB", (5, 4), (80, 140, 40)).save(image_buffer, format="JPEG")
    image_bytes = image_buffer.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer media-owner-session"}
            member = {"Authorization": "Bearer media-member-session"}
            observer = {"Authorization": "Bearer media-observer-session"}

            uploaded = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/jpeg"},
                content=image_bytes,
            )
            assert uploaded.status_code == 201
            media_id = uploaded.json()["id"]
            media_url = uploaded.json()["url"]

            group = await client.post(
                "/api/groups",
                headers=owner,
                json={"title": "Image group", "username": "image_group"},
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=owner,
                json={"telegram_id": 89102},
            )
            assert joined.status_code == 201

            group_post = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=owner,
                json={"media_id": media_id},
            )
            assert group_post.status_code == 201
            group_history = await client.get(
                f"/api/groups/{group_id}/messages",
                headers=member,
            )
            assert group_history.status_code == 200
            assert group_history.json()["messages"][0]["media_id"] == media_id

            member_download = await client.get(media_url, headers=member)
            assert member_download.status_code == 200
            with Image.open(BytesIO(member_download.content)) as decoded:
                assert decoded.size == (5, 4)

            group_denied = await client.get(media_url, headers=observer)
            assert group_denied.status_code == 404

            channel = await client.post(
                "/api/channels",
                headers=owner,
                json={"username": "image_channel", "title": "Image channel"},
            )
            assert channel.status_code == 201
            channel_id = channel.json()["id"]
            channel_post = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
                json={"media_id": media_id},
            )
            assert channel_post.status_code == 201
            channel_history = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=observer,
            )
            assert channel_history.status_code == 200
            assert channel_history.json()["messages"][0]["media_id"] == media_id
            channel_download = await client.get(media_url, headers=observer)
            assert channel_download.status_code == 200

    run(scenario())




def test_document_upload_attachment_and_private_download(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89201, "document_sender")
    add_account(api_env, 89202, "document_recipient")
    add_account(api_env, 89203, "document_intruder")
    add_session(path, 89201, "document-sender-session")
    add_session(path, 89202, "document-recipient-session")
    add_session(path, 89203, "document-intruder-session")

    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
    text_bytes = "WaysGram document\nsecond line\n".encode("utf-8")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer document-sender-session"}
            recipient = {"Authorization": "Bearer document-recipient-session"}
            intruder = {"Authorization": "Bearer document-intruder-session"}

            rejected_type = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "application/octet-stream", "X-Filename": "payload.exe"},
                content=b"MZ\\x00fake executable",
            )
            assert rejected_type.status_code == 415

            rejected_pdf = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "application/pdf", "X-Filename": "fake.pdf"},
                content=b"not a PDF document",
            )
            assert rejected_pdf.status_code == 415

            uploaded = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "application/pdf", "X-Filename": "project%20notes.pdf"},
                content=pdf_bytes,
            )
            assert uploaded.status_code == 201
            media = uploaded.json()
            assert media["mime_type"] == "application/pdf"
            assert media["name"] == "project notes.pdf"
            assert media["size_bytes"] == len(pdf_bytes)

            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89202, "media_id": media["id"]},
            )
            assert sent.status_code == 201
            assert sent.json()["body"] == "Документ: project notes.pdf"
            assert sent.json()["media_id"] == media["id"]
            assert sent.json()["media_type"] == "application/pdf"
            assert sent.json()["media_name"] == "project notes.pdf"

            history = await client.get("/api/messages?with=89201", headers=recipient)
            assert history.status_code == 200
            assert history.json()["messages"][0]["media_id"] == media["id"]
            assert history.json()["messages"][0]["media_type"] == "application/pdf"
            assert history.json()["messages"][0]["media_name"] == "project notes.pdf"

            downloaded = await client.get(media["url"], headers=recipient)
            assert downloaded.status_code == 200
            assert downloaded.headers["content-type"].startswith("application/pdf")
            assert downloaded.headers["content-disposition"].startswith("attachment;")
            assert "filename*=UTF-8''project%20notes.pdf" in downloaded.headers["content-disposition"]
            assert downloaded.content == pdf_bytes

            denied = await client.get(media["url"], headers=intruder)
            assert denied.status_code == 404

            text_upload = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "text/plain", "X-Filename": "summary.txt"},
                content=text_bytes,
            )
            assert text_upload.status_code == 201
            assert text_upload.json()["mime_type"] == "text/plain"
            text_download = await client.get(text_upload.json()["url"], headers=sender)
            assert text_download.status_code == 200
            assert text_download.headers["content-disposition"].startswith("attachment;")
            assert text_download.content == text_bytes

            archive_fixtures = [
                ("backup.rar", "application/vnd.rar", b"Rar!\x1a\x07\x00" + b"\x00" * 32),
                ("backup.7z", "application/x-7z-compressed", b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32),
                ("backup.tar", "application/x-tar", b"\x00" * 257 + b"ustar" + b"\x00" * 250),
                ("backup.gz", "application/gzip", b"\x1f\x8b\x08" + b"\x00" * 20),
                ("backup.bz2", "application/x-bzip2", b"BZh9" + b"\x00" * 20),
                ("backup.xz", "application/x-xz", b"\xfd7zXZ\x00" + b"\x00" * 20),
                ("backup.tar.gz", "application/gzip", b"\x1f\x8b\x08" + b"\x00" * 20),
            ]
            for archive_name, mime_type, archive_bytes in archive_fixtures:
                archive_upload = await client.post(
                    "/api/media/documents",
                    headers={
                        **sender,
                        "Content-Type": mime_type,
                        "X-Filename": archive_name,
                    },
                    content=archive_bytes,
                )
                assert archive_upload.status_code == 201, archive_name
                archive_media = archive_upload.json()
                assert archive_media["mime_type"] == mime_type
                assert archive_media["name"] == archive_name
                archive_download = await client.get(archive_media["url"], headers=sender)
                assert archive_download.status_code == 200, archive_name
                assert archive_download.content == archive_bytes, archive_name

            invalid_rar = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "application/vnd.rar", "X-Filename": "broken.rar"},
                content=b"not a RAR archive",
            )
            assert invalid_rar.status_code == 415

    run(scenario())

def test_utf8_documents_keep_exact_bytes_across_upload_download_and_forward(api_env) -> None:
    path, _store, _bot, app = api_env
    for uid in (96801, 96802, 96803):
        add_account(api_env, uid, f"byte_file_{uid}")
        add_session(path, uid, f"byte-file-{uid}")

    # Preserve BOM, different newline styles, non-normalized Unicode and emoji.
    fixtures = [
        ("notes.txt", "text/plain", b"\xef\xbb\xbf" + "Cafe\u0301\r\nмир 😀\nlast\r".encode("utf-8")),
        ("data.csv", "text/csv", b"\xef\xbb\xbf" + "name,value\r\n\u00c9lodie,7\r\n".encode("utf-8")),
        ("plain.txt", "text/plain", "Cafe\u0301\r\nend\n".encode("utf-8")),
    ]

    async def scenario() -> None:
        headers = lambda uid: {"Authorization": f"Bearer byte-file-{uid}"}
        async with await client_for(app) as client:
            for filename, mime, original in fixtures:
                result = await client.post("/api/media/documents", headers={**headers(96801),
                                          "Content-Type": mime, "X-Filename": filename}, content=original)
                assert result.status_code == 201, result.text
                asset = result.json()
                assert asset["mime_type"] == mime and asset["size_bytes"] == len(original)
                assert (await client.get(asset["url"], headers=headers(96802))).status_code == 404
                assert (await client.get(asset["url"], headers=headers(96801))).content == original
                message = await client.post("/api/messages", headers=headers(96801),
                                            json={"recipient_id": 96802, "media_id": asset["id"], "silent": True})
                assert message.status_code == 201, message.text
                received = await client.get(asset["url"], headers=headers(96802))
                assert received.status_code == 200
                assert received.headers["content-disposition"].startswith("attachment;")
                assert hashlib.sha256(received.content).digest() == hashlib.sha256(original).digest()
                part = await client.get(asset["url"], headers={**headers(96802), "Range": "bytes=0-4"})
                assert part.status_code == 206 and part.content == original[:5]
                assert part.headers["content-range"] == f"bytes 0-4/{len(original)}"
                copied = await client.post("/api/forward", headers=headers(96802), json={
                    "source_scope": "dm", "source_peer_id": 96801,
                    "target_scope": "dm", "target_peer_id": 96803,
                    "message_ids": [message.json()["id"]], "silent": True})
                assert copied.status_code == 201, copied.text
                assert copied.json()["messages"][0]["media_id"] == asset["id"]
                assert (await client.get(asset["url"], headers=headers(96803))).content == original
            # Validation has not been weakened by byte-preserving storage.
            for body in (b"bad\xff", b"hello\x00world", b"hello\x01world", b"\xef\xbb\xbf\x00"):
                rejected = await client.post("/api/media/documents", headers={**headers(96801),
                                               "Content-Type": "text/plain", "X-Filename": "bad.txt"}, content=body)
                assert rejected.status_code == 415
            mismatch = await client.post("/api/media/documents", headers={**headers(96801),
                                          "Content-Type": "text/csv", "X-Filename": "notes.txt"}, content=b"valid")
            assert mismatch.status_code == 415
    run(scenario())


def test_uncompressed_image_attachment_preserves_original_bytes(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89301, "uncompressed_sender")
    add_account(api_env, 89302, "uncompressed_intruder")
    add_session(path, 89301, "uncompressed-sender-session")
    add_session(path, 89302, "uncompressed-intruder-session")

    fixtures = []
    for extension, image_format, mime_type in (
        (".jpg", "JPEG", "image/jpeg"),
        (".png", "PNG", "image/png"),
        (".webp", "WEBP", "image/webp"),
    ):
        buffer = BytesIO()
        Image.new("RGB", (7, 5), (17, 81, 149)).save(buffer, format=image_format)
        fixtures.append((f"original{extension}", mime_type, buffer.getvalue()))

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer uncompressed-sender-session"}
            intruder = {"Authorization": "Bearer uncompressed-intruder-session"}

            for filename, mime_type, original_bytes in fixtures:
                uploaded = await client.post(
                    "/api/media/documents",
                    headers={
                        **sender,
                        "Content-Type": mime_type,
                        "X-Filename": filename,
                    },
                    content=original_bytes,
                )
                assert uploaded.status_code == 201, filename
                media = uploaded.json()
                assert media["mime_type"] == mime_type
                assert media["media_kind"] == "document"
                assert media["size_bytes"] == len(original_bytes)
                downloaded = await client.get(media["url"], headers=sender)
                assert downloaded.status_code == 200
                assert downloaded.content == original_bytes

            rejected = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "image/jpeg",
                    "X-Filename": "broken.jpg",
                },
                content=b"not an image",
            )
            assert rejected.status_code == 415

            denied = await client.get(media["url"], headers=intruder)
            assert denied.status_code == 404

    run(scenario())


def test_image_documents_keep_identity_in_chats_forwards_and_shared_media(api_env) -> None:
    path, _, _, app = api_env
    for uid in (96701, 96702, 96703):
        add_account(api_env, uid, f"image_file_{uid}")
        add_session(path, uid, f"image-file-{uid}")
    buf = BytesIO()
    Image.new("RGB", (13, 7), (14, 45, 81)).save(buf, format="PNG", compress_level=0)
    original = buf.getvalue()

    async def scenario() -> None:
        headers = lambda uid: {"Authorization": f"Bearer image-file-{uid}"}
        async with await client_for(app) as client:
            upload = await client.post("/api/media/documents", headers={**headers(96701),
                                       "Content-Type": "image/png", "X-Filename": "original.png"}, content=original)
            assert upload.status_code == 201, upload.text
            media = upload.json()
            assert media["media_kind"] == "document" and media["size_bytes"] == len(original)
            media_id = media["id"]
            photo = await client.post("/api/media/images", headers={**headers(96701),
                                      "Content-Type": "image/png"}, content=original)
            assert photo.status_code == 201
            photo_id = photo.json()["id"]
            assert (await client.get(media["url"], headers=headers(96703))).status_code == 404

            group = await client.post("/api/groups", headers=headers(96701), json={"title": "File group"})
            gid = group.json()["id"]
            assert (await client.post(f"/api/groups/{gid}/members", headers=headers(96701),
                                      json={"telegram_id": 96702})).status_code == 201
            channel = await client.post("/api/channels", headers=headers(96701), json={"title": "File channel", "is_public": False})
            cid = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=headers(96702),
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            paths = [("dm", 96702, "/api/messages", {"recipient_id": 96702}),
                     ("group", gid, f"/api/groups/{gid}/messages", {}),
                     ("channel", cid, f"/api/channels/{cid}/messages", {})]
            for scope, peer, path, params in paths:
                result = await client.post(path, headers=headers(96701), json={**params, "media_id": media_id, "silent": True})
                assert result.status_code == 201, result.text
                assert result.json()["media_kind"] == "document" and result.json()["body"] == "Документ: original.png"
                mid = result.json()["id"]
                history_path = "/api/messages?with=96701" if scope == "dm" else path
                history = await client.get(history_path, headers=headers(96702))
                row = next(m for m in history.json()["messages"] if m["id"] == mid)
                assert row["media_kind"] == "document" and row["media_name"] == "original.png"
                assert (await client.get(media["url"], headers=headers(96702))).content == original
                for kind, expected in (("document", 1), ("image", 0)):
                    filtered = await client.get("/api/media/shared", headers=headers(96701),
                                                params={"scope": scope, "peer_id": peer, "kind": kind})
                    assert filtered.status_code == 200 and filtered.json()["count"] == expected
                    if expected:
                        assert filtered.json()["media"][0]["media_kind"] == "document"
                forward = await client.post("/api/forward", headers=headers(96701), json={
                    "source_scope": scope, "source_peer_id": peer, "target_scope": "dm", "target_peer_id": 96703,
                    "message_ids": [mid], "silent": True})
                assert forward.status_code == 201, forward.text
                assert forward.json()["messages"][0]["media_kind"] == "document"
                assert (await client.get(media["url"], headers=headers(96703))).content == original
            control = await client.post("/api/messages", headers=headers(96701),
                                        json={"recipient_id": 96702, "media_id": photo_id, "silent": True})
            assert control.status_code == 201 and control.json()["media_kind"] == ""
            assert control.json()["body"] == "Изображение"
            for kind in ("image", "document"):
                filtered = await client.get("/api/media/shared", headers=headers(96701),
                                            params={"scope": "dm", "peer_id": 96702, "kind": kind})
                assert filtered.json()["count"] == 1
    run(scenario())


def test_voice_message_transcription_requires_key_checks_access_and_caches(api_env, monkeypatch) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89411, "transcription_sender")
    add_account(api_env, 89412, "transcription_recipient")
    add_account(api_env, 89413, "transcription_intruder")
    add_session(path, 89411, "transcription-sender-session")
    add_session(path, 89412, "transcription-recipient-session")
    add_session(path, 89413, "transcription-intruder-session")

    audio_bytes = b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer transcription-sender-session"}
            recipient = {"Authorization": "Bearer transcription-recipient-session"}
            intruder = {"Authorization": "Bearer transcription-intruder-session"}

            uploaded = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "audio/mp4", "X-Filename": "voice.m4a", "X-Media-Kind": "voice"},
                content=audio_bytes,
            )
            assert uploaded.status_code == 201
            media_id = uploaded.json()["id"]

            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 89412, "media_id": media_id, "body": "Голосовое сообщение"},
            )
            assert sent.status_code == 201

            monkeypatch.delenv("OPENAI_API_KEY", raising=False)
            no_key = await client.post(
                f"/api/media/{media_id}/transcription",
                headers=recipient,
            )
            assert no_key.status_code == 503

            monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
            original_post = httpx.AsyncClient.post
            calls = []

            async def fake_post(self, url, *args, **kwargs):
                if str(url).startswith("https://api.openai.com/v1/audio/transcriptions"):
                    calls.append({"url": str(url), "kwargs": kwargs})
                    return httpx.Response(
                        200,
                        json={"text": "Привет, это тестовая расшифровка."},
                        request=httpx.Request("POST", str(url)),
                    )
                return await original_post(self, url, *args, **kwargs)

            monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

            denied = await client.post(
                f"/api/media/{media_id}/transcription",
                headers=intruder,
            )
            assert denied.status_code == 404
            assert calls == []

            first = await client.post(
                f"/api/media/{media_id}/transcription",
                headers=recipient,
            )
            assert first.status_code == 200
            assert first.json()["text"] == "Привет, это тестовая расшифровка."
            assert first.json()["model"] == "gpt-transcribe"
            assert first.json()["cached"] is False
            assert len(calls) == 1
            assert calls[0]["kwargs"]["data"]["model"] == "gpt-transcribe"
            assert calls[0]["kwargs"]["files"]["file"][2] == "audio/mp4"
            assert calls[0]["kwargs"]["headers"]["Authorization"] == "Bearer test-openai-key"

            second = await client.post(
                f"/api/media/{media_id}/transcription",
                headers=recipient,
            )
            assert second.status_code == 200
            assert second.json()["text"] == first.json()["text"]
            assert second.json()["cached"] is True
            assert len(calls) == 1

            wrong_type = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "text/plain", "X-Filename": "not-audio.txt"},
                content=b"not audio",
            )
            assert wrong_type.status_code == 201
            rejected = await client.post(
                f"/api/media/{wrong_type.json()['id']}/transcription",
                headers=sender,
            )
            assert rejected.status_code == 415

    run(scenario())


def test_personal_media_storage_lists_usage_and_deletes_only_unreferenced_files(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89311, "storage_owner")
    add_account(api_env, 89312, "storage_recipient")
    add_account(api_env, 89313, "storage_intruder")
    add_session(path, 89311, "storage-owner-session")
    add_session(path, 89312, "storage-recipient-session")
    add_session(path, 89313, "storage-intruder-session")

    document_bytes = b"WaysGram cloud storage test document\n"
    attached_bytes = b"Attached media must remain available\n"

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer storage-owner-session"}
            recipient = {"Authorization": "Bearer storage-recipient-session"}
            intruder = {"Authorization": "Bearer storage-intruder-session"}

            orphan_upload = await client.post(
                "/api/media/documents",
                headers={**owner, "Content-Type": "text/plain", "X-Filename": "orphan.txt"},
                content=document_bytes,
            )
            attached_upload = await client.post(
                "/api/media/documents",
                headers={**owner, "Content-Type": "text/plain", "X-Filename": "attached.txt"},
                content=attached_bytes,
            )
            assert orphan_upload.status_code == 201
            assert attached_upload.status_code == 201
            orphan_id = orphan_upload.json()["id"]
            attached_id = attached_upload.json()["id"]

            sent = await client.post(
                "/api/messages",
                headers=owner,
                json={"recipient_id": 89312, "media_id": attached_id},
            )
            assert sent.status_code == 201

            storage = await client.get("/api/media/storage", headers=owner)
            assert storage.status_code == 200
            payload = storage.json()
            assert payload["total_files"] == 2
            assert payload["used_bytes"] == len(document_bytes) + len(attached_bytes)
            assert payload["quota_bytes"] >= payload["used_bytes"]
            records = {item["id"]: item for item in payload["files"]}
            assert records[orphan_id]["can_delete"] is True
            assert records[orphan_id]["message_references"] == 0
            assert records[attached_id]["can_delete"] is False
            assert records[attached_id]["message_references"] == 1

            outsider = await client.get("/api/media/storage", headers=intruder)
            assert outsider.status_code == 200
            assert outsider.json()["total_files"] == 0

            blocked_delete = await client.delete(
                f"/api/media/storage/{attached_id}",
                headers=owner,
            )
            assert blocked_delete.status_code == 409

            denied_delete = await client.delete(
                f"/api/media/storage/{orphan_id}",
                headers=intruder,
            )
            assert denied_delete.status_code == 404

            deleted = await client.delete(
                f"/api/media/storage/{orphan_id}",
                headers=owner,
            )
            assert deleted.status_code == 200
            assert deleted.json()["freed_bytes"] == len(document_bytes)

            after_delete = await client.get("/api/media/storage", headers=owner)
            assert after_delete.status_code == 200
            assert after_delete.json()["total_files"] == 1
            assert after_delete.json()["used_bytes"] == len(attached_bytes)
            saved_chat_file = await client.get(attached_upload.json()["url"], headers=recipient)
            assert saved_chat_file.status_code == 200
            assert saved_chat_file.content == attached_bytes

            missing = await client.get(orphan_upload.json()["url"], headers=owner)
            assert missing.status_code == 404

    run(scenario())


def test_gift_purchase_is_idempotent_and_transfer_updates_inventory(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 83001, "buyer")
    add_account(api_env, 83002, "receiver")
    add_session(path, 83001, "buyer-session")
    add_session(path, 83002, "receiver-session")
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET grams=100 WHERE telegram_id=83001")
        db.execute(
            "INSERT INTO gift_catalog(name,price_grams,supply,created_at) VALUES('Test Gift',50,1,?)",
            (int(time.time()),),
        )

    async def scenario() -> None:
        async with await client_for(app) as client:
            buyer = {"Authorization": "Bearer buyer-session"}
            receiver = {"Authorization": "Bearer receiver-session"}
            headers = {**buyer, "Idempotency-Key": "gift-purchase-order-0001"}

            first = await client.post(
                "/api/gifts/1/purchase",
                headers=headers,
                json={},
            )
            second = await client.post(
                "/api/gifts/1/purchase",
                headers=headers,
                json={},
            )
            assert first.status_code == 201
            assert second.status_code == 201
            assert first.json()["gift"]["serial_number"] == second.json()["gift"]["serial_number"]
            assert first.json()["grams_balance"] == 50

            wallet = await client.get("/api/me/wallet", headers=buyer)
            assert wallet.json()["grams"] == 50

            serial = first.json()["gift"]["serial_number"]
            transfer_headers = {**buyer, "Idempotency-Key": "gift-transfer-order-0001"}
            transfer_body = {"serial_number": serial, "recipient": "receiver"}
            transferred = await client.post(
                "/api/gifts/transfer",
                headers=transfer_headers,
                json=transfer_body,
            )
            transfer_replay = await client.post(
                "/api/gifts/transfer",
                headers=transfer_headers,
                json=transfer_body,
            )
            assert transferred.status_code == 200
            assert transfer_replay.json() == transferred.json()
            assert transferred.json()["to_user_id"] == 83002
            assert transferred.json()["to_username"] == "receiver"

            buyer_inventory = await client.get("/api/me/gifts", headers=buyer)
            receiver_inventory = await client.get("/api/me/gifts", headers=receiver)
            assert buyer_inventory.json()["gifts"] == []
            assert receiver_inventory.json()["gifts"][0]["serial_number"] == serial
            history = await client.get("/api/me/gifts/transactions", headers=buyer)
            assert history.status_code == 200
            assert history.json()["transactions"][0]["to_username"] == "receiver"

            with db_split.sqlite_connect(path) as db:
                supply = db.execute("SELECT supply FROM gift_catalog WHERE id=1").fetchone()[0]
                transaction_count = db.execute("SELECT COUNT(*) FROM economy_transactions WHERE reason='gift_purchase:1'").fetchone()[0]
                gift_history_count = db.execute("SELECT COUNT(*) FROM gift_transactions WHERE serial_number=?", (serial,)).fetchone()[0]
            assert supply == 0
            assert transaction_count == 1
            assert gift_history_count == 2

    run(scenario())



def test_system_gift_auction_refunds_outbid_user_and_settles_winner(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 84001, "first_bidder")
    add_account(api_env, 84002, "second_bidder")
    add_session(path, 84001, "first-bidder-session")
    add_session(path, 84002, "second-bidder-session")
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET stars=200 WHERE telegram_id IN (84001,84002)")
        db.execute(
            "INSERT INTO gift_catalog(name,price_grams,supply,created_at) VALUES('Auction Gift',40,0,?)",
            (now,),
        )
        db.execute(
            """INSERT INTO gift_auctions
               (gift_id,gift_name,starting_bid,current_bid,status,starts_at,ends_at,created_by,created_at)
               VALUES(1,'Auction Gift',50,0,'active',?,?,999,?)""",
            (now - 1, now + 3600, now),
        )

    async def scenario() -> None:
        async with await client_for(app) as client:
            first = {"Authorization": "Bearer first-bidder-session"}
            second = {"Authorization": "Bearer second-bidder-session"}

            first_bid = await client.post(
                "/api/auctions/1/bid",
                headers=first,
                json={"amount": 50},
            )
            assert first_bid.status_code == 201
            assert first_bid.json()["stars_balance"] == 150

            second_bid = await client.post(
                "/api/auctions/1/bid",
                headers=second,
                json={"amount": 80},
            )
            assert second_bid.status_code == 201
            assert second_bid.json()["stars_balance"] == 120

            too_low = await client.post(
                "/api/auctions/1/bid",
                headers=first,
                json={"amount": 80},
            )
            assert too_low.status_code == 409
            assert "Минимальная следующая ставка" in too_low.json()["detail"]

            with db_split.sqlite_connect(path) as db:
                first_balance = db.execute(
                    "SELECT stars FROM accounts WHERE telegram_id=84001"
                ).fetchone()[0]
                second_balance = db.execute(
                    "SELECT stars FROM accounts WHERE telegram_id=84002"
                ).fetchone()[0]
            assert first_balance == 200
            assert second_balance == 120

            # A new high bid refunds the previous leader and escrows only the current bid.
            third_bid = await client.post(
                "/api/auctions/1/bid",
                headers=first,
                json={"amount": 100},
            )
            assert third_bid.status_code == 201
            assert third_bid.json()["stars_balance"] == 100

            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "UPDATE gift_auctions SET ends_at=? WHERE id=1",
                    (int(time.time()) - 1,),
                )

            auctions = await client.get("/api/auctions", headers=first)
            assert auctions.status_code == 200
            assert auctions.json()["auctions"][0]["status"] == "ended"

            with db_split.sqlite_connect(path) as db:
                first_balance = db.execute(
                    "SELECT stars FROM accounts WHERE telegram_id=84001"
                ).fetchone()[0]
                second_balance = db.execute(
                    "SELECT stars FROM accounts WHERE telegram_id=84002"
                ).fetchone()[0]
                winner = db.execute(
                    "SELECT owner_telegram_id,gift_name FROM user_gifts"
                ).fetchone()
                auction_status = db.execute(
                    "SELECT status FROM gift_auctions WHERE id=1"
                ).fetchone()[0]
            assert first_balance == 100
            assert second_balance == 200
            assert winner == (84001, "Auction Gift")
            assert auction_status == "ended"

    run(scenario())


def test_group_and_channel_long_poll_return_incremental_messages(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89301, "timeline_owner")
    add_account(api_env, 89302, "timeline_member")
    add_session(path, 89301, "timeline-owner-session")
    add_session(path, 89302, "timeline-member-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer timeline-owner-session"}
            member = {"Authorization": "Bearer timeline-member-session"}

            group = await client.post(
                "/api/groups",
                headers=owner,
                json={"title": "Long poll group", "username": "longpoll_group"},
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=owner,
                json={"telegram_id": 89302},
            )
            assert joined.status_code == 201

            empty_group = await client.get(f"/api/groups/{group_id}/messages", headers=member)
            assert empty_group.status_code == 200
            assert empty_group.json()["messages"] == []

            group_initial = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=owner,
                json={"body": "group initial"},
            )
            assert group_initial.status_code == 201
            group_event_cursor_response = await client.get("/api/events", headers=member)
            assert group_event_cursor_response.status_code == 200
            group_event_cursor = group_event_cursor_response.json()["latest_id"]
            group_events_pending = asyncio.create_task(
                client.get(
                    f"/api/events?after_id={group_event_cursor}&wait_seconds=20",
                    headers=member,
                )
            )
            group_pending = asyncio.create_task(
                client.get(
                    f"/api/groups/{group_id}/messages?after_id={group_initial.json()['id']}&wait_seconds=5",
                    headers=member,
                )
            )
            await asyncio.sleep(0.2)
            group_next = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=owner,
                json={"body": "group arrived"},
            )
            group_response = await asyncio.wait_for(group_pending, timeout=3)
            assert group_response.status_code == 200
            assert [item["body"] for item in group_response.json()["messages"]] == ["group arrived"]
            assert group_next.status_code == 201
            group_event_response = await asyncio.wait_for(group_events_pending, timeout=3)
            assert any(
                event["kind"] == "new_message"
                and event["scope"] == "group"
                and event["chat_id"] == group_id
                for event in group_event_response.json()["events"]
            )
            group_rows = await client.get("/api/groups", headers=member)
            assert group_rows.json()["groups"][0]["unread_count"] == 2

            channel = await client.post(
                "/api/channels",
                headers=owner,
                json={"username": "longpoll_channel", "title": "Long poll channel"},
            )
            assert channel.status_code == 201
            channel_id = channel.json()["id"]

            empty_channel = await client.get(f"/api/channels/{channel_id}/messages", headers=owner)
            assert empty_channel.status_code == 200
            assert empty_channel.json()["messages"] == []

            channel_initial = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
                json={"body": "channel initial"},
            )
            assert channel_initial.status_code == 201
            channel_event_cursor_response = await client.get("/api/events", headers=member)
            assert channel_event_cursor_response.status_code == 200
            channel_event_cursor = channel_event_cursor_response.json()["latest_id"]
            channel_events_pending = asyncio.create_task(
                client.get(
                    f"/api/events?after_id={channel_event_cursor}&wait_seconds=20",
                    headers=member,
                )
            )
            channel_pending = asyncio.create_task(
                client.get(
                    f"/api/channels/{channel_id}/messages?after_id={channel_initial.json()['id']}&wait_seconds=5",
                    headers=member,
                )
            )
            await asyncio.sleep(0.2)
            channel_next = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
                json={"body": "channel arrived"},
            )
            channel_response = await asyncio.wait_for(channel_pending, timeout=3)
            assert channel_response.status_code == 200
            assert [item["body"] for item in channel_response.json()["messages"]] == ["channel arrived"]
            assert channel_next.status_code == 201
            channel_event_response = await asyncio.wait_for(channel_events_pending, timeout=3)
            assert any(
                event["kind"] == "new_message"
                and event["scope"] == "channel"
                and event["chat_id"] == channel_id
                for event in channel_event_response.json()["events"]
            )
            channel_rows = await client.get("/api/channels", headers=member)
            channel_item = next(
                item for item in channel_rows.json()["channels"]
                if item["id"] == channel_id
            )
            assert channel_item["unread_count"] == 2

    run(scenario())


def test_group_creation_roles_membership_and_messages(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 85001, "group_owner")
    add_account(api_env, 85002, "group_admin")
    add_account(api_env, 85003, "group_guest")
    add_session(path, 85001, "group-owner-session")
    add_session(path, 85002, "group-admin-session")
    add_session(path, 85003, "group-guest-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer group-owner-session"}
            admin = {"Authorization": "Bearer group-admin-session"}
            guest = {"Authorization": "Bearer group-guest-session"}

            created = await client.post(
                "/api/groups",
                headers=owner,
                json={"title": "WaysGram Test Group", "username": "waysgram_test", "description": "Group API test"},
            )
            assert created.status_code == 201
            group_id = created.json()["id"]

            denied = await client.get(f"/api/groups/{group_id}", headers=guest)
            assert denied.status_code == 403

            joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=owner,
                json={"username": "group_admin"},
            )
            assert joined.status_code == 201
            assert joined.json()["joined"] is True

            promoted = await client.post(
                f"/api/groups/{group_id}/admins",
                headers=owner,
                json={"telegram_id": 85002},
            )
            assert promoted.status_code == 201
            assert promoted.json()["role"] == "admin"

            guest_joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=admin,
                json={"telegram_id": 85003},
            )
            assert guest_joined.status_code == 201

            post = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=guest,
                json={"body": "Group message"},
            )
            assert post.status_code == 201
            history = await client.get(
                f"/api/groups/{group_id}/messages",
                headers=owner,
            )
            assert history.status_code == 200
            assert history.json()["messages"][0]["body"] == "Group message"

            member_list = await client.get(f"/api/groups/{group_id}", headers=owner)
            assert member_list.status_code == 200
            assert member_list.json()["my_telegram_id"] == 85001
            assert member_list.json()["my_role"] == "owner"
            roles = {row["telegram_id"]: row["role"] for row in member_list.json()["members"]}
            assert roles == {85001: "owner", 85002: "admin", 85003: "member"}

            left = await client.delete(
                f"/api/groups/{group_id}/members/85003",
                headers=guest,
            )
            assert left.status_code == 200
            denied_after_leave = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=guest,
                json={"body": "Cannot post after leaving"},
            )
            assert denied_after_leave.status_code == 403

    run(scenario())


def test_group_and_channel_photo_video_albums_are_atomic_and_idempotent(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89301, "album_owner")
    add_account(api_env, 89302, "album_member")
    add_account(api_env, 89303, "album_outsider")
    add_session(path, 89301, "album-owner-session")
    add_session(path, 89302, "album-member-session")
    add_session(path, 89303, "album-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer album-owner-session"}
            member = {"Authorization": "Bearer album-member-session"}
            outsider = {"Authorization": "Bearer album-outsider-session"}

            uploaded_ids: list[str] = []
            uploaded_urls: list[str] = []
            image_buffer = BytesIO()
            Image.new("RGB", (6, 5), (20, 80, 140)).save(image_buffer, format="JPEG")
            uploaded_image = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/jpeg"},
                content=image_buffer.getvalue(),
            )
            assert uploaded_image.status_code == 201
            uploaded_ids.append(uploaded_image.json()["id"])
            uploaded_urls.append(uploaded_image.json()["url"])

            # Minimal ISO BMFF header exercises the MP4 upload and album MIME path.
            video_bytes = b"\x00\x00\x00\x18ftypisom" + (b"\x00" * 8)
            uploaded_video = await client.post(
                "/api/media/documents",
                headers={
                    **owner,
                    "Content-Type": "video/mp4",
                    "X-Filename": "album-clip.mp4",
                },
                content=video_bytes,
            )
            assert uploaded_video.status_code == 201
            assert uploaded_video.json()["mime_type"] == "video/mp4"
            uploaded_ids.append(uploaded_video.json()["id"])
            uploaded_urls.append(uploaded_video.json()["url"])

            group = await client.post(
                "/api/groups",
                headers=owner,
                json={"title": "Album group", "username": "album_group"},
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=owner,
                json={"telegram_id": 89302},
            )
            assert joined.status_code == 201

            group_headers = {**owner, "Idempotency-Key": "group-album-test-0001"}
            group_payload = {"media_ids": uploaded_ids, "captions": ["Group album caption", "Second caption"]}
            group_album = await client.post(
                f"/api/groups/{group_id}/messages/album",
                headers=group_headers,
                json=group_payload,
            )
            assert group_album.status_code == 201
            group_replay = await client.post(
                f"/api/groups/{group_id}/messages/album",
                headers=group_headers,
                json=group_payload,
            )
            assert group_replay.status_code == 201
            assert group_replay.json()["first_message_id"] == group_album.json()["first_message_id"]
            assert group_replay.json()["album_id"] == group_album.json()["album_id"]

            group_items = group_album.json()["messages"]
            assert [item["media_id"] for item in group_items] == uploaded_ids
            assert [item["media_type"] for item in group_items] == ["image/jpeg", "video/mp4"]
            assert [item["media_album_index"] for item in group_items] == [0, 1]
            assert all(item["media_album_count"] == 2 for item in group_items)
            assert group_items[0]["media_album_id"] == group_items[1]["media_album_id"]
            assert group_items[0]["body"] == "Group album caption"
            assert group_items[1]["body"] == "Second caption"

            group_history = await client.get(
                f"/api/groups/{group_id}/messages",
                headers=member,
            )
            assert group_history.status_code == 200
            assert [item["media_album_index"] for item in group_history.json()["messages"]] == [0, 1]
            assert [item["body"] for item in group_history.json()["messages"]] == ["Group album caption", "Second caption"]
            member_download = await client.get(uploaded_urls[0], headers=member)
            assert member_download.status_code == 200
            member_video_range = await client.get(
                uploaded_urls[1],
                headers={**member, "Range": "bytes=0-7"},
            )
            assert member_video_range.status_code == 206
            assert member_video_range.content == video_bytes[:8]
            assert member_video_range.headers["content-range"] == f"bytes 0-7/{len(video_bytes)}"
            invalid_video_range = await client.get(
                uploaded_urls[1],
                headers={**member, "Range": f"bytes={len(video_bytes)}-"},
            )
            assert invalid_video_range.status_code == 416
            assert invalid_video_range.headers["content-range"] == f"bytes */{len(video_bytes)}"
            outsider_post = await client.post(
                f"/api/groups/{group_id}/messages/album",
                headers=outsider,
                json={"media_ids": uploaded_ids},
            )
            assert outsider_post.status_code == 403
            outsider_download = await client.get(uploaded_urls[0], headers=outsider)
            assert outsider_download.status_code == 404

            channel = await client.post(
                "/api/channels",
                headers=owner,
                json={"username": "album_channel", "title": "Album channel"},
            )
            assert channel.status_code == 201
            channel_id = channel.json()["id"]

            channel_headers = {**owner, "Idempotency-Key": "channel-album-test-0001"}
            channel_payload = {"media_ids": uploaded_ids, "captions": ["Channel album caption", "Second caption"]}
            channel_album = await client.post(
                f"/api/channels/{channel_id}/messages/album",
                headers=channel_headers,
                json=channel_payload,
            )
            assert channel_album.status_code == 201
            channel_replay = await client.post(
                f"/api/channels/{channel_id}/messages/album",
                headers=channel_headers,
                json=channel_payload,
            )
            assert channel_replay.status_code == 201
            assert channel_replay.json()["first_message_id"] == channel_album.json()["first_message_id"]
            channel_items = channel_album.json()["messages"]
            assert [item["media_id"] for item in channel_items] == uploaded_ids
            assert [item["media_type"] for item in channel_items] == ["image/jpeg", "video/mp4"]
            assert [item["media_album_index"] for item in channel_items] == [0, 1]
            assert all(item["media_album_count"] == 2 for item in channel_items)
            assert channel_items[0]["media_album_id"] == channel_items[1]["media_album_id"]
            assert channel_items[0]["body"] == "Channel album caption"
            assert channel_items[1]["body"] == "Second caption"

            forbidden_channel_post = await client.post(
                f"/api/channels/{channel_id}/messages/album",
                headers=member,
                json={"media_ids": uploaded_ids},
            )
            assert forbidden_channel_post.status_code == 403
            channel_history = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=outsider,
            )
            assert channel_history.status_code == 200
            assert [item["media_album_index"] for item in channel_history.json()["messages"]] == [0, 1]
            public_download = await client.get(uploaded_urls[1], headers=outsider)
            assert public_download.status_code == 200

    run(scenario())


def test_internal_botfather_create_commands_and_message_runtime(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 86001, "bot_owner")
    add_account(api_env, 86002, "bot_user")
    add_session(path, 86001, "bot-owner-session")
    add_session(path, 86002, "bot-user-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer bot-owner-session"}
            user = {"Authorization": "Bearer bot-user-session"}

            created = await client.post(
                "/api/bots",
                headers=owner,
                json={
                    "name": "WaysGram Helper",
                    "username": "waysgram_helper_bot",
                    "about": "A test bot",                    "description": "Internal bot API test",
                },
            )
            assert created.status_code == 201
            bot_data = created.json()
            bot_id = bot_data["id"]
            token = bot_data["token"]
            assert token.startswith("wgbot_")

            owned = await client.get("/api/bots", headers=owner)
            assert owned.status_code == 200
            assert owned.json()["bots"][0]["username"] == "waysgram_helper_bot"
            assert "token" not in owned.json()["bots"][0]

            commands = await client.put(
                f"/api/bots/{bot_id}/commands",
                headers=owner,
                json={"commands": [
                    {"command": "start", "description": "Start the bot"},
                    {"command": "help", "description": "Show help"},
                ]},
            )
            assert commands.status_code == 200
            assert len(commands.json()["commands"]) == 2

            public = await client.get(
                "/api/bots/by-username/waysgram_helper_bot",
                headers=user,
            )
            assert public.status_code == 200
            assert public.json()["id"] == bot_id

            incoming = await client.post(
                f"/api/bots/{bot_id}/messages",
                headers=user,
                json={"body": "/start"},
            )
            assert incoming.status_code == 201

            bot_headers = {"Authorization": f"Bearer {token}"}
            updates = await client.get("/api/bot-api/getUpdates?offset=0", headers=bot_headers)
            assert updates.status_code == 200
            assert updates.json()["result"][0]["text"] == "/start"
            assert updates.json()["result"][0]["chat_id"] == 86002

            sent = await client.post(
                "/api/bot-api/sendMessage",
                headers=bot_headers,
                json={"chat_id": 86002, "text": "Hello from the internal bot"},
            )
            assert sent.status_code == 200
            assert sent.json()["ok"] is True

            history = await client.get(
                f"/api/bots/{bot_id}/messages",
                headers=user,
            )
            assert [message["sender"] for message in history.json()["messages"]] == ["user", "bot"]
            assert history.json()["messages"][1]["body"] == "Hello from the internal bot"

            reset = await client.post(
                f"/api/bots/{bot_id}/token/reset",
                headers=owner,
            )
            assert reset.status_code == 200
            old_token = await client.get("/api/bot-api/getUpdates", headers=bot_headers)
            assert old_token.status_code == 401
            new_headers = {"Authorization": f"Bearer {reset.json()['token']}"}
            new_token = await client.get("/api/bot-api/getUpdates", headers=new_headers)
            assert new_token.status_code == 200

            revoked = await client.delete(f"/api/bots/{bot_id}", headers=owner)
            assert revoked.status_code == 200
            revoked_token = await client.get("/api/bot-api/getUpdates", headers=new_headers)
            assert revoked_token.status_code == 401

    run(scenario())


def test_telegram_gift_purchases_create_cards_in_favorites_and_recipient_chat(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    buyer_id = 87011
    recipient_id = 87012
    add_account(api_env, buyer_id, "gift_card_buyer")
    add_account(api_env, recipient_id, "gift_card_recipient")
    add_session(path, buyer_id, "gift-card-buyer-session")
    add_session(path, recipient_id, "gift-card-recipient-session")

    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET stars=500 WHERE telegram_id=?", (buyer_id,))
        db.execute(
            """INSERT INTO telegram_gift_sync_state(id,last_synced_at,gift_count,source)
               VALUES(1,?,0,'telegram_bot_api')""",
            (now,),
        )
        db.execute(
            """INSERT INTO telegram_gift_prices
               (gift_id,price_stars,supply,sold,updated_at)
               VALUES('waysgram_card_test',50,2,0,?)""",
            (now,),
        )

    async def scenario() -> None:
        async with await client_for(app) as client:
            buyer = {"Authorization": "Bearer gift-card-buyer-session"}
            recipient = {"Authorization": "Bearer gift-card-recipient-session"}

            self_purchase = await client.post(
                "/api/telegram/gifts/waysgram_card_test/purchase",
                headers={**buyer, "Idempotency-Key": "gift-card-self-purchase-01"},
                json={},
            )
            assert self_purchase.status_code == 201
            self_serial = self_purchase.json()["gift"]["serial_number"]
            assert self_purchase.json()["gift"]["owner_id"] == buyer_id

            self_inventory = await client.get("/api/me/gifts", headers=buyer)
            assert self_inventory.status_code == 200
            assert self_inventory.json()["gifts"][0]["serial_number"] == self_serial

            favorites = await client.get(
                f"/api/messages?with={buyer_id}",
                headers=buyer,
            )
            assert favorites.status_code == 200
            self_card = next(
                item for item in favorites.json()["messages"]
                if item["gift_serial_number"] == self_serial
            )
            assert self_card["sender_id"] == buyer_id
            assert self_card["recipient_id"] == buyer_id
            assert self_card["gift_telegram_gift_id"] == "waysgram_card_test"
            assert self_card["gift_attributes"]["event_type"] == "purchase"
            assert self_card["gift_attributes"]["price_stars"] == 50

            buyer_conversations = await client.get("/api/conversations", headers=buyer)
            assert buyer_conversations.status_code == 200
            assert any(
                item["id"] == buyer_id
                and item["last_message_id"] == self_card["id"]
                for item in buyer_conversations.json()["conversations"]
            )

            friend_purchase = await client.post(
                "/api/telegram/gifts/waysgram_card_test/purchase",
                headers={**buyer, "Idempotency-Key": "gift-card-friend-purchase-01"},
                json={"recipient_id": recipient_id},
            )
            assert friend_purchase.status_code == 201
            friend_serial = friend_purchase.json()["gift"]["serial_number"]
            assert friend_purchase.json()["gift"]["owner_id"] == recipient_id

            buyer_inventory = await client.get("/api/me/gifts", headers=buyer)
            assert buyer_inventory.status_code == 200
            assert [item["serial_number"] for item in buyer_inventory.json()["gifts"]] == [self_serial]

            recipient_inventory = await client.get("/api/me/gifts", headers=recipient)
            assert recipient_inventory.status_code == 200
            assert recipient_inventory.json()["gifts"][0]["serial_number"] == friend_serial

            sent_chat = await client.get(
                f"/api/messages?with={recipient_id}",
                headers=buyer,
            )
            received_chat = await client.get(
                f"/api/messages?with={buyer_id}",
                headers=recipient,
            )
            assert sent_chat.status_code == 200
            assert received_chat.status_code == 200
            sent_card = next(
                item for item in sent_chat.json()["messages"]
                if item["gift_serial_number"] == friend_serial
            )
            received_card = next(
                item for item in received_chat.json()["messages"]
                if item["gift_serial_number"] == friend_serial
            )
            for card in (sent_card, received_card):
                assert card["sender_id"] == buyer_id
                assert card["recipient_id"] == recipient_id
                assert card["gift_telegram_gift_id"] == "waysgram_card_test"
                assert card["gift_attributes"]["event_type"] == "purchase"
                assert card["gift_attributes"]["price_stars"] == 50

            sender_conversations = await client.get("/api/conversations", headers=buyer)
            recipient_conversations = await client.get("/api/conversations", headers=recipient)
            assert any(
                item["id"] == recipient_id
                and item["last_message_id"] == sent_card["id"]
                for item in sender_conversations.json()["conversations"]
            )
            assert any(
                item["id"] == buyer_id
                and item["last_message_id"] == received_card["id"]
                for item in recipient_conversations.json()["conversations"]
            )

            recipient_events = await client.get("/api/events?after_id=0", headers=recipient)
            assert recipient_events.status_code == 200
            assert any(
                event["kind"] == "new_message"
                and event["scope"] == "dm"
                and event["message_id"] == received_card["id"]
                for event in recipient_events.json()["events"]
            )

    run(scenario())


def test_gift_display_title_uses_real_sticker_set_name() -> None:
    assert messenger_api._gift_display_title("Telegram Gift 123", "PlushPepe") == "Plush Pepe"
    assert messenger_api._gift_display_title("", "GoldenDuck") == "Golden Duck"
    assert messenger_api._gift_display_title("Original Gift Name", "SomeSet") == "Original Gift Name"
    assert messenger_api._gift_display_title("🎁", "TelegramGifts") == "Подарок Telegram"


def test_assigned_labels_are_exposed_on_account_and_channel(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 87701, "label_owner")
    add_account(api_env, 87702, "label_target")
    add_session(path, 87701, "label-owner-session")
    add_session(path, 87702, "label-target-session")

    now = 1_800_000_000
    with db_split.sqlite_connect(path) as db:
        cur = db.execute(
            "INSERT INTO channels(username,title,owner_telegram_id,created_at) VALUES(?,?,?,?)",
            ("labelled_channel", "Labelled Channel", 87701, now),
        )
        channel_id = int(cur.lastrowid)
        cur = db.execute(
            "INSERT INTO waysgram_labels(label_text,color,created_by,created_at) VALUES(?,?,?,?)",
            ("Official", "#1769AA", 87701, now),
        )
        label_id = int(cur.lastrowid)
        db.execute(
            """INSERT INTO waysgram_label_assignments
               (label_id,target_type,target_id,assigned_by,assigned_at)
               VALUES(?,?,?,?,?)""",
            (label_id, "account", 87702, 87701, now),
        )
        db.execute(
            """INSERT INTO waysgram_label_assignments
               (label_id,target_type,target_id,assigned_by,assigned_at)
               VALUES(?,?,?,?,?)""",
            (label_id, "channel", channel_id, 87701, now),
        )
        db.commit()

    async def scenario() -> None:
        async with await client_for(app) as client:
            viewer = {"Authorization": "Bearer label-owner-session"}
            profile = await client.get("/api/users/87702", headers=viewer)
            assert profile.status_code == 200
            assert profile.json()["labels"] == [{"text": "Official", "color": "#1769AA"}]

            channel = await client.get(f"/api/channels/{channel_id}", headers=viewer)
            assert channel.status_code == 200
            assert channel.json()["labels"] == [{"text": "Official", "color": "#1769AA"}]

            created_group = await client.post(
                "/api/groups", headers=viewer, json={"title": "Labelled Group"}
            )
            assert created_group.status_code == 201
            group_id = created_group.json()["id"]
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    """INSERT INTO waysgram_label_assignments
                       (label_id,target_type,target_id,assigned_by,assigned_at)
                       VALUES(?,?,?,?,?)""",
                    (label_id, "group", group_id, 87701, now),
                )
                db.commit()

            group = await client.get(f"/api/groups/{group_id}", headers=viewer)
            assert group.status_code == 200
            assert group.json()["labels"] == [{"text": "Official", "color": "#1769AA"}]

            groups = await client.get("/api/groups", headers=viewer)
            assert groups.status_code == 200
            listed_group = next(item for item in groups.json()["groups"] if item["id"] == group_id)
            assert listed_group["labels"] == [{"text": "Official", "color": "#1769AA"}]

    run(scenario())


def test_labels_endpoint_resolves_many_targets_in_one_query(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 87801, "batch_viewer")
    add_account(api_env, 87802, "batch_peer")
    add_session(path, 87801, "batch-viewer-session")

    now = 1_800_000_100
    with db_split.sqlite_connect(path) as db:
        cur = db.execute(
            "INSERT INTO channels(username,title,owner_telegram_id,created_at) VALUES(?,?,?,?)",
            ("batch_channel", "Batch Channel", 87801, now),
        )
        channel_id = int(cur.lastrowid)
        cur = db.execute(
            "INSERT INTO waysgram_labels(label_text,color,created_by,created_at) VALUES(?,?,?,?)",
            ("Official", "#1769AA", 87801, now),
        )
        official = int(cur.lastrowid)
        cur = db.execute(
            "INSERT INTO waysgram_labels(label_text,color,created_by,created_at) VALUES(?,?,?,?)",
            ("Partner", "#22C55E", 87801, now),
        )
        partner = int(cur.lastrowid)
        for label_id, target_type, target_id in (
            (official, "account", 87802),
            (official, "channel", channel_id),
            # A group may carry the very same numeric id as a channel; its marks stay its own.
            (partner, "group", channel_id),
        ):
            db.execute(
                """INSERT INTO waysgram_label_assignments
                   (label_id,target_type,target_id,assigned_by,assigned_at)
                   VALUES(?,?,?,?,?)""",
                (label_id, target_type, target_id, 87801, now),
            )
        db.commit()

    async def scenario() -> None:
        async with await client_for(app) as client:
            auth = {"Authorization": "Bearer batch-viewer-session"}
            response = await client.get(
                "/api/labels?targets="
                f"account:87802,account:-87802,channel:{channel_id},group:{channel_id},"
                "group:999,bogus:5,,",
                headers=auth,
            )
            assert response.status_code == 200
            labels = response.json()["labels"]
            assert labels["account:87802"] == [{"text": "Official", "color": "#1769AA"}]
            assert labels[f"channel:{channel_id}"] == [{"text": "Official", "color": "#1769AA"}]
            assert labels[f"group:{channel_id}"] == [{"text": "Partner", "color": "#22C55E"}]
            assert labels["group:999"] == []
            assert "bogus:5" not in labels

            capped = await client.get(
                "/api/labels?targets=" + ",".join(f"account:{90000 + i}" for i in range(150)),
                headers=auth,
            )
            assert capped.status_code == 200
            assert len(capped.json()["labels"]) == 100

            unauthorized = await client.get("/api/labels?targets=account:87802")
            assert unauthorized.status_code == 401

    run(scenario())


def test_telegram_gift_catalog_sync_and_sticker_proxy(api_env, monkeypatch) -> None:
    path, _auth_store, fake_bot, app = api_env
    # Even when the signed-in Telegram account is the administrator's account,
    # the WaysGram app session has no AuthBot catalogue-edit privileges.
    monkeypatch.setattr(bot_module, "ADMIN_ID", 87001)
    add_account(api_env, 87001, "telegram_gift_user")
    add_session(path, 87001, "telegram-gift-session")

    remote_gifts = [
        {
            "id": "gift_123",
            "sticker": {
                "file_id": "telegram-file-id",
                "file_unique_id": "telegram-unique-id",
                "type": "regular",
                "width": 512,
                "height": 512,
                "is_animated": False,
                "is_video": False,
                "emoji": "🎁",
                "set_name": "TelegramGifts",
                "mime_type": "image/webp",
            },
            "star_count": 25,
            "upgrade_star_count": 100,
            "is_premium": True,
            "has_colors": True,
            "total_count": 5000,
            "remaining_count": 4500,
            "personal_total_count": 100,
            "personal_remaining_count": 90,
            "unique_gift_variant_count": 12,
            "background": {"center_color": 123, "edge_color": 456, "text_color": 789},
        }
    ]
    fetch_calls: list[str] = []

    async def fake_fetch_telegram_gifts(bot):
        fetch_calls.append(bot.token)
        return remote_gifts

    async def fake_fetch_telegram_sticker(bot, file_id: str, preferred_mime: str = ""):
        assert bot.token == "test-telegram-bot-token"
        assert file_id == "telegram-file-id"
        assert preferred_mime == "image/webp"
        return test_preview_png(), "image/png"

    monkeypatch.setattr(messenger_api, "fetch_telegram_gifts", fake_fetch_telegram_gifts)
    monkeypatch.setattr(messenger_api, "fetch_telegram_sticker", fake_fetch_telegram_sticker)

    async def scenario() -> None:
        async with await client_for(app) as client:
            auth = {"Authorization": "Bearer telegram-gift-session"}
            catalog = await client.get("/api/telegram/gifts", headers=auth)
            assert catalog.status_code == 200
            payload = catalog.json()
            assert payload["source"] == "telegram_bot_api"
            assert payload["scope"] == "gifts_available_to_authbot"
            assert payload["currency"] == "stars"
            # Telegram's offers appear only after AuthBot configures price and stock;
            # WaysGram's own gift is on sale out of the box.
            assert [gift["id"] for gift in payload["gifts"]] == [waysgram_gifts.GIFT_ID]
            # The legacy all=1 switch is ignored; private admin inventory remains in AuthBot only.
            full_catalog = await client.get("/api/telegram/gifts?all=1", headers=auth)
            assert full_catalog.status_code == 200
            assert [gift["id"] for gift in full_catalog.json()["gifts"]] == [waysgram_gifts.GIFT_ID]
            edit_attempt = await client.patch(
                "/api/telegram/gifts/gift_123",
                headers=auth,
                json={"price_stars": 999, "supply": 999},
            )
            assert edit_attempt.status_code in (404, 405)
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "INSERT INTO telegram_gift_prices(gift_id,price_stars,supply,sold,updated_at) VALUES('gift_123',40,3,0,1)"
                )

            catalog = await client.get("/api/telegram/gifts", headers=auth)
            payload = catalog.json()
            # Telegram's priced gift plus WaysGram's own gift, which is always on sale.
            assert payload["count"] == 2
            assert payload["gifts"][-1]["id"] == waysgram_gifts.GIFT_ID

            gift = next(item for item in payload["gifts"] if item["id"] == "gift_123")
            assert gift["price_stars"] == 40
            assert gift["remaining"] == 3
            assert gift["telegram_star_count"] == 25
            assert gift["id"] == "gift_123"
            assert gift["title"] == "Подарок Telegram"
            assert gift["star_count"] == 25
            assert gift["upgrade_star_count"] == 100
            assert gift["is_premium"] is True
            assert gift["is_limited"] is True
            assert gift["remaining_count"] == 4500
            assert gift["sticker"]["mime_type"] == "image/webp"
            assert gift["sticker"]["url"] == "/api/telegram/gifts/gift_123/sticker"

            sticker = await client.get(gift["sticker"]["url"], headers=auth)
            assert sticker.status_code == 200
            assert sticker.content.startswith(b"\x89PNG\r\n\x1a\n")
            assert sticker.headers["content-type"].startswith("image/png")
            assert "private" in sticker.headers["cache-control"]

            # A second request inside the one-minute cache interval must not call Telegram again.
            second = await client.get("/api/telegram/gifts", headers=auth)
            assert second.status_code == 200
            assert len(fetch_calls) == 1

            with db_split.sqlite_connect(path) as db:
                row = db.execute(
                    "SELECT gift_id,star_count,sticker_file_id,is_available "
                    "FROM telegram_gift_catalog"
                ).fetchone()
                sync_count = db.execute(
                    "SELECT gift_count FROM telegram_gift_sync_state WHERE id=1"
                ).fetchone()[0]
            assert row == ("gift_123", 25, "telegram-file-id", 1)
            assert sync_count == 1

            # Telegram gift records remain a separate catalog and are not purchasable
            # through the internal Gram gift endpoint.
            internal_catalog = await client.get("/api/gifts", headers=auth)
            assert internal_catalog.status_code == 200
            assert internal_catalog.json()["gifts"] == []

    run(scenario())



def test_gift_name_resolves_plush_pepe_from_gift_id() -> None:
    assert messenger_api._gift_display_title(
        "Telegram Gift 5936013938331222567", "", "5936013938331222567"
    ) == "Plush Pepe"
    assert messenger_api._gift_display_title("Telegram Gift", "plush_pepe") == "Plush Pepe"


def test_mtproto_gift_catalog_api_and_sticker_proxy(api_env) -> None:
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88001, "mtproto_catalog_user")
    add_session(path, 88001, "mtproto-catalog-session")

    class FakeMTProtoClient:
        def __init__(self):
            self.document = SimpleNamespace(
                id=9901,
                dc_id=2,
                size=512,
                mime_type="image/webp",
                attributes=[],
            )
            self.gift = SimpleNamespace(
                id=987654321,
                title="MTProto Gift",
                sticker=self.document,
                stars=42,
                limited=True,
                sold_out=False,
                birthday=True,
                require_premium=True,
                limited_per_user=True,
                peer_color_available=True,
                auction=True,
                availability_remains=7,
                availability_total=25,
                availability_resale=3,
                convert_stars=8,
                first_sale_date=1700000000,
                last_sale_date=1700000100,
                upgrade_stars=150,
                resell_min_stars=45,
                released_by=None,
                per_user_total=2,
                per_user_remains=1,
                locked_until_date=1700000200,
                auction_slug="mtproto-auction",
                gifts_per_round=10,
                auction_start_date=1700000300,
                upgrade_variants=5,
                background=None,
            )

        async def __call__(self, request):
            return SimpleNamespace(gifts=[self.gift])

        async def download_media(self, document, file=bytes):
            assert document is self.document
            return test_preview_png()

    mtproto_client = FakeMTProtoClient()
    provider = TelegramMTProtoGiftCatalog(mtproto_client)
    run(provider.sync(path))

    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            auth = {"Authorization": "Bearer mtproto-catalog-session"}
            catalog = await client.get("/api/telegram/gifts", headers=auth)
            assert catalog.status_code == 200
            payload = catalog.json()
            assert payload["source"] == "telegram_mtproto"
            assert payload["scope"] == "telegram_full_mtproto_catalog"
            assert payload["currency"] == "stars"
            # Telegram's gift is hidden until the administrator prices it; ours is not.
            assert [gift["id"] for gift in payload["gifts"]] == [waysgram_gifts.GIFT_ID]
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "INSERT INTO telegram_gift_prices(gift_id,price_stars,supply,sold,updated_at) VALUES('987654321',60,5,0,1)"
                )
            payload = (await client.get("/api/telegram/gifts", headers=auth)).json()
            assert [gift["id"] for gift in payload["gifts"]] == ["987654321", waysgram_gifts.GIFT_ID]

            gift = payload["gifts"][0]
            assert gift["id"] == "987654321"
            assert gift["title"] == "MTProto Gift"
            assert gift["star_count"] == 42
            assert gift["auction"] is True
            assert gift["sold_out"] is False
            assert gift["require_premium"] is True
            assert gift["total_count"] == 25
            assert gift["remaining_count"] == 7
            assert gift["sticker"]["mime_type"] == "image/webp"

            sticker = await client.get(gift["sticker"]["url"], headers=auth)
            assert sticker.status_code == 200
            assert sticker.content.startswith(b"\x89PNG\r\n\x1a\n")
            assert sticker.headers["content-type"].startswith("image/png")

    run(scenario())

def test_legacy_admin_gift_serials_are_migrated(api_env) -> None:
    path, _auth_store, _fake_bot, _app = api_env
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        cur = db.execute(
            "INSERT INTO gift_catalog(name,price_grams,supply,created_at) VALUES('Legacy Gift',0,0,?)",
            (now,),
        )
        gift_id = int(cur.lastrowid)
        db.execute(
            """INSERT INTO user_gifts(serial_number,gift_id,gift_name,owner_telegram_id,acquired_at)
               VALUES('WG-ABCDEF12',?,?,84001,?)""",
            (gift_id, "Legacy Gift", now),
        )
        db.execute(
            """INSERT INTO gift_transactions(event_type,serial_number,gift_name,
                      from_telegram_id,to_telegram_id,created_at)
               VALUES('admin_grant','WG-ABCDEF12','Legacy Gift',NULL,84001,?)""",
            (now,),
        )

    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        serial = db.execute(
            "SELECT serial_number FROM user_gifts WHERE gift_id=?",
            (gift_id,),
        ).fetchone()[0]
        history_serial = db.execute(
            "SELECT serial_number FROM gift_transactions WHERE gift_name='Legacy Gift'"
        ).fetchone()[0]
    assert len(serial) == 15
    assert serial.startswith("WG-")
    assert all(char in "0123456789ABCDEF" for char in serial[3:])
    assert history_serial == serial


def test_channel_owner_can_change_title_and_username(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 83001, "chowner")
    add_account(api_env, 83002, "chother")
    add_session(path, 83001, "chowner-session")
    add_session(path, 83002, "chother-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer chowner-session"}
            other = {"Authorization": "Bearer chother-session"}
            created = await client.post("/api/channels", headers=owner, json={"title": "First", "username": "first_chan"})
            taken = await client.post("/api/channels", headers=other, json={"title": "Taken", "username": "taken_chan"})
            assert created.status_code == 201 and taken.status_code == 201
            channel_id = created.json()["id"]

            changed = await client.patch(
                f"/api/channels/{channel_id}", headers=owner, json={"title": "Renamed", "username": "renamed_chan"}
            )
            assert changed.status_code == 200
            assert changed.json()["title"] == "Renamed"
            assert changed.json()["username"] == "renamed_chan"

            assert (await client.patch(f"/api/channels/{channel_id}", headers=other, json={"title": "Nope"})).status_code == 403
            assert (await client.patch(f"/api/channels/{channel_id}", headers=owner, json={"username": "taken_chan"})).status_code == 409
            assert (await client.patch(f"/api/channels/{channel_id}", headers=owner, json={"username": "1bad"})).status_code == 400
            assert (await client.patch(f"/api/channels/{channel_id}", headers=owner, json={})).status_code == 400

    run(scenario())


def test_private_channels_hide_content_until_invite_join(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 82101, "private_owner")
    add_account(api_env, 82102, "private_guest")
    add_session(path, 82101, "private-owner-session")
    add_session(path, 82102, "private-guest-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer private-owner-session"}
            guest = {"Authorization": "Bearer private-guest-session"}
            created = await client.post(
                "/api/channels",
                headers=owner,
                json={"title": "Private Room", "is_public": False},
            )
            assert created.status_code == 201
            private = created.json()
            assert private["is_public"] is False
            assert private["username"] == ""
            assert private["invite_link"].startswith("https://t.wg/")
            channel_id = private["id"]

            private_post = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
                json={"body": "Private event payload"},
            )
            assert private_post.status_code == 201
            private_event = await client.delete(
                f"/api/channels/{channel_id}/messages/{private_post.json()['id']}",
                headers=owner,
            )
            assert private_event.status_code == 200

            events_before_join = await client.get("/api/events?after_id=0", headers=guest)
            assert events_before_join.status_code == 200
            assert not any(
                event.get("scope") == "channel" and event.get("chat_id") == channel_id
                for event in events_before_join.json()["events"]
            )

            preview = await client.get(private["invite_link"])
            assert preview.status_code == 200
            assert preview.json()["channel_id"] == channel_id
            assert preview.json()["is_public"] is False

            hidden = await client.get("/api/channels", headers=guest)
            assert hidden.status_code == 200
            assert all(item["id"] != channel_id for item in hidden.json()["channels"])

            denied_details = await client.get(f"/api/channels/{channel_id}", headers=guest)
            denied_messages = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=guest,
            )
            assert denied_details.status_code == 403
            assert denied_messages.status_code == 403
            denied_read_marker = await client.put(
                "/api/read",
                headers=guest,
                json={"scope": "channel", "peer_id": channel_id, "last_read_id": 0},
            )
            assert denied_read_marker.status_code == 403

            joined = await client.post(
                "/api/channels/join",
                headers=guest,
                json={"invite_link": private["invite_link"]},
            )
            assert joined.status_code == 200
            assert joined.json()["joined"] is True
            assert joined.json()["id"] == channel_id

            events_after_join = await client.get("/api/events?after_id=0", headers=guest)
            assert events_after_join.status_code == 200
            assert any(
                event.get("scope") == "channel" and event.get("chat_id") == channel_id
                for event in events_after_join.json()["events"]
            )

            visible = await client.get("/api/channels", headers=guest)
            assert any(item["id"] == channel_id and item["is_public"] == 0
                       for item in visible.json()["channels"])
            details = await client.get(f"/api/channels/{channel_id}", headers=guest)
            history = await client.get(f"/api/channels/{channel_id}/messages", headers=guest)
            assert details.status_code == 200
            assert details.json()["is_public"] == 0
            assert history.status_code == 200
            allowed_read_marker = await client.put(
                "/api/read",
                headers=guest,
                json={"scope": "channel", "peer_id": channel_id, "last_read_id": 0},
            )
            assert allowed_read_marker.status_code == 200

            invalid = await client.post(
                "/api/channels/join",
                headers=guest,
                json={"invite_token": "not-a-valid-invite"},
            )
            assert invalid.status_code == 400

    run(scenario())



def test_private_channel_title_updates_preserve_internal_usernames(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 82111, "private_edit_owner")
    add_session(path, 82111, "private-edit-owner-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer private-edit-owner-session"}
            first = await client.post(
                "/api/channels",
                headers=owner,
                json={"title": "Private One", "is_public": False},
            )
            second = await client.post(
                "/api/channels",
                headers=owner,
                json={"title": "Private Two", "is_public": False},
            )
            assert first.status_code == 201
            assert second.status_code == 201

            first_id = first.json()["id"]
            second_id = second.json()["id"]
            renamed_first = await client.patch(
                f"/api/channels/{first_id}",
                headers=owner,
                json={"title": "Private One Renamed"},
            )
            renamed_second = await client.patch(
                f"/api/channels/{second_id}",
                headers=owner,
                json={"title": "Private Two Renamed"},
            )
            assert renamed_first.status_code == 200
            assert renamed_second.status_code == 200
            assert renamed_first.json()["username"] == ""
            assert renamed_second.json()["username"] == ""
            assert renamed_first.json()["is_public"] is False
            assert renamed_second.json()["is_public"] is False

            rejected = await client.patch(
                f"/api/channels/{first_id}",
                headers=owner,
                json={"username": "should_not_be_public"},
            )
            assert rejected.status_code == 400

    run(scenario())



def test_video_audio_and_zip_uploads_are_validated_and_private(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89211, "media_sender")
    add_account(api_env, 89212, "media_recipient")
    add_account(api_env, 89213, "media_intruder")
    add_session(path, 89211, "media-sender-session")
    add_session(path, 89212, "media-recipient-session")
    add_session(path, 89213, "media-intruder-session")

    fixtures = (
        ("video/mp4", "clip.mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", "video/mp4", "inline"),
        ("audio/mpeg", "voice.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00\xff\xfb", "audio/mpeg", "inline"),
        ("audio/mp4", "voice.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", "audio/mp4", "inline"),
        ("application/zip", "bundle.zip", b"PK\x03\x04\x14\x00\x00\x00\x00\x00", "application/zip", "attachment"),
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer media-sender-session"}
            recipient = {"Authorization": "Bearer media-recipient-session"}
            intruder = {"Authorization": "Bearer media-intruder-session"}

            invalid_video = await client.post(
                "/api/media/documents",
                headers={**sender, "Content-Type": "video/mp4", "X-Filename": "fake.mp4"},
                content=b"not a video",
            )
            assert invalid_video.status_code == 415

            for index, (declared_type, filename, payload, expected_type, disposition) in enumerate(fixtures):
                uploaded = await client.post(
                    "/api/media/documents",
                    headers={
                        **sender,
                        "Content-Type": declared_type,
                        "X-Filename": filename,
                    },
                    content=payload,
                )
                assert uploaded.status_code == 201
                media = uploaded.json()
                assert media["mime_type"] == expected_type

                sent = await client.post(
                    "/api/messages",
                    headers=sender,
                    json={
                        "recipient_id": 89212,
                        "body": "media attachment " + str(index),
                        "media_id": media["id"],
                    },
                )
                assert sent.status_code == 201
                assert sent.json()["media_type"] == expected_type

                downloaded = await client.get(media["url"], headers=recipient)
                assert downloaded.status_code == 200
                assert downloaded.headers["content-type"].startswith(expected_type)
                actual_disposition = downloaded.headers.get("content-disposition", "")
                assert actual_disposition == disposition or actual_disposition.startswith(disposition + ";")
                assert downloaded.content == payload

                forbidden = await client.get(media["url"], headers=intruder)
                assert forbidden.status_code == 404

    run(scenario())


def test_video_note_upload_is_persisted_and_exposed_in_dm_history(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89401, "video_note_sender")
    add_account(api_env, 89402, "video_note_recipient")
    add_session(path, 89401, "video-note-sender-session")
    add_session(path, 89402, "video-note-recipient-session")

    video_bytes = b"\x00\x00\x00\x18ftypisom" + (b"\x00" * 32)

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer video-note-sender-session"}
            recipient = {"Authorization": "Bearer video-note-recipient-session"}

            uploaded = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "video/mp4",
                    "X-Filename": "round-video.mp4",
                    "X-Media-Kind": "video_note",
                },
                content=video_bytes,
            )
            assert uploaded.status_code == 201
            media = uploaded.json()
            assert media["mime_type"] == "video/mp4"
            assert media["media_kind"] == "video_note"

            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "body": "Видеосообщение",
                    "media_id": media["id"],
                },
            )
            assert sent.status_code == 201
            assert sent.json()["media_kind"] == "video_note"

            history = await client.get("/api/messages?with=89401", headers=recipient)
            assert history.status_code == 200
            assert history.json()["messages"][-1]["media_kind"] == "video_note"

            search = await client.get(
                "/api/messages/search?with=89401&q=Видеосообщение",
                headers=recipient,
            )
            assert search.status_code == 200
            assert search.json()["messages"][-1]["media_kind"] == "video_note"

            downloaded = await client.get(media["url"], headers=recipient)
            assert downloaded.status_code == 200
            assert downloaded.content == video_bytes

            invalid_kind = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "video/mp4",
                    "X-Filename": "ordinary-video.mp4",
                    "X-Media-Kind": "not_a_real_kind",
                },
                content=video_bytes,
            )
            assert invalid_kind.status_code == 400

            invalid_format = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "audio/mp4",
                    "X-Filename": "audio.m4a",
                    "X-Media-Kind": "video_note",
                },
                content=b"\x00\x00\x00\x18ftypM4A " + (b"\x00" * 16),
            )
            assert invalid_format.status_code == 415

    run(scenario())


def test_direct_messages_support_structured_contact_cards(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89501, "contact_sender")
    add_account(api_env, 89502, "contact_recipient")
    add_session(path, 89501, "contact-sender-session")
    add_session(path, 89502, "contact-recipient-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer contact-sender-session"}
            recipient = {"Authorization": "Bearer contact-recipient-session"}
            payload = {
                "recipient_id": 89502,
                "contact": {
                    "name": "Sample Contact",
                    "phone": "+31 6 12345678",
                    "email": "sample@example.com",
                },
            }
            sent = await client.post("/api/messages", headers=sender, json=payload)
            assert sent.status_code == 201
            assert sent.json()["body"] == "Контакт: Sample Contact"
            assert sent.json()["contact"] == {
                "name": "Sample Contact",
                "phone": "+31 6 12345678",
                "email": "sample@example.com",
            }

            history = await client.get("/api/messages?with=89501", headers=recipient)
            assert history.status_code == 200
            message = history.json()["messages"][-1]
            assert message["contact_name"] == "Sample Contact"
            assert message["contact_phone"] == "+31 6 12345678"
            assert message["contact_email"] == "sample@example.com"

            search = await client.get(
                "/api/messages/search?with=89501&q=Sample%20Contact",
                headers=recipient,
            )
            assert search.status_code == 200
            assert search.json()["messages"][-1]["contact_phone"] == "+31 6 12345678"

            bad_phone = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89502,
                    "contact": {"name": "Bad Contact", "phone": "not a phone"},
                },
            )
            assert bad_phone.status_code == 400

            bad_email = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89502,
                    "contact": {
                        "name": "Bad Contact",
                        "phone": "+31 6 12345678",
                        "email": "invalid-email",
                    },
                },
            )
            assert bad_email.status_code == 400

            mixed = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89502,
                    "media_id": "f" * 32,
                    "contact": {"name": "Bad Contact", "phone": "+31 6 12345678"},
                },
            )
            assert mixed.status_code == 400

    run(scenario())


def test_direct_messages_support_explicit_location_sharing(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89601, "location_sender")
    add_account(api_env, 89602, "location_recipient")
    add_session(path, 89601, "location-sender-session")
    add_session(path, 89602, "location-recipient-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer location-sender-session"}
            recipient = {"Authorization": "Bearer location-recipient-session"}
            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "location": {
                        "latitude": 51.5074,
                        "longitude": -0.1278,
                        "label": "London",
                    },
                },
            )
            assert sent.status_code == 201
            assert sent.json()["body"] == "London"
            assert sent.json()["location"] == {
                "latitude": 51.5074,
                "longitude": -0.1278,
                "label": "London",
            }

            history = await client.get("/api/messages?with=89601", headers=recipient)
            assert history.status_code == 200
            message = history.json()["messages"][-1]
            assert message["location_latitude"] == 51.5074
            assert message["location_longitude"] == -0.1278
            assert message["location_label"] == "London"

            search = await client.get(
                "/api/messages/search?with=89601&q=London",
                headers=recipient,
            )
            assert search.status_code == 200
            assert search.json()["messages"][-1]["location_latitude"] == 51.5074

            invalid_latitude = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "location": {"latitude": 91, "longitude": 0},
                },
            )
            assert invalid_latitude.status_code == 400

            invalid_longitude = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "location": {"latitude": 0, "longitude": 181},
                },
            )
            assert invalid_longitude.status_code == 400

            invalid_nan = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "location": {"latitude": "NaN", "longitude": 0},
                },
            )
            assert invalid_nan.status_code == 400

            invalid_boolean = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "location": {"latitude": True, "longitude": 0},
                },
            )
            assert invalid_boolean.status_code == 400

            mixed = await client.post(
                "/api/messages",
                headers=sender,
                json={
                    "recipient_id": 89602,
                    "body": "Location with contact",
                    "location": {"latitude": 0, "longitude": 0},
                    "contact": {"name": "Sample", "phone": "+31 6 12345678"},
                },
            )
            assert mixed.status_code == 400

    run(scenario())




def test_live_location_start_update_read_and_stop_permissions(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89401, "live_location_sender")
    add_account(api_env, 89402, "live_location_recipient")
    add_account(api_env, 89403, "live_location_intruder")
    add_session(path, 89401, "live-location-sender-session")
    add_session(path, 89402, "live-location-recipient-session")
    add_session(path, 89403, "live-location-intruder-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer live-location-sender-session"}
            recipient = {"Authorization": "Bearer live-location-recipient-session"}
            intruder = {"Authorization": "Bearer live-location-intruder-session"}

            invalid_duration = await client.post(
                "/api/messages/live-location",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "latitude": 52.37,
                    "longitude": 4.89,
                    "duration_seconds": 120,
                },
            )
            assert invalid_duration.status_code == 400

            started = await client.post(
                "/api/messages/live-location",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "latitude": 52.3701,
                    "longitude": 4.8952,
                    "accuracy_m": 12.5,
                    "duration_seconds": 900,
                },
            )
            assert started.status_code == 201
            live = started.json()
            assert live["status"] == "active"
            assert live["created"] is True
            assert len(live["id"]) == 32
            assert live["recipient_telegram_id"] == 89402
            assert live["expires_at"] - live["started_at"] == 900

            duplicate = await client.post(
                "/api/messages/live-location",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "latitude": 52.37,
                    "longitude": 4.89,
                    "duration_seconds": 900,
                },
            )
            assert duplicate.status_code == 409

            sender_view = await client.get("/api/messages/live-location?with=89402", headers=sender)
            recipient_view = await client.get("/api/messages/live-location?with=89401", headers=recipient)
            intruder_view = await client.get("/api/messages/live-location?with=89401", headers=intruder)
            assert sender_view.status_code == 200
            assert recipient_view.status_code == 200
            assert len(sender_view.json()["locations"]) == 1
            assert len(recipient_view.json()["locations"]) == 1
            assert intruder_view.json()["count"] == 0

            updated = await client.post(
                "/api/messages/live-location",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "live_location_id": live["id"],
                    "latitude": 52.371,
                    "longitude": 4.896,
                    "accuracy_m": 8.0,
                },
            )
            assert updated.status_code == 201
            assert updated.json()["created"] is False
            assert updated.json()["latitude"] == 52.371
            assert updated.json()["longitude"] == 4.896

            intruder_stop = await client.delete(
                f"/api/messages/live-location/{live['id']}",
                headers=intruder,
            )
            assert intruder_stop.status_code == 404

            recipient_stop = await client.delete(
                f"/api/messages/live-location/{live['id']}",
                headers=recipient,
            )
            assert recipient_stop.status_code == 200
            assert recipient_stop.json()["status"] == "stopped"

            after_stop = await client.get("/api/messages/live-location?with=89402", headers=sender)
            assert after_stop.status_code == 200
            assert after_stop.json()["count"] == 0

            boolean_coordinate = await client.post(
                "/api/messages/live-location",
                headers=sender,
                json={
                    "recipient_id": 89402,
                    "latitude": True,
                    "longitude": 4.89,
                    "duration_seconds": 900,
                },
            )
            assert boolean_coordinate.status_code == 400

    run(scenario())

def test_saved_messages_support_self_chat_without_unread_count(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    user_id = 82301
    add_account(api_env, user_id, "saved_user")
    add_session(path, user_id, "saved-messages-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer saved-messages-session"}
            sent = await client.post(
                "/api/messages",
                headers=headers,
                json={"recipient_id": user_id, "body": "Note to myself"},
            )
            assert sent.status_code == 201
            assert sent.json()["sender_id"] == user_id
            assert sent.json()["recipient_id"] == user_id

            voice_upload = await client.post(
                "/api/media/documents",
                headers={
                    **headers,
                    "Content-Type": "audio/mp4",
                    "X-Filename": "saved-voice.m4a",
                    "X-Media-Kind": "voice",
                },
                content=b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32,
            )
            assert voice_upload.status_code == 201
            voice_sent = await client.post(
                "/api/messages",
                headers=headers,
                json={
                    "recipient_id": user_id,
                    "media_id": voice_upload.json()["id"],
                    "body": "Голосовое сообщение",
                },
            )
            assert voice_sent.status_code == 201
            assert voice_sent.json()["media_kind"] == "voice"

            history = await client.get(
                f"/api/messages?with={user_id}",
                headers=headers,
            )
            assert history.status_code == 200
            assert [item["body"] for item in history.json()["messages"]] == [
                "Note to myself",
                "Голосовое сообщение",
            ]
            assert history.json()["messages"][-1]["media_kind"] == "voice"

            conversations = await client.get("/api/conversations", headers=headers)
            assert conversations.status_code == 200
            saved = next(item for item in conversations.json()["conversations"] if item["id"] == user_id)
            assert saved["last_message"] == "Голосовое сообщение"
            assert saved["unread_count"] == 0

    run(scenario())


def test_private_channel_invite_uses_configured_public_api_base_url(api_env, monkeypatch) -> None:
    _path, _auth_store, _fake_bot, app = api_env
    user_id = 82121
    add_account(api_env, user_id, "invite_host_owner")
    add_session(_path, user_id, "invite-host-owner-session")
    monkeypatch.setenv("PUBLIC_API_BASE_URL", "https://bot-1793554244-6434-weterochina.bothost.tech")

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.post(
                "/api/channels",
                headers={"Authorization": "Bearer invite-host-owner-session"},
                json={"title": "Invite Host Test", "is_public": False},
            )
            assert response.status_code == 201
            invite_link = response.json()["invite_link"]
            assert invite_link.startswith("https://t.wg/")
            assert "bot-1793554244" not in invite_link

    run(scenario())

def test_message_reactions_cover_direct_group_channel_access_and_limits(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89401, "reaction_owner")
    add_account(api_env, 89402, "reaction_peer")
    add_account(api_env, 89403, "reaction_outsider")
    add_session(path, 89401, "reaction-owner-session")
    add_session(path, 89402, "reaction-peer-session")
    add_session(path, 89403, "reaction-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer reaction-owner-session"}
            peer = {"Authorization": "Bearer reaction-peer-session"}
            outsider = {"Authorization": "Bearer reaction-outsider-session"}

            direct = await client.post(
                "/api/messages",
                headers=owner,
                json={"recipient_id": 89402, "body": "react to this direct message"},
            )
            assert direct.status_code == 201
            direct_id = direct.json()["id"]
            direct_path = f"/api/messages/{direct_id}/reactions"
            event_cursor_response = await client.get("/api/events", headers=owner)
            assert event_cursor_response.status_code == 200
            direct_event_cursor = event_cursor_response.json()["latest_id"]

            invalid = await client.post(direct_path, headers=peer, json={"reaction": "🔥"})
            assert invalid.status_code == 400

            hidden = await client.post(direct_path, headers=outsider, json={"reaction": "👍"})
            assert hidden.status_code == 404

            pending_events_started = time.monotonic()
            pending_events = asyncio.create_task(
                client.get(
                    f"/api/events?after_id={direct_event_cursor}&wait_seconds=20",
                    headers=owner,
                )
            )
            await asyncio.sleep(0.05)

            first = await client.post(direct_path, headers=peer, json={"reaction": "👍"})
            assert first.status_code == 200
            delivered_events = await asyncio.wait_for(pending_events, timeout=3.0)
            assert delivered_events.status_code == 200
            assert time.monotonic() - pending_events_started < 3.0
            assert any(
                event["kind"] == "reaction"
                and event["scope"] == "dm"
                and event["message_id"] == direct_id
                for event in delivered_events.json()["events"]
            )

            second = await client.post(direct_path, headers=peer, json={"reaction": "❤️"})
            third = await client.post(direct_path, headers=peer, json={"reaction": "😂"})
            assert first.status_code == second.status_code == third.status_code == 200
            assert first.json()["status"] == "added"
            assert first.json()["my_reactions"] == ["👍"]
            assert {item["reaction"] for item in third.json()["reactions"]} == {"👍", "❤️", "😂"}

            over_limit = await client.post(direct_path, headers=peer, json={"reaction": "😮"})
            assert over_limit.status_code == 409

            removed = await client.post(direct_path, headers=peer, json={"reaction": "👍"})
            assert removed.status_code == 200
            assert removed.json()["status"] == "removed"
            assert "👍" not in removed.json()["my_reactions"]

            after_remove = await client.post(direct_path, headers=peer, json={"reaction": "😮"})
            assert after_remove.status_code == 200
            direct_events = await client.get(
                f"/api/events?after_id={direct_event_cursor}",
                headers=owner,
            )
            assert direct_events.status_code == 200
            assert any(
                event["kind"] == "reaction"
                and event["scope"] == "dm"
                and event["message_id"] == direct_id
                for event in direct_events.json()["events"]
            )
            event_cursor = direct_events.json()["latest_id"]
            direct_history = await client.get("/api/messages?with=89402", headers=owner)
            assert direct_history.status_code == 200
            direct_summary = direct_history.json()["messages"][0]["reaction_summary"]
            assert direct_history.json()["messages"][0]["my_reactions"] == []
            peer_direct_history = await client.get("/api/messages?with=89401", headers=peer)
            assert peer_direct_history.status_code == 200
            assert peer_direct_history.json()["messages"][0]["my_reactions"] == ["❤️", "😂", "😮"]
            assert "❤️:1" in direct_summary
            assert "😂:1" in direct_summary
            assert "😮:1" in direct_summary
            assert "👍" not in direct_summary

            group = await client.post(
                "/api/groups",
                headers=owner,
                json={"title": "Reaction group", "username": "reaction_group"},
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members",
                headers=owner,
                json={"telegram_id": 89402},
            )
            assert joined.status_code == 201

            group_message = await client.post(
                f"/api/groups/{group_id}/messages",
                headers=owner,
                json={"body": "react to the group message"},
            )
            assert group_message.status_code == 201
            group_id_message = group_message.json()["id"]
            group_reaction_path = (
                f"/api/groups/{group_id}/messages/{group_id_message}/reactions"
            )
            group_reaction = await client.post(
                group_reaction_path,
                headers=peer,
                json={"reaction": "🎉"},
            )
            assert group_reaction.status_code == 200
            assert group_reaction.json()["reactions"] == [{"reaction": "🎉", "count": 1}]
            group_events = await client.get(
                f"/api/events?after_id={event_cursor}",
                headers=owner,
            )
            assert group_events.status_code == 200
            assert any(
                event["kind"] == "reaction"
                and event["scope"] == "group"
                and event["chat_id"] == group_id
                and event["message_id"] == group_id_message
                for event in group_events.json()["events"]
            )
            event_cursor = group_events.json()["latest_id"]

            denied_group_reaction = await client.post(
                group_reaction_path,
                headers=outsider,
                json={"reaction": "🙏"},
            )
            assert denied_group_reaction.status_code == 403

            group_history = await client.get(
                f"/api/groups/{group_id}/messages",
                headers=owner,
            )
            assert group_history.status_code == 200
            assert group_history.json()["messages"][0]["reaction_summary"] == "🎉:1"
            assert group_history.json()["messages"][0]["my_reactions"] == []
            peer_group_history = await client.get(f"/api/groups/{group_id}/messages", headers=peer)
            assert peer_group_history.status_code == 200
            assert peer_group_history.json()["messages"][0]["my_reactions"] == ["🎉"]

            channel = await client.post(
                "/api/channels",
                headers=owner,
                json={"username": "reaction_channel", "title": "Reaction channel"},
            )
            assert channel.status_code == 201
            channel_id = channel.json()["id"]
            channel_message = await client.post(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
                json={"body": "react to the channel post"},
            )
            assert channel_message.status_code == 201
            channel_reaction = await client.post(
                f"/api/channels/{channel_id}/messages/{channel_message.json()['id']}/reactions",
                headers=peer,
                json={"reaction": "🙏"},
            )
            assert channel_reaction.status_code == 200
            assert channel_reaction.json()["reactions"] == [{"reaction": "🙏", "count": 1}]
            channel_events = await client.get(
                f"/api/events?after_id={event_cursor}",
                headers=owner,
            )
            assert channel_events.status_code == 200
            assert any(
                event["kind"] == "reaction"
                and event["scope"] == "channel"
                and event["chat_id"] == channel_id
                and event["message_id"] == channel_message.json()["id"]
                for event in channel_events.json()["events"]
            )

            channel_history = await client.get(
                f"/api/channels/{channel_id}/messages",
                headers=owner,
            )
            assert channel_history.status_code == 200
            assert channel_history.json()["messages"][0]["reaction_summary"] == "🙏:1"
            assert channel_history.json()["messages"][0]["my_reactions"] == []
            peer_channel_history = await client.get(
                f"/api/channels/{channel_id}/messages", headers=peer
            )
            assert peer_channel_history.status_code == 200
            assert peer_channel_history.json()["messages"][0]["my_reactions"] == ["🙏"]

    run(scenario())

def test_profile_emoji_status_and_appearance_survive_reload(api_env) -> None:
    path, _, _, app = api_env
    add_account(api_env, 84911, "emoji_owner")
    add_account(api_env, 84912, "emoji_viewer")
    add_session(path, 84911, "emoji-owner")
    add_session(path, 84912, "emoji-viewer")
    status = 5832279504491381685
    background = 5832279504491381686

    async def scenario() -> None:
        owner = {"Authorization": "Bearer emoji-owner"}
        viewer = {"Authorization": "Bearer emoji-viewer"}
        async with await client_for(app) as client:
            response = await client.put("/api/me/appearance", headers=owner, json={
                "emoji_status_id": status, "emoji_status_until": int(time.time()) + 600,
                "profile_color_id": 7, "profile_background_emoji_id": background,
            })
            assert response.status_code == 200, response.text
            mine = (await client.get("/api/me", headers=owner)).json()
            other = (await client.get("/api/users/84911", headers=viewer)).json()
            for item in (mine, other):
                assert item["emoji_status_id"] == status
                assert item["profile_background_emoji_id"] == background
                assert item["profile_color_id"] == 7
            assert (await client.put("/api/me/appearance", headers=owner,
                                     json={"profile_background_emoji_id": 0})).status_code == 200
            assert (await client.get("/api/me", headers=owner)).json()["emoji_status_id"] == status
            assert (await client.put("/api/me/appearance", headers=owner,
                                     json={"emoji_status_id": status, "emoji_status_until": 1})).status_code == 200
            expired = (await client.get("/api/users/84911", headers=viewer)).json()
            assert expired["emoji_status_id"] == 0
            assert expired["profile_background_emoji_id"] == 0
            assert expired["profile_color_id"] == 7

    run(scenario())


def test_profile_avatar_upload_set_remove_and_owner_isolation(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89501, "avatar_owner")
    add_account(api_env, 89502, "avatar_other")
    add_session(path, 89501, "avatar-owner-session")
    add_session(path, 89502, "avatar-other-session")

    image_buffer = BytesIO()
    Image.new("RGB", (4, 3), (80, 120, 180)).save(image_buffer, format="PNG")
    image_bytes = image_buffer.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer avatar-owner-session"}
            other = {"Authorization": "Bearer avatar-other-session"}

            uploaded = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/png"},
                content=image_bytes,
            )
            assert uploaded.status_code == 201
            media_id = uploaded.json()["id"]

            foreign_assignment = await client.put(
                "/api/me/avatar",
                headers=other,
                json={"media_id": media_id},
            )
            assert foreign_assignment.status_code == 404

            assigned = await client.put(
                "/api/me/avatar",
                headers=owner,
                json={"media_id": media_id},
            )
            assert assigned.status_code == 200
            assert assigned.json()["avatar_media_id"] == media_id

            profile = await client.get("/api/me", headers=owner)
            assert profile.status_code == 200
            assert profile.json()["avatar_media_id"] == media_id

            removed = await client.delete("/api/me/avatar", headers=owner)
            assert removed.status_code == 200
            assert removed.json()["avatar_media_id"] == ""

            refreshed = await client.get("/api/me", headers=owner)
            assert refreshed.status_code == 200
            assert refreshed.json()["avatar_media_id"] == ""

    run(scenario())


def test_reaction_events_reach_all_account_sessions_and_preserve_visibility(api_env) -> None:
    path, _, _, app = api_env
    for uid in (96901, 96902, 96903):
        add_account(api_env, uid, f"reaction_read_{uid}")
        add_session(path, uid, f"reaction-read-{uid}")
    add_session(path, 96902, "reaction-read-second-session")

    async def scenario() -> None:
        h = lambda uid: {"Authorization": f"Bearer reaction-read-{uid}"}
        other_session = {"Authorization": "Bearer reaction-read-second-session"}
        async with await client_for(app) as client:
            group = await client.post("/api/groups", headers=h(96901), json={"title": "Reaction read group"})
            gid = group.json()["id"]
            assert (await client.post(f"/api/groups/{gid}/members", headers=h(96901), json={"telegram_id": 96902})).status_code == 201
            channel = await client.post("/api/channels", headers=h(96901), json={"title": "Reaction read channel", "is_public": False})
            cid = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=h(96902), json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            paths = [("dm", 0, "/api/messages", {"recipient_id": 96902}, "/api/messages?with=96901"),
                     ("group", gid, f"/api/groups/{gid}/messages", {}, f"/api/groups/{gid}/messages"),
                     ("channel", cid, f"/api/channels/{cid}/messages", {}, f"/api/channels/{cid}/messages")]
            for scope, chat_id, path, payload, history in paths:
                result = await client.post(path, headers=h(96901), json={**payload, "body": "react here", "silent": True})
                assert result.status_code == 201, result.text
                mid = result.json()["id"]
                reaction_url = f"/api/messages/{mid}/reactions" if scope == "dm" else f"/api/{scope}s/{chat_id}/messages/{mid}/reactions"
                cursor = (await client.get("/api/events", headers=h(96902))).json()["latest_id"]
                assert (await client.post(reaction_url, headers=h(96902), json={"reaction": "👍"})).status_code == 200
                for recipient in (h(96902), other_session, h(96901)):
                    events = (await client.get("/api/events", headers=recipient, params={"after_id": cursor})).json()["events"]
                    event = next(e for e in events if e["scope"] == scope and e["kind"] == "reaction" and e["message_id"] == mid)
                    assert event["actor_id"] == 96902 and event["chat_id"] == chat_id
                    if scope == "dm":
                        assert {event["user_a"], event["user_b"]} == {96901, 96902}
                outsider = (await client.get("/api/events", headers=h(96903), params={"after_id": cursor})).json()["events"]
                assert not any(e["scope"] == scope and e["kind"] == "reaction" and e["message_id"] == mid for e in outsider)
                mine = (await client.get(history, headers=other_session)).json()["messages"]
                row = next(m for m in mine if m["id"] == mid)
                assert row["reaction_summary"] == "👍:1" and row["my_reactions"] == ["👍"]
                # Removing the final reaction is observable, including to another
                # session of the same account, and must clear the native UI.
                cursor = (await client.get("/api/events", headers=other_session)).json()["latest_id"]
                assert (await client.post(reaction_url, headers=h(96902), json={"reaction": "👍"})).json()["status"] == "removed"
                events = (await client.get("/api/events", headers=other_session, params={"after_id": cursor})).json()["events"]
                assert any(e["kind"] == "reaction" and e["scope"] == scope and e["message_id"] == mid for e in events)
                row = next(m for m in (await client.get(history, headers=other_session)).json()["messages"] if m["id"] == mid)
                assert row["reaction_summary"] is None and row["my_reactions"] == []
    run(scenario())


def test_atomic_reaction_sets_are_retry_safe_private_and_scoped(api_env) -> None:
    path, _, _, app = api_env
    for uid in (97001, 97002, 97003):
        add_account(api_env, uid, f"reaction_set_{uid}")
        add_session(path, uid, f"reaction-set-{uid}")
    add_session(path, 97002, "reaction-set-second")

    async def scenario() -> None:
        h = lambda uid: {"Authorization": f"Bearer reaction-set-{uid}"}
        second = {"Authorization": "Bearer reaction-set-second"}
        async with await client_for(app) as client:
            group = await client.post("/api/groups", headers=h(97001), json={"title": "Set group"})
            gid = group.json()["id"]
            assert (await client.post(f"/api/groups/{gid}/members", headers=h(97001), json={"telegram_id": 97002})).status_code == 201
            channel = await client.post("/api/channels", headers=h(97001), json={"title": "Set channel", "is_public": False})
            cid = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=h(97002), json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            cases = [("dm", 0, "/api/messages", {"recipient_id": 97002}),
                     ("group", gid, f"/api/groups/{gid}/messages", {}),
                     ("channel", cid, f"/api/channels/{cid}/messages", {})]
            refs = {}
            for scope, chat_id, url, payload in cases:
                msg = await client.post(url, headers=h(97001), json={**payload, "body": "set reactions", "silent": True})
                assert msg.status_code == 201
                mid = msg.json()["id"]
                endpoint = f"/api/messages/{mid}/reactions" if scope == "dm" else f"/api/{scope}s/{chat_id}/messages/{mid}/reactions"
                refs[scope] = (endpoint, mid)
                key = {"peer_id": 97001} if scope == "dm" else {}
                before = (await client.get("/api/events", headers=h(97001))).json()["latest_id"]
                # Two sessions performing the same operation concurrently produce
                # one change, not a second toggle or a duplicate event.
                one, two = await asyncio.gather(
                    client.put(endpoint, headers=h(97002), json={**key, "reactions": ["👍", "❤️"]}),
                    client.put(endpoint, headers=second, json={**key, "reactions": ["👍", "❤️"]}),
                )
                assert one.status_code == two.status_code == 200
                assert sorted([one.json()["status"], two.json()["status"]]) == ["unchanged", "updated"]
                assert set(two.json()["my_reactions"]) == {"👍", "❤️"}
                events = (await client.get("/api/events", headers=h(97001), params={"after_id": before})).json()["events"]
                assert len([e for e in events if e["kind"] == "reaction" and e["scope"] == scope and e["message_id"] == mid]) == 1
                # Another person's reaction survives replacement and clear.
                owner_key = {"peer_id": 97002} if scope == "dm" else {}
                assert (await client.put(endpoint, headers=h(97001), json={**owner_key, "reactions": ["👍"]})).status_code == 200
                replaced = await client.put(endpoint, headers=second, json={**key, "reactions": ["🎉"]})
                assert replaced.status_code == 200 and replaced.json()["my_reactions"] == ["🎉"]
                assert {r["reaction"]: r["count"] for r in replaced.json()["reactions"]} == {"👍": 1, "🎉": 1}
                removed = await client.put(endpoint, headers=second, json={**key, "reactions": []})
                assert removed.status_code == 200 and removed.json()["my_reactions"] == []
                assert removed.json()["reactions"] == [{"reaction": "👍", "count": 1}]

                # A big single reaction is returned as a one-shot unread animation
                # event, not persisted into ordinary history summaries.
                big_endpoint = endpoint + "/v2"
                big_payload = {**key, "reactions": ["🔥"], "big": True}
                big = await client.put(big_endpoint, headers=second, json=big_payload)
                assert big.status_code == 200, big.text
                assert big.json()["recent_reactions"] == [{
                    "user_id": 97002, "reaction": "🔥", "big": True, "unread": True,
                    "date": big.json()["recent_reactions"][0]["date"],
                }]
                assert big.json()["reactions"] == [
                    {"reaction": "👍", "count": 1},
                    {"reaction": "🔥", "count": 1},
                ]
                repeated_big = await client.put(big_endpoint, headers=second, json=big_payload)
                assert repeated_big.status_code == 200
                assert repeated_big.json()["status"] == "unchanged"
                assert repeated_big.json()["recent_reactions"] == []
                assert (await client.put(
                    big_endpoint, headers=second, json={**key, "reactions": [], "big": False}
                )).status_code == 200
                assert (await client.put(
                    big_endpoint, headers=second, json={**key, "reactions": ["👍"], "big": "true"}
                )).status_code == 400
                assert (await client.put(
                    big_endpoint, headers=second, json={**key, "reactions": ["👍", "❤️"], "big": True}
                )).status_code == 400

                for invalid in (None, "👍", ["🔥"], ["👍", "👍"], ["👍", "❤️", "😂", "😮"], [True], [{}]):
                    assert (await client.put(endpoint, headers=second, json={**key, "reactions": invalid})).status_code == 400
                denied = await client.put(endpoint, headers=h(97003), json={**key, "reactions": ["👍"]})
                assert denied.status_code in (403, 404)
                after = await client.put(endpoint, headers=second, json={**key, "reactions": []})
                assert after.json()["status"] == "unchanged" and after.json()["reactions"] == [{"reaction": "👍", "count": 1}]
            dm_url, dm_id = refs["dm"]
            for bad in (None, True, 0, 97003, 2**63):
                bad_response = await client.put(dm_url, headers=h(97002), json={"peer_id": bad, "reactions": ["🎉"]})
                assert bad_response.status_code in (400, 404)
            # A locally hidden message cannot be modified by its owner session.
            assert (await client.delete(f"/api/messages/{dm_id}?for=me", headers=h(97002))).status_code == 200
            assert (await client.put(dm_url, headers=h(97002), json={"peer_id": 97001, "reactions": ["🎉"]})).status_code == 404
            assert (await client.post(dm_url, headers=h(97002), json={"reaction": "🎉"})).status_code == 404
            # Membership and channel access are rechecked at the moment of the write.
            with db_split.sqlite_connect(path) as db:
                db.execute("DELETE FROM group_members WHERE group_id=? AND telegram_id=97002", (gid,))
                db.execute("DELETE FROM channel_members WHERE channel_id=? AND telegram_id=97002", (cid,))
                db.commit()
            for scope in ("group", "channel"):
                assert (await client.put(refs[scope][0], headers=h(97002), json={"reactions": ["🎉"]})).status_code == 403
    run(scenario())


def test_cloud_drafts_sync_and_enforce_chat_access(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 95101, "draft_owner")
    add_account(api_env, 95102, "draft_member")
    add_account(api_env, 95103, "draft_outsider")
    add_session(path, 95101, "draft-owner-session")
    add_session(path, 95102, "draft-member-session")
    add_session(path, 95103, "draft-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer draft-owner-session"}
            member = {"Authorization": "Bearer draft-member-session"}
            outsider = {"Authorization": "Bearer draft-outsider-session"}

            # DM drafts are private to the account that created them, even when
            # both participants can access the conversation itself.
            saved_dm = await client.put(
                "/api/drafts", headers=owner,
                json={"scope": "dm", "peer_id": 95102, "body": "private DM draft"},
            )
            assert saved_dm.status_code == 200
            own_dm = await client.get(
                "/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 95102},
            )
            assert own_dm.json()["draft"]["body"] == "private DM draft"
            other_dm = await client.get(
                "/api/drafts", headers=member, params={"scope": "dm", "peer_id": 95101},
            )
            assert other_dm.status_code == 200 and other_dm.json()["draft"] is None

            # Group drafts require current membership and remain per-user.
            created_group = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Draft Group", "username": "draft_group", "description": ""},
            )
            assert created_group.status_code == 201
            group_id = created_group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members", headers=owner,
                json={"username": "draft_member"},
            )
            assert joined.status_code == 201
            saved_group = await client.put(
                "/api/drafts", headers=owner,
                json={"scope": "group", "peer_id": group_id, "body": "owner group draft"},
            )
            assert saved_group.status_code == 200
            member_group = await client.get(
                "/api/drafts", headers=member, params={"scope": "group", "peer_id": group_id},
            )
            assert member_group.status_code == 200 and member_group.json()["draft"] is None
            assert (await client.get(
                "/api/drafts", headers=outsider, params={"scope": "group", "peer_id": group_id},
            )).status_code == 403

            # Private channel drafts are inaccessible before invite join.
            created_channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Draft Channel", "is_public": False},
            )
            assert created_channel.status_code == 201
            channel_id = created_channel.json()["id"]
            invite_link = created_channel.json()["invite_link"]
            saved_channel = await client.put(
                "/api/drafts", headers=owner,
                json={"scope": "channel", "peer_id": channel_id, "body": "owner channel draft"},
            )
            assert saved_channel.status_code == 200
            denied_channel = await client.get(
                "/api/drafts", headers=member, params={"scope": "channel", "peer_id": channel_id},
            )
            assert denied_channel.status_code == 403
            joined_channel = await client.post(
                "/api/channels/join", headers=member, json={"invite_link": invite_link},
            )
            assert joined_channel.status_code == 200
            member_channel = await client.get(
                "/api/drafts", headers=member, params={"scope": "channel", "peer_id": channel_id},
            )
            assert member_channel.status_code == 200 and member_channel.json()["draft"] is None

            # Draft size and scope are validated; clearing is idempotent.
            too_large = await client.put(
                "/api/drafts", headers=owner,
                json={"scope": "dm", "peer_id": 95102, "body": "x" * 4001},
            )
            assert too_large.status_code == 400
            deleted = await client.delete(
                "/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 95102},
            )
            assert deleted.status_code == 200 and deleted.json()["status"] == "deleted"
            missing = await client.delete(
                "/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 95102},
            )
            assert missing.status_code == 200 and missing.json()["status"] == "not_found"
            assert (await client.get(
                "/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 95102},
            )).json()["draft"] is None

    run(scenario())


def test_cloud_draft_list_pagination_privacy_and_revoked_access(api_env) -> None:
    path, _store, _bot, app = api_env
    for uid, name in ((96001, "list_owner"), (96002, "list_peer"), (96003, "list_member")):
        add_account(api_env, uid, name)
        add_session(path, uid, f"list-session-{uid}")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer list-session-96001"}
            member = {"Authorization": "Bearer list-session-96003"}
            assert (await client.get("/api/drafts/list")).status_code == 401
            for params in ({"after_scope": "dm"}, {"after_peer_id": 1},
                           {"after_scope": "invalid", "after_peer_id": 1}):
                assert (await client.get("/api/drafts/list", headers=owner, params=params)).status_code == 400
            for limit in (0, 201):
                assert (await client.get("/api/drafts/list", headers=owner, params={"limit": limit})).status_code == 422

            group = await client.post("/api/groups", headers=owner, json={
                "title": "Draft list group", "username": "draftlistgroup", "description": ""})
            assert group.status_code == 201
            gid = group.json()["id"]
            assert (await client.post(f"/api/groups/{gid}/members", headers=owner,
                                      json={"username": "list_member"})).status_code == 201
            channel = await client.post("/api/channels", headers=owner, json={
                "title": "Draft list channel", "is_public": False})
            assert channel.status_code == 201
            cid = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=member,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            cases = [(owner, "dm", 96001, "saved messages"),
                     (owner, "dm", 96002, "private"),
                     (owner, "group", gid, "group"),
                     (owner, "channel", cid, "channel"),
                     (member, "group", gid, "member group"),
                     (member, "channel", cid, "member channel")]
            for headers, scope, peer, body in cases:
                result = await client.put("/api/drafts", headers=headers,
                                          json={"scope": scope, "peer_id": peer, "body": body})
                assert result.status_code == 200, result.text

            # Traverse every page and check stable order, exclusivity and isolation.
            seen = []
            cursor = {}
            while True:
                page = await client.get("/api/drafts/list", headers=owner, params={"limit": 1, **cursor})
                assert page.status_code == 200, page.text
                data = page.json()
                seen.extend(data["drafts"])
                cursor = data["next_cursor"]
                if cursor is None:
                    break
            assert [(d["scope"], d["peer_id"], d["body"]) for d in seen] == [
                ("channel", cid, "channel"), ("dm", 96001, "saved messages"),
                ("dm", 96002, "private"), ("group", gid, "group")]
            assert all(isinstance(d["updated_at"], int) for d in seen)
            assert {d["body"] for d in (await client.get("/api/drafts/list", headers=member)).json()["drafts"]} == {"member group", "member channel"}
            # Access revoked after saving: omit stale rows without leaking or deleting them.
            with db_split.sqlite_connect(path) as db:
                db.execute("INSERT INTO blocked_users(owner_telegram_id,blocked_telegram_id,created_at) VALUES(?,?,?)", (96002, 96001, 1))
                db.execute("DELETE FROM group_members WHERE group_id=? AND telegram_id=?", (gid, 96003))
                db.execute("DELETE FROM channel_members WHERE channel_id=? AND telegram_id=?", (cid, 96003))
                db.commit()
            assert {d["body"] for d in (await client.get("/api/drafts/list", headers=owner)).json()["drafts"]} == {"saved messages", "group", "channel"}
            assert (await client.get("/api/drafts/list", headers=member)).json() == {"drafts": [], "next_cursor": None}
            with db_split.sqlite_connect(path) as db:
                assert db.execute("SELECT count(*) FROM cloud_drafts").fetchone()[0] == 6
                db.execute("DELETE FROM blocked_users")
                db.execute("UPDATE accounts SET is_banned=1 WHERE telegram_id=96002")
                db.commit()
            assert "private" not in {d["body"] for d in (await client.get("/api/drafts/list", headers=owner)).json()["drafts"]}

    run(scenario())


def test_cloud_draft_versions_compare_and_swap_and_legacy_writes(api_env) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 96101, "version_owner")
    add_account(api_env, 96102, "version_peer")
    add_session(path, 96101, "version-owner-1")
    add_session(path, 96101, "version-owner-2")
    add_session(path, 96102, "version-peer")

    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {"Authorization": "Bearer version-owner-1"}
            b = {"Authorization": "Bearer version-owner-2"}
            peer = {"Authorization": "Bearer version-peer"}
            key = {"scope": "dm", "peer_id": 96102}
            get = lambda headers: client.get("/api/drafts", headers=headers, params=key)
            async def save(headers, text, **extra):
                return await client.put("/api/drafts", headers=headers, json={**key, "body": text, **extra})
            async def delete(headers, **extra):
                return await client.delete("/api/drafts", headers=headers, params={**key, **extra})

            assert (await get(a)).json() == {"draft": None, "revision": 0}
            for invalid in (True, None, -1, 1.5, "1", 2**63):
                assert (await save(a, "invalid", expected_revision=invalid)).status_code == 400
            assert (await delete(a, expected_revision=-1)).status_code == 422
            assert (await delete(a, expected_revision=2**63)).status_code == 422
            # Both sessions start at zero: only one may commit.
            results = await asyncio.gather(save(a, "first", expected_revision=0),
                                           save(b, "second", expected_revision=0))
            assert sorted(r.status_code for r in results) == [200, 409]
            winner = next(r.json()["body"] for r in results if r.status_code == 200)
            loser = next(r for r in results if r.status_code == 409)
            assert loser.json()["detail"] == {"code": "DRAFT_CONFLICT", "revision": 1}
            saved = (await get(b)).json()
            assert saved["draft"]["body"] == winner and saved["revision"] == 1
            assert (await client.get("/api/drafts/list", headers=b)).json()["drafts"][0]["revision"] == 1
            # Old clients do not use CAS, but their writes invalidate stale versions.
            assert (await save(a, "legacy" )).json()["revision"] == 2
            assert (await save(b, "stale", expected_revision=1)).status_code == 409
            assert (await delete(b, expected_revision=1)).status_code == 409
            assert (await delete(b, expected_revision=2)).json()["revision"] == 3
            assert (await get(a)).json() == {"draft": None, "revision": 3}
            assert (await save(a, "resurrection", expected_revision=2)).status_code == 409
            assert (await delete(a, expected_revision=3)).json()["revision"] == 3
            assert (await save(a, "new", expected_revision=3)).json()["revision"] == 4
            # Even direct legacy SQL writes and deletes are revisioned.
            with db_split.sqlite_connect(path) as db:
                db.execute("UPDATE cloud_drafts SET body='direct' WHERE owner_telegram_id=?", (96101,))
                db.commit()
            assert (await get(a)).json()["revision"] == 5
            with db_split.sqlite_connect(path) as db:
                db.execute("DELETE FROM cloud_drafts WHERE owner_telegram_id=?", (96101,))
                db.commit()
            assert (await get(a)).json() == {"draft": None, "revision": 6}
            # Revisions belong to the owner, not to the other participant.
            peer_key = {"scope": "dm", "peer_id": 96101}
            assert (await client.get("/api/drafts", headers=peer, params=peer_key)).json()["revision"] == 0
            assert (await save(a, "again", expected_revision=5)).status_code == 409

    run(scenario())


def test_cloud_draft_versions_removed_with_account(api_env) -> None:
    path, store, _bot, app = api_env
    number = add_account(api_env, 96301, "deleted_draft_owner")
    add_account(api_env, 96302, "deleted_draft_peer")
    add_session(path, 96301, "deleted-draft-owner")

    async def save() -> None:
        async with await client_for(app) as client:
            result = await client.put("/api/drafts", headers={"Authorization": "Bearer deleted-draft-owner"},
                                      json={"scope": "dm", "peer_id": 96302, "body": "private"})
            assert result.json()["revision"] == 1
    run(save())
    assert run(store.delete_number(number, 96301))
    with db_split.sqlite_connect(path) as db:
        assert db.execute("SELECT count(*) FROM cloud_draft_versions WHERE owner_telegram_id=96301").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM cloud_drafts WHERE owner_telegram_id=96301").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM cloud_draft_changes WHERE owner_telegram_id=96301").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM cloud_draft_change_counters WHERE owner_telegram_id=96301").fetchone()[0] == 0


def test_cloud_draft_version_upgrade_preserves_old_rows(api_env) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 96201, "old_draft_owner")
    add_account(api_env, 96202, "old_draft_peer")
    add_session(path, 96201, "old-draft-owner")
    with db_split.sqlite_connect(path) as db:
        for name in ("draft_revision_insert", "draft_revision_update", "draft_revision_delete", "draft_key_immutable"):
            db.execute(f"DROP TRIGGER messenger.{name}")
        db.execute("DROP TABLE messenger.cloud_draft_versions")
        db.execute("INSERT INTO cloud_drafts(owner_telegram_id,scope,peer_id,body,updated_at) VALUES(96201,'dm',96202,'old content',123)")
        db.commit()
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))  # idempotent: never reset a version on restart

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer old-draft-owner"}
            key = {"scope": "dm", "peer_id": 96202}
            old = (await client.get("/api/drafts", headers=headers, params=key)).json()
            assert old["draft"]["body"] == "old content" and old["revision"] == 0
            put = await client.put("/api/drafts", headers=headers, json={**key, "body": "updated", "expected_revision": 0})
            assert put.json()["revision"] == 1
    run(scenario())
    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        assert db.execute("SELECT revision FROM cloud_draft_versions WHERE owner_telegram_id=96201").fetchone()[0] == 1


def test_cloud_draft_changes_pagination_coalescing_and_deletions(api_env) -> None:
    path, _store, _bot, app = api_env
    for uid in (96401, 96402, 96403):
        add_account(api_env, uid, f"changes_{uid}")
        add_session(path, uid, f"changes-session-{uid}")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer changes-session-96401"}
            other = {"Authorization": "Bearer changes-session-96402"}
            assert (await client.get("/api/drafts/changes")).status_code == 401
            assert (await client.get("/api/drafts/changes", headers=owner)).json() == {
                "changes": [], "cursor": 0, "latest_cursor": 0}
            assert (await client.get("/api/drafts/changes", headers=owner, params={"after": 1})).status_code == 400
            for params in ({"after": -1}, {"after": 2**63}, {"limit": 0}, {"limit": 201}):
                assert (await client.get("/api/drafts/changes", headers=owner, params=params)).status_code == 422

            async def put(peer_id, body):
                r = await client.put("/api/drafts", headers=owner,
                                     json={"scope": "dm", "peer_id": peer_id, "body": body})
                assert r.status_code == 200, r.text
            async def feed(after=0, limit=100):
                r = await client.get("/api/drafts/changes", headers=owner,
                                     params={"after": after, "limit": limit})
                assert r.status_code == 200, r.text
                return r.json()

            # Sequence is owner-specific, coalesced and excludes draft contents.
            await put(96401, "saved secret")
            await put(96402, "peer secret")
            await put(96403, "third secret")
            page = await feed(limit=1)
            assert page == {"changes": [{"scope": "dm", "peer_id": 96401, "seq": 1,
                                          "revision": 1, "deleted": False}],
                            "cursor": 1, "latest_cursor": 3}
            # Update an already paged key and delete a not-yet-paged key.
            await put(96401, "updated secret")
            r = await client.delete("/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 96402})
            assert r.json()["revision"] == 2
            page2 = await feed(after=page["cursor"], limit=1)
            assert page2["changes"][0]["peer_id"] == 96403 and page2["cursor"] == 3
            page3 = await feed(after=page2["cursor"], limit=1)
            assert page3["changes"][0] == {"scope": "dm", "peer_id": 96401, "seq": 4,
                                           "revision": 2, "deleted": False}
            page4 = await feed(after=page3["cursor"], limit=1)
            assert page4["changes"][0] == {"scope": "dm", "peer_id": 96402, "seq": 5,
                                           "revision": 2, "deleted": True}
            assert page4["cursor"] == page4["latest_cursor"] == 5
            assert (await feed(after=5))["changes"] == []
            # An idempotent deletion or failed CAS does not create a change.
            await client.delete("/api/drafts", headers=owner, params={"scope": "dm", "peer_id": 96402})
            assert (await client.put("/api/drafts", headers=owner, json={"scope": "dm", "peer_id": 96402,
                      "body": "stale", "expected_revision": 0})).status_code == 409
            assert (await feed(after=5))["cursor"] == 5
            assert (await client.get("/api/drafts/changes", headers=other)).json() == {
                "changes": [], "cursor": 0, "latest_cursor": 0}
            # Direct older database writers are included and do not leak text.
            with db_split.sqlite_connect(path) as db:
                db.execute("UPDATE cloud_drafts SET body='direct secret' WHERE owner_telegram_id=? AND peer_id=?", (96401, 96403))
                db.commit()
                assert db.execute("SELECT count(*) FROM cloud_draft_changes WHERE owner_telegram_id=96401").fetchone()[0] == 3
                assert [r[1] for r in db.execute("PRAGMA messenger.table_info(cloud_draft_changes)")] == [
                    "owner_telegram_id", "scope", "peer_id", "seq"]
            changed = await feed(after=5)
            assert changed["changes"][0] == {"scope": "dm", "peer_id": 96403, "seq": 6,
                                             "revision": 2, "deleted": False}
            assert "secret" not in str(changed)
            run_again = await feed(after=5)
            assert run_again == changed  # failed/lost response can safely be retried

    run(scenario())


def test_cloud_draft_changes_filter_revoked_access_and_advance(api_env) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 96501, "changes_creator")
    add_account(api_env, 96502, "changes_member")
    add_session(path, 96501, "changes-creator")
    add_session(path, 96502, "changes-member")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer changes-creator"}
            member = {"Authorization": "Bearer changes-member"}
            group = await client.post("/api/groups", headers=owner, json={
                "title": "Changes group", "username": "changesgroup", "description": ""})
            gid = group.json()["id"]
            assert (await client.post(f"/api/groups/{gid}/members", headers=owner,
                                      json={"username": "changes_member"})).status_code == 201
            channel = await client.post("/api/channels", headers=owner, json={"title": "Changes channel", "is_public": False})
            cid = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=member,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            for scope, peer in (("dm", 96501), ("group", gid), ("channel", cid)):
                assert (await client.put("/api/drafts", headers=member, json={"scope": scope, "peer_id": peer, "body": "private"})).status_code == 200
            with db_split.sqlite_connect(path) as db:
                db.execute("INSERT INTO blocked_users(owner_telegram_id,blocked_telegram_id,created_at) VALUES(96501,96502,1)")
                db.execute("DELETE FROM group_members WHERE group_id=? AND telegram_id=96502", (gid,))
                db.execute("DELETE FROM channel_members WHERE channel_id=? AND telegram_id=96502", (cid,))
                db.commit()
            filtered = (await client.get("/api/drafts/changes", headers=member)).json()
            assert filtered == {"changes": [], "cursor": 3, "latest_cursor": 3}
            # Hidden entries remain stored; access regain requires list rescan.
            with db_split.sqlite_connect(path) as db:
                assert db.execute("SELECT count(*) FROM cloud_draft_changes WHERE owner_telegram_id=96502").fetchone()[0] == 3
                db.execute("DELETE FROM blocked_users WHERE owner_telegram_id=96501 AND blocked_telegram_id=96502")
                db.commit()
            assert (await client.get("/api/drafts/changes", headers=member, params={"after": 3})).json()["changes"] == []
            assert (await client.get("/api/drafts/list", headers=member)).json()["drafts"][0]["scope"] == "dm"

    run(scenario())


def test_cloud_draft_changes_upgrade_requires_initial_list(api_env) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 96601, "changes_old_owner")
    add_account(api_env, 96602, "changes_old_peer")
    add_session(path, 96601, "changes-old-owner")
    with db_split.sqlite_connect(path) as db:
        for name in ("draft_change_insert", "draft_change_update", "draft_change_delete"):
            db.execute(f"DROP TRIGGER messenger.{name}")
        db.execute("DROP TABLE messenger.cloud_draft_changes")
        db.execute("DROP TABLE messenger.cloud_draft_change_counters")
        db.execute("INSERT INTO cloud_drafts(owner_telegram_id,scope,peer_id,body,updated_at) VALUES(96601,'dm',96602,'old',1)")
        db.commit()
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))

    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer changes-old-owner"}
            # Capture before snapshot: the pre-upgrade row has no change entry.
            feed = (await client.get("/api/drafts/changes", headers=headers)).json()
            assert feed == {"changes": [], "cursor": 0, "latest_cursor": 0}
            listed = (await client.get("/api/drafts/list", headers=headers)).json()["drafts"]
            assert len(listed) == 1 and listed[0]["body"] == "old"
            result = await client.put("/api/drafts", headers=headers,
                                      json={"scope": "dm", "peer_id": 96602, "body": "new"})
            assert result.status_code == 200
            after = (await client.get("/api/drafts/changes", headers=headers, params={"after": feed["latest_cursor"]})).json()
            assert after["changes"][0]["peer_id"] == 96602 and after["changes"][0]["revision"] == 2
    run(scenario())
    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        assert db.execute("SELECT last_seq FROM cloud_draft_change_counters WHERE owner_telegram_id=96601").fetchone()[0] == 1


def test_contact_notes_are_private_and_removed_with_contact(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 95201, "note_owner")
    add_account(api_env, 95202, "note_contact")
    add_session(path, 95201, "note-owner-session")
    add_session(path, 95202, "note-contact-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer note-owner-session"}
            contact = {"Authorization": "Bearer note-contact-session"}
            added = await client.post("/api/contacts", headers=owner, json={"user_id": 95202})
            assert added.status_code == 201
            saved = await client.put(
                "/api/contacts/95202/note", headers=owner,
                json={"note": "Met through the WaysGram project"},
            )
            assert saved.status_code == 200
            owner_list = await client.get("/api/contacts", headers=owner)
            assert owner_list.status_code == 200
            assert owner_list.json()["contacts"][0]["note"] == "Met through the WaysGram project"

            # The other account has a separate contact record and cannot read this note.
            reverse_added = await client.post("/api/contacts", headers=contact, json={"user_id": 95201})
            assert reverse_added.status_code == 201
            reverse_list = await client.get("/api/contacts", headers=contact)
            assert reverse_list.status_code == 200
            assert reverse_list.json()["contacts"][0]["note"] == ""

            invalid = await client.put(
                "/api/contacts/95202/note", headers=owner, json={"note": "x" * 501},
            )
            assert invalid.status_code == 400
            removed = await client.delete("/api/contacts/95202", headers=owner)
            assert removed.status_code == 200
            readded = await client.post("/api/contacts", headers=owner, json={"user_id": 95202})
            assert readded.status_code == 201
            cleared = await client.get("/api/contacts", headers=owner)
            assert cleared.json()["contacts"][0]["note"] == ""

            not_a_contact = await client.put(
                "/api/contacts/95202/note", headers=contact, json={"note": "Not permitted"},
            )
            assert not_a_contact.status_code == 404

    run(scenario())



def test_pinned_messages_cover_direct_group_and_channel_permissions(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 95301, "pin_owner")
    add_account(api_env, 95302, "pin_peer")
    add_account(api_env, 95303, "pin_admin")
    add_account(api_env, 95304, "pin_member")
    add_account(api_env, 95305, "pin_outsider")
    for user_id, token in [
        (95301, "pin-owner-session"),
        (95302, "pin-peer-session"),
        (95303, "pin-admin-session"),
        (95304, "pin-member-session"),
        (95305, "pin-outsider-session"),
    ]:
        add_session(path, user_id, token)

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer pin-owner-session"}
            peer = {"Authorization": "Bearer pin-peer-session"}
            admin = {"Authorization": "Bearer pin-admin-session"}
            member = {"Authorization": "Bearer pin-member-session"}
            outsider = {"Authorization": "Bearer pin-outsider-session"}

            # Direct messages: either participant can pin and unpin, outsiders cannot.
            direct = await client.post(
                "/api/messages", headers=owner,
                json={"recipient_id": 95302, "body": "Pin this direct message"},
            )
            assert direct.status_code == 201
            direct_id = direct.json()["id"]
            pinned_dm = await client.post(
                "/api/pins", headers=peer,
                json={"scope": "dm", "peer_id": 95301, "message_id": direct_id},
            )
            assert pinned_dm.status_code == 200 and pinned_dm.json()["status"] == "pinned"
            duplicate_dm = await client.post(
                "/api/pins", headers=owner,
                json={"scope": "dm", "peer_id": 95302, "message_id": direct_id},
            )
            assert duplicate_dm.status_code == 200 and duplicate_dm.json()["status"] == "already_pinned"
            listed_dm = await client.get(
                "/api/pins", headers=owner, params={"scope": "dm", "peer_id": 95302},
            )
            assert listed_dm.status_code == 200
            assert listed_dm.json()["pinned_messages"][0]["body"] == "Pin this direct message"
            denied_dm = await client.post(
                "/api/pins", headers=outsider,
                json={"scope": "dm", "peer_id": 95301, "message_id": direct_id},
            )
            assert denied_dm.status_code == 404
            unpinned_dm = await client.delete(
                "/api/pins", headers=owner,
                params={"scope": "dm", "peer_id": 95302, "message_id": direct_id},
            )
            assert unpinned_dm.status_code == 200 and unpinned_dm.json()["status"] == "unpinned"

            # Groups: only owners and admins can pin; all members can read the pin list.
            created_group = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Pinned Group", "username": "pinned_group", "description": ""},
            )
            assert created_group.status_code == 201
            group_id = created_group.json()["id"]
            for username in ("pin_admin", "pin_member"):
                joined = await client.post(
                    f"/api/groups/{group_id}/members", headers=owner,
                    json={"username": username},
                )
                assert joined.status_code == 201
            promoted = await client.post(
                f"/api/groups/{group_id}/admins", headers=owner,
                json={"telegram_id": 95303},
            )
            assert promoted.status_code == 201
            group_post = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "Pin this group message"},
            )
            assert group_post.status_code == 201
            group_message_id = group_post.json()["id"]
            restricted_pins = await client.put(
                f"/api/groups/{group_id}/send-permissions", headers=owner,
                json={"default_send_restrictions": 4096},
            )
            assert restricted_pins.status_code == 200, restricted_pins.text
            denied_group = await client.post(
                "/api/pins", headers=member,
                json={"scope": "group", "peer_id": group_id, "message_id": group_message_id},
            )
            assert denied_group.status_code == 403
            pinned_group = await client.post(
                "/api/pins", headers=admin,
                json={"scope": "group", "peer_id": group_id, "message_id": group_message_id},
            )
            assert pinned_group.status_code == 200
            listed_group = await client.get(
                "/api/pins", headers=member, params={"scope": "group", "peer_id": group_id},
            )
            assert listed_group.status_code == 200
            assert listed_group.json()["count"] == 1
            denied_group_list = await client.get(
                "/api/pins", headers=outsider, params={"scope": "group", "peer_id": group_id},
            )
            assert denied_group_list.status_code == 403

            # Channels: viewers can read pins, while only channel admins can change them.
            created_channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Pinned Channel", "username": "pinned_channel"},
            )
            assert created_channel.status_code == 201
            channel_id = created_channel.json()["id"]
            channel_post = await client.post(
                f"/api/channels/{channel_id}/messages", headers=owner,
                json={"body": "Pin this channel post"},
            )
            assert channel_post.status_code == 201
            channel_message_id = channel_post.json()["id"]
            appointed = await client.post(
                f"/api/channels/{channel_id}/admins", headers=owner,
                json={"telegram_id": 95303},
            )
            assert appointed.status_code == 201
            channel_admin_details = await client.get(f"/api/channels/{channel_id}", headers=admin)
            assert channel_admin_details.json()["is_admin"] is True
            channel_admin_list = await client.get("/api/channels", headers=admin)
            assert any(c["id"] == channel_id and c["is_admin"] for c in channel_admin_list.json()["channels"])
            assert not (await client.get(f"/api/channels/{channel_id}", headers=member)).json()["is_admin"]
            denied_channel = await client.post(
                "/api/pins", headers=member,
                json={"scope": "channel", "peer_id": channel_id, "message_id": channel_message_id},
            )
            assert denied_channel.status_code == 403
            pinned_channel = await client.post(
                "/api/pins", headers=admin,
                json={"scope": "channel", "peer_id": channel_id, "message_id": channel_message_id},
            )
            assert pinned_channel.status_code == 200
            listed_channel = await client.get(
                "/api/pins", headers=outsider,
                params={"scope": "channel", "peer_id": channel_id},
            )
            assert listed_channel.status_code == 200
            assert listed_channel.json()["pinned_messages"][0]["body"] == "Pin this channel post"
            removed_channel_pin = await client.delete(
                "/api/pins", headers=owner,
                params={"scope": "channel", "peer_id": channel_id, "message_id": channel_message_id},
            )
            assert removed_channel_pin.status_code == 200

    run(scenario())



def test_typing_indicators_expire_and_respect_chat_membership(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 95401, "typing_owner")
    add_account(api_env, 95402, "typing_peer")
    add_account(api_env, 95403, "typing_outsider")
    add_session(path, 95401, "typing-owner-session")
    add_session(path, 95402, "typing-peer-session")
    add_session(path, 95403, "typing-outsider-session")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer typing-owner-session"}
            peer = {"Authorization": "Bearer typing-peer-session"}
            outsider = {"Authorization": "Bearer typing-outsider-session"}

            started = await client.put(
                "/api/typing", headers=peer,
                json={"scope": "dm", "peer_id": 95401, "is_typing": True},
            )
            assert started.status_code == 200
            assert started.json()["expires_at"] > 0
            visible = await client.get(
                "/api/typing", headers=owner,
                params={"scope": "dm", "peer_id": 95402},
            )
            assert visible.status_code == 200
            assert [item["id"] for item in visible.json()["typing_users"]] == [95402]
            assert "phone" not in str(visible.json())

            # The typing state is directional: the sender does not see their own indicator.
            own = await client.get(
                "/api/typing", headers=peer,
                params={"scope": "dm", "peer_id": 95401},
            )
            assert own.status_code == 200 and own.json()["count"] == 0

            stopped = await client.put(
                "/api/typing", headers=peer,
                json={"scope": "dm", "peer_id": 95401, "is_typing": False},
            )
            assert stopped.status_code == 200 and stopped.json()["expires_at"] is None
            cleared = await client.get(
                "/api/typing", headers=owner,
                params={"scope": "dm", "peer_id": 95402},
            )
            assert cleared.status_code == 200 and cleared.json()["count"] == 0

            invalid = await client.put(
                "/api/typing", headers=peer,
                json={"scope": "dm", "peer_id": 95401, "is_typing": "yes"},
            )
            assert invalid.status_code == 400

            # Blocking either direction prevents typing state from being shared.
            blocked = await client.post("/api/blocks", headers=owner, json={"user_id": 95402})
            assert blocked.status_code == 201
            denied_dm = await client.put(
                "/api/typing", headers=peer,
                json={"scope": "dm", "peer_id": 95401, "is_typing": True},
            )
            assert denied_dm.status_code == 403
            await client.delete("/api/blocks/95402", headers=owner)

            # Group typing is visible only to current members.
            created = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Typing Group", "username": "typing_group", "description": ""},
            )
            assert created.status_code == 201
            group_id = created.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members", headers=owner,
                json={"username": "typing_peer"},
            )
            assert joined.status_code == 201
            group_started = await client.put(
                "/api/typing", headers=peer,
                json={"scope": "group", "peer_id": group_id, "is_typing": True},
            )
            assert group_started.status_code == 200
            group_visible = await client.get(
                "/api/typing", headers=owner,
                params={"scope": "group", "peer_id": group_id},
            )
            assert group_visible.status_code == 200
            assert [item["id"] for item in group_visible.json()["typing_users"]] == [95402]
            denied_group = await client.get(
                "/api/typing", headers=outsider,
                params={"scope": "group", "peer_id": group_id},
            )
            assert denied_group.status_code == 403

            # Expired state is removed and never shown as current activity.
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "UPDATE typing_indicator_sessions SET expires_at=? WHERE scope='group' AND chat_id=?",
                    (int(time.time()) - 1, group_id),
                )
            expired = await client.get(
                "/api/typing", headers=owner,
                params={"scope": "group", "peer_id": group_id},
            )
            assert expired.status_code == 200 and expired.json()["count"] == 0

    run(scenario())



def test_public_profile_shows_only_mutual_contacts_and_common_groups(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for user_id, username in [
        (95501, "common_viewer"),
        (95502, "common_profile"),
        (95503, "common_person"),
        (95504, "viewer_only"),
        (95505, "target_only"),
    ]:
        add_account(api_env, user_id, username)
    for user_id, token in [
        (95501, "common-viewer-session"),
        (95502, "common-profile-session"),
    ]:
        add_session(path, user_id, token)

    async def scenario() -> None:
        async with await client_for(app) as client:
            viewer = {"Authorization": "Bearer common-viewer-session"}
            target = {"Authorization": "Bearer common-profile-session"}

            # One private group is shared; the other groups are deliberately not.
            shared_group = await client.post(
                "/api/groups", headers=viewer,
                json={"title": "Shared Group", "username": "shared_group", "description": ""},
            )
            assert shared_group.status_code == 201
            shared_id = shared_group.json()["id"]
            joined = await client.post(
                f"/api/groups/{shared_id}/members", headers=viewer,
                json={"telegram_id": 95502},
            )
            assert joined.status_code == 201

            viewer_group = await client.post(
                "/api/groups", headers=viewer,
                json={"title": "Viewer Only", "username": "viewer_only_group", "description": ""},
            )
            assert viewer_group.status_code == 201
            target_group = await client.post(
                "/api/groups", headers=target,
                json={"title": "Target Only", "username": "target_only_group", "description": ""},
            )
            assert target_group.status_code == 201

            # Mutual contacts are the intersection of the two private contact lists.
            for user_id in (95503, 95504):
                added = await client.post("/api/contacts", headers=viewer, json={"user_id": user_id})
                assert added.status_code == 201
            for user_id in (95503, 95505):
                added = await client.post("/api/contacts", headers=target, json={"user_id": user_id})
                assert added.status_code == 201

            response = await client.get("/api/users/95502", headers=viewer)
            assert response.status_code == 200
            profile = response.json()
            assert [group["id"] for group in profile["common_groups"]] == [shared_id]
            assert [contact["id"] for contact in profile["common_contacts"]] == [95503]
            assert "phone" not in profile
            assert "stars" not in profile
            assert "token" not in str(profile)

    run(scenario())



def test_shared_media_history_filters_and_enforces_access(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 95601, "shared_owner")
    add_account(api_env, 95602, "shared_peer")
    add_account(api_env, 95603, "shared_outsider")
    add_session(path, 95601, "shared-owner-session")
    add_session(path, 95602, "shared-peer-session")
    add_session(path, 95603, "shared-outsider-session")

    image_buffer = BytesIO()
    Image.new("RGB", (4, 4), (40, 90, 160)).save(image_buffer, format="PNG")
    image_bytes = image_buffer.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer shared-owner-session"}
            peer = {"Authorization": "Bearer shared-peer-session"}
            outsider = {"Authorization": "Bearer shared-outsider-session"}

            first_upload = await client.post(
                "/api/media/images", headers={**owner, "Content-Type": "image/png"}, content=image_bytes,
            )
            second_upload = await client.post(
                "/api/media/images", headers={**peer, "Content-Type": "image/png"}, content=image_bytes,
            )
            assert first_upload.status_code == second_upload.status_code == 201
            first_media_id = first_upload.json()["id"]
            second_media_id = second_upload.json()["id"]

            first_message = await client.post(
                "/api/messages", headers=owner,
                json={"recipient_id": 95602, "media_id": first_media_id},
            )
            second_message = await client.post(
                "/api/messages", headers=peer,
                json={"recipient_id": 95601, "media_id": second_media_id},
            )
            assert first_message.status_code == second_message.status_code == 201

            first_page = await client.get(
                "/api/media/shared", headers=owner,
                params={"scope": "dm", "peer_id": 95602, "kind": "image", "limit": 1},
            )
            assert first_page.status_code == 200
            assert first_page.json()["count"] == 1
            assert first_page.json()["has_more"] is True
            assert first_page.json()["media"][0]["media_type"] == "image/png"
            assert first_page.json()["media"][0]["url"].startswith("/api/media/")
            second_page = await client.get(
                "/api/media/shared", headers=owner,
                params={
                    "scope": "dm", "peer_id": 95602,
                    "kind": "image", "before_id": first_page.json()["next_before_id"],
                },
            )
            assert second_page.status_code == 200
            assert second_page.json()["count"] == 1
            assert second_page.json()["has_more"] is False
            assert first_page.json()["media"][0]["message_id"] > second_page.json()["media"][0]["message_id"]

            document_filter = await client.get(
                "/api/media/shared", headers=owner,
                params={"scope": "dm", "peer_id": 95602, "kind": "document"},
            )
            assert document_filter.status_code == 200 and document_filter.json()["count"] == 0
            outsider_dm = await client.get(
                "/api/media/shared", headers=outsider,
                params={"scope": "dm", "peer_id": 95601},
            )
            assert outsider_dm.status_code == 200 and outsider_dm.json()["count"] == 0

            # Group media is visible to members but not outsiders.
            group = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Shared Media Group", "username": "shared_media_group"},
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            joined = await client.post(
                f"/api/groups/{group_id}/members", headers=owner,
                json={"telegram_id": 95602},
            )
            assert joined.status_code == 201
            group_post = await client.post(
                f"/api/groups/{group_id}/messages", headers=owner,
                json={"media_id": first_media_id},
            )
            assert group_post.status_code == 201
            group_media = await client.get(
                "/api/media/shared", headers=peer,
                params={"scope": "group", "peer_id": group_id},
            )
            assert group_media.status_code == 200 and group_media.json()["count"] == 1
            group_denied = await client.get(
                "/api/media/shared", headers=outsider,
                params={"scope": "group", "peer_id": group_id},
            )
            assert group_denied.status_code == 403

            # Private-channel media requires invite membership.
            channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Private Shared Media", "is_public": False},
            )
            assert channel.status_code == 201
            channel_id = channel.json()["id"]
            channel_post = await client.post(
                f"/api/channels/{channel_id}/messages", headers=owner,
                json={"media_id": first_media_id},
            )
            assert channel_post.status_code == 201
            channel_denied = await client.get(
                "/api/media/shared", headers=peer,
                params={"scope": "channel", "peer_id": channel_id},
            )
            assert channel_denied.status_code == 403
            joined_channel = await client.post(
                "/api/channels/join", headers=peer,
                json={"invite_link": channel.json()["invite_link"]},
            )
            assert joined_channel.status_code == 200
            channel_media = await client.get(
                "/api/media/shared", headers=peer,
                params={"scope": "channel", "peer_id": channel_id, "kind": "image"},
            )
            assert channel_media.status_code == 200 and channel_media.json()["count"] == 1

    run(scenario())



def test_group_invites_enforce_expiry_usage_limits_and_admin_permissions(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for user_id, username in [
        (95701, "invite_owner"),
        (95702, "invite_admin"),
        (95703, "invite_member"),
        (95704, "invite_guest"),
    ]:
        add_account(api_env, user_id, username)
        add_session(path, user_id, f"group-invite-session-{user_id}")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer group-invite-session-95701"}
            admin = {"Authorization": "Bearer group-invite-session-95702"}
            member = {"Authorization": "Bearer group-invite-session-95703"}
            guest = {"Authorization": "Bearer group-invite-session-95704"}

            created = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Invite Group", "username": "invite_group", "description": ""},
            )
            assert created.status_code == 201
            group_id = created.json()["id"]

            joined_admin = await client.post(
                f"/api/groups/{group_id}/members", headers=owner,
                json={"telegram_id": 95702},
            )
            assert joined_admin.status_code == 201
            promoted = await client.post(
                f"/api/groups/{group_id}/admins", headers=owner,
                json={"telegram_id": 95702},
            )
            assert promoted.status_code == 201

            denied_member_create = await client.post(
                f"/api/groups/{group_id}/invites", headers=member,
                json={"expires_in_hours": 24},
            )
            assert denied_member_create.status_code == 403

            invalid_limit = await client.post(
                f"/api/groups/{group_id}/invites", headers=admin,
                json={"expires_in_hours": 24, "max_uses": 0},
            )
            assert invalid_limit.status_code == 400

            invite = await client.post(
                f"/api/groups/{group_id}/invites", headers=admin,
                json={"expires_in_hours": 24, "max_uses": 1},
            )
            assert invite.status_code == 201
            invite_link = invite.json()["invite_link"]
            assert invite_link == "https://t.wg/invite_group"
            token = invite.json()["invite_token"]
            assert len(token) == 22

            with db_split.sqlite_connect(path) as db:
                stored_hash = db.execute(
                    "SELECT token_hash FROM group_invites WHERE group_id=?",
                    (group_id,),
                ).fetchone()[0]
                assert stored_hash != token
                assert stored_hash == hashlib.sha256(token.encode()).hexdigest()

            preview = await client.get(invite_link)
            assert preview.status_code == 200
            assert preview.json()["group_id"] == group_id
            assert preview.json()["title"] == "Invite Group"

            joined = await client.post(
                "/api/groups/join", headers=guest,
                json={"invite_token": token},
            )
            assert joined.status_code == 200
            assert joined.json()["joined"] is True
            assert joined.json()["already_member"] is False

            repeated = await client.post(
                "/api/groups/join", headers=guest,
                json={"invite_token": token},
            )
            assert repeated.status_code == 200
            assert repeated.json()["already_member"] is True

            exhausted = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": token},
            )
            assert exhausted.status_code == 410

            outsider_revoke = await client.delete(
                f"/api/groups/{group_id}/invites/{token}", headers=member,
            )
            assert outsider_revoke.status_code == 403

            second_invite = await client.post(
                f"/api/groups/{group_id}/invites", headers=owner,
                json={"expires_in_hours": 24},
            )
            assert second_invite.status_code == 201
            second_token = second_invite.json()["invite_token"]
            revoked = await client.delete(
                f"/api/groups/{group_id}/invites/{second_token}", headers=admin,
            )
            assert revoked.status_code == 200
            assert (await client.get(f"/api/groups/invites/{second_token}")).status_code == 404
            revoked_join = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": second_token},
            )
            assert revoked_join.status_code == 404

            # Expired links remain unusable even when a valid token is supplied.
            expiring = await client.post(
                f"/api/groups/{group_id}/invites", headers=owner,
                json={"expires_in_hours": 1},
            )
            assert expiring.status_code == 201
            expiring_token = expiring.json()["invite_token"]
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "UPDATE group_invites SET expires_at=? WHERE token_hash=?",
                    (int(time.time()) - 1, hashlib.sha256(expiring_token.encode()).hexdigest()),
                )
            expired_preview = await client.get(f"/api/groups/invites/{expiring_token}")
            assert expired_preview.status_code == 404
            expired_join = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": expiring_token},
            )
            assert expired_join.status_code == 410

    run(scenario())



def test_group_invite_join_requests_require_admin_approval(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for user_id, username in [
        (95801, "approval_owner"),
        (95802, "approval_admin"),
        (95803, "approval_member"),
        (95804, "approval_guest"),
    ]:
        add_account(api_env, user_id, username)
        add_session(path, user_id, f"group-approval-session-{user_id}")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer group-approval-session-95801"}
            admin = {"Authorization": "Bearer group-approval-session-95802"}
            member = {"Authorization": "Bearer group-approval-session-95803"}
            guest = {"Authorization": "Bearer group-approval-session-95804"}

            created = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Approval Group", "username": "approval_group", "description": ""},
            )
            assert created.status_code == 201
            group_id = created.json()["id"]
            joined_admin = await client.post(
                f"/api/groups/{group_id}/members", headers=owner,
                json={"telegram_id": 95802},
            )
            assert joined_admin.status_code == 201
            promoted = await client.post(
                f"/api/groups/{group_id}/admins", headers=owner,
                json={"telegram_id": 95802},
            )
            assert promoted.status_code == 201

            permanent = await client.post(f"/api/groups/{group_id}/invites", headers=admin,
                                          json={"expires_in_seconds": None})
            assert permanent.status_code == 201 and permanent.json()["expires_at"] is None
            short = await client.post(f"/api/groups/{group_id}/invites", headers=admin,
                                      json={"expires_in_seconds": 60})
            assert short.status_code == 201 and short.json()["expires_at"] > 0

            invite = await client.post(
                f"/api/groups/{group_id}/invites", headers=admin,
                json={"expires_in_hours": 24, "max_uses": 1, "require_approval": True},
            )
            assert invite.status_code == 201
            assert invite.json()["require_approval"] is True
            link = invite.json()["invite_link"]
            assert link == "https://t.wg/approval_group"
            token = invite.json()["invite_token"]

            # Public groups use their username as the share link; invite-specific
            # settings are exercised with the token returned alongside the link.
            preview = await client.get(f"/api/groups/invites/{token}")
            assert preview.status_code == 200
            assert preview.json()["require_approval"] is True

            request = await client.post(
                "/api/groups/join", headers=guest,
                json={"invite_token": token},
            )
            assert request.status_code == 200
            assert request.json()["join_requested"] is True
            assert request.json()["joined"] is False
            assert (await client.get(f"/api/groups/{group_id}", headers=guest)).status_code == 403

            repeated = await client.post(
                "/api/groups/join", headers=guest,
                json={"invite_token": token},
            )
            assert repeated.status_code == 200
            assert repeated.json()["join_requested"] is True

            listed = await client.get(
                f"/api/groups/{group_id}/join-requests", headers=admin,
            )
            assert listed.status_code == 200
            assert listed.json()["count"] == 1
            assert listed.json()["requests"][0]["telegram_id"] == 95804
            filtered = await client.get(f"/api/groups/{group_id}/join-requests", headers=admin,
                                        params={"invite_token": token, "q": "APPROVAL_GUEST", "limit": 1})
            assert filtered.status_code == 200 and filtered.json()["count"] == 1
            item = filtered.json()["requests"][0]
            next_page = await client.get(f"/api/groups/{group_id}/join-requests", headers=admin,
                                         params={"after_date": item["requested_at"], "after_user": item["telegram_id"]})
            assert next_page.json()["count"] == 1 and next_page.json()["requests"] == []
            other_token = permanent.json()["invite_token"]
            empty = await client.get(f"/api/groups/{group_id}/join-requests", headers=admin,
                                     params={"invite_token": other_token})
            assert empty.json()["count"] == 0
            denied_list = await client.get(
                f"/api/groups/{group_id}/join-requests", headers=member,
            )
            assert denied_list.status_code == 403

            admin_details = (await client.get(f"/api/groups/{group_id}", headers=admin)).json()
            assert admin_details["requests_pending"] == 1
            assert admin_details["recent_requesters"] == [95804]

            denied_approve = await client.post(
                f"/api/groups/{group_id}/join-requests/95804/approve", headers=member,
            )
            assert denied_approve.status_code == 403

            approved = await client.post(
                f"/api/groups/{group_id}/join-requests/95804/approve", headers=admin,
            )
            assert approved.status_code == 200
            assert approved.json()["approved"] is True
            assert approved.json()["joined"] is True
            joined_details = await client.get(f"/api/groups/{group_id}", headers=guest)
            assert joined_details.status_code == 200
            assert joined_details.json()["my_role"] == "member"
            with db_split.sqlite_connect(path) as db:
                uses = db.execute(
                    "SELECT uses FROM group_invites WHERE token_hash=?",
                    (hashlib.sha256(token.encode()).hexdigest(),),
                ).fetchone()[0]
                assert uses == 1

            exhausted = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": token},
            )
            assert exhausted.status_code == 410

            declined_invite = await client.post(
                f"/api/groups/{group_id}/invites", headers=owner,
                json={"expires_in_hours": 24, "require_approval": True},
            )
            assert declined_invite.status_code == 201
            declined_token = declined_invite.json()["invite_token"]
            declined_request = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": declined_token},
            )
            assert declined_request.status_code == 200
            assert declined_request.json()["join_requested"] is True
            member_details = (await client.get(f"/api/groups/{group_id}", headers=guest)).json()
            assert member_details["requests_pending"] == 0
            assert member_details["recent_requesters"] == []
            declined = await client.post(
                f"/api/groups/{group_id}/join-requests/95803/decline", headers=owner,
            )
            assert declined.status_code == 200
            assert declined.json()["declined"] is True
            declined_list = await client.get(
                f"/api/groups/{group_id}/join-requests", headers=owner,
            )
            assert declined_list.status_code == 200
            assert declined_list.json()["count"] == 0

            # A user may submit a new request after the previous one was declined.
            requested_again = await client.post(
                "/api/groups/join", headers=member,
                json={"invite_token": declined_token},
            )
            assert requested_again.status_code == 200
            assert requested_again.json()["join_requested"] is True

    run(scenario())



def test_group_slow_mode_enforces_per_member_interval_and_admin_exemption(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for user_id, username in [
        (95901, "slow_owner"),
        (95902, "slow_admin"),
        (95903, "slow_member"),
        (95904, "slow_outsider"),
    ]:
        add_account(api_env, user_id, username)
        add_session(path, user_id, f"slow-mode-session-{user_id}")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer slow-mode-session-95901"}
            admin = {"Authorization": "Bearer slow-mode-session-95902"}
            member = {"Authorization": "Bearer slow-mode-session-95903"}
            outsider = {"Authorization": "Bearer slow-mode-session-95904"}

            created = await client.post(
                "/api/groups", headers=owner,
                json={"title": "Slow Mode Group", "username": "slow_mode_group", "description": ""},
            )
            assert created.status_code == 201
            group_id = created.json()["id"]
            for user_id in (95902, 95903):
                joined = await client.post(
                    f"/api/groups/{group_id}/members", headers=owner,
                    json={"telegram_id": user_id},
                )
                assert joined.status_code == 201
            promoted = await client.post(
                f"/api/groups/{group_id}/admins", headers=owner,
                json={"telegram_id": 95902},
            )
            assert promoted.status_code == 201

            invalid_bool = await client.put(
                f"/api/groups/{group_id}/slow-mode", headers=owner,
                json={"seconds": True},
            )
            assert invalid_bool.status_code == 400
            invalid_value = await client.put(
                f"/api/groups/{group_id}/slow-mode", headers=owner,
                json={"seconds": 7},
            )
            assert invalid_value.status_code == 400

            denied = await client.put(
                f"/api/groups/{group_id}/slow-mode", headers=member,
                json={"seconds": 10},
            )
            assert denied.status_code == 403

            enabled = await client.put(
                f"/api/groups/{group_id}/slow-mode", headers=admin,
                json={"seconds": 10},
            )
            assert enabled.status_code == 200
            assert enabled.json()["slow_mode_seconds"] == 10

            details = await client.get(f"/api/groups/{group_id}", headers=member)
            assert details.status_code == 200
            assert details.json()["slow_mode_seconds"] == 10

            first = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "First message"},
            )
            assert first.status_code == 201

            blocked = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "Too soon"},
            )
            assert blocked.status_code == 429
            assert blocked.headers.get("retry-after") is not None
            assert "Медленный режим" in blocked.json()["detail"]

            # Simulate elapsed delay without making the suite sleep.
            with db_split.sqlite_connect(path) as db:
                db.execute(
                    "UPDATE group_messages SET created_at=? WHERE id=?",
                    (int(time.time()) - 11, first.json()["id"]),
                )
            after_wait = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "Delay elapsed"},
            )
            assert after_wait.status_code == 201

            # Group administrators are not held by member slow mode.
            admin_first = await client.post(
                f"/api/groups/{group_id}/messages", headers=admin,
                json={"body": "Admin message one"},
            )
            admin_second = await client.post(
                f"/api/groups/{group_id}/messages", headers=admin,
                json={"body": "Admin message two"},
            )
            assert admin_first.status_code == admin_second.status_code == 201

            outsider_message = await client.post(
                f"/api/groups/{group_id}/messages", headers=outsider,
                json={"body": "Not a member"},
            )
            assert outsider_message.status_code == 403

            disabled = await client.put(
                f"/api/groups/{group_id}/slow-mode", headers=owner,
                json={"seconds": 0},
            )
            assert disabled.status_code == 200
            unrestricted_first = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "Slow mode disabled one"},
            )
            unrestricted_second = await client.post(
                f"/api/groups/{group_id}/messages", headers=member,
                json={"body": "Slow mode disabled two"},
            )
            assert unrestricted_first.status_code == unrestricted_second.status_code == 201

    run(scenario())



def test_push_device_registration_is_bound_to_the_active_session(api_env, monkeypatch) -> None:
    path, _auth_store, _fake_bot, app = api_env
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT_FILE", "")
    add_account(api_env, 96101, "push_owner")
    add_account(api_env, 96102, "push_second")
    add_session(path, 96101, "push-owner-session")
    add_session(path, 96101, "push-owner-other-session")
    add_session(path, 96102, "push-second-session")
    device_token = "fcm-test-registration-token-96101"

    async def scenario() -> None:
        async with await client_for(app) as client:
            missing_auth = await client.post(
                "/api/push/register",
                json={"token": device_token},
            )
            assert missing_auth.status_code == 401

            owner = {"Authorization": "Bearer push-owner-session"}
            second = {"Authorization": "Bearer push-second-session"}
            invalid = await client.post(
                "/api/push/register",
                headers=owner,
                json={"token": "short"},
            )
            assert invalid.status_code == 400

            unsupported = await client.post(
                "/api/push/register",
                headers=owner,
                json={"token": device_token, "platform": "ios"},
            )
            assert unsupported.status_code == 400

            registered = await client.post(
                "/api/push/register",
                headers=owner,
                json={"token": device_token, "platform": "android"},
            )
            assert registered.status_code == 200
            assert registered.json() == {"status": "registered", "platform": "android"}

            token_hash = hashlib.sha256(device_token.encode()).hexdigest()
            session_hash = hashlib.sha256(b"push-owner-session").hexdigest()
            with db_split.sqlite_connect(path) as db:
                record = db.execute(
                    """SELECT token_hash,token_value,telegram_id,session_token_hash,platform
                       FROM push_devices WHERE token_hash=?""",
                    (token_hash,),
                ).fetchone()
            assert record == (token_hash, device_token, 96101, session_hash, "android")

            # A token moved to a different authenticated account cannot remain attached
            # to the previous account or session.
            moved = await client.post(
                "/api/push/register",
                headers=second,
                json={"token": device_token},
            )
            assert moved.status_code == 200
            with db_split.sqlite_connect(path) as db:
                rows = db.execute(
                    """SELECT telegram_id,session_token_hash FROM push_devices
                       WHERE token_hash=?""",
                    (token_hash,),
                ).fetchall()
            assert rows == [(
                96102,
                hashlib.sha256(b"push-second-session").hexdigest(),
            )]

            # Re-register on the first account, then revoke that specific session.
            registered_again = await client.post(
                "/api/push/register",
                headers=owner,
                json={"token": device_token},
            )
            assert registered_again.status_code == 200
            survivor = {"Authorization": "Bearer push-owner-other-session"}
            revoked = await client.post(
                "/api/auth/sessions/revoke-others",
                headers=survivor,
            )
            assert revoked.status_code == 200
            with db_split.sqlite_connect(path) as db:
                remaining = db.execute(
                    "SELECT COUNT(*) FROM push_devices WHERE token_hash=?",
                    (token_hash,),
                ).fetchone()[0]
                old_session = db.execute(
                    "SELECT COUNT(*) FROM api_sessions WHERE token_hash=?",
                    (session_hash,),
                ).fetchone()[0]
            assert remaining == 0
            assert old_session == 0

            config = await client.get("/api/config")
            assert config.status_code == 200
            assert config.json()["push_notifications"] is True
            assert config.json()["push_delivery_ready"] is False

    run(scenario())


def test_firebase_service_account_assertion_is_signed() -> None:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    import base64
    import json

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    credentials = {
        "project_id": "waysgram-test",
        "client_email": "push-test@example.invalid",
        "private_key": private_pem,
    }
    assertion = messenger_api._firebase_assertion(credentials, 1_800_000_000)
    header_part, claims_part, signature_part = assertion.split(".")
    decode = lambda value: base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    header = json.loads(decode(header_part))
    claims = json.loads(decode(claims_part))
    assert header == {"alg": "RS256", "typ": "JWT"}
    assert claims["iss"] == credentials["client_email"]
    assert claims["scope"] == messenger_api.FCM_SCOPE
    assert claims["iat"] == 1_800_000_000
    assert claims["exp"] == 1_800_003_600
    private_key.public_key().verify(
        decode(signature_part),
        f"{header_part}.{claims_part}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_direct_message_media_album_is_atomic_grouped_and_private(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89501, "album_sender")
    add_account(api_env, 89502, "album_recipient")
    add_account(api_env, 89503, "album_intruder")
    add_session(path, 89501, "album-sender-session")
    add_session(path, 89502, "album-recipient-session")
    add_session(path, 89503, "album-intruder-session")

    image_bytes = BytesIO()
    Image.new("RGB", (3, 2), (80, 120, 180)).save(image_bytes, format="PNG")
    image_payload = image_bytes.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer album-sender-session"}
            recipient = {"Authorization": "Bearer album-recipient-session"}
            intruder = {"Authorization": "Bearer album-intruder-session"}

            media_ids = []
            uploaded_image = await client.post(
                "/api/media/images",
                headers={**sender, "Content-Type": "image/png"},
                content=image_payload,
            )
            assert uploaded_image.status_code == 201
            media_ids.append(uploaded_image.json()["id"])

            video_bytes = b"\x00\x00\x00\x18ftypisom" + (b"\x00" * 8)
            uploaded_video = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "video/mp4",
                    "X-Filename": "direct-album-clip.mp4",
                },
                content=video_bytes,
            )
            assert uploaded_video.status_code == 201
            assert uploaded_video.json()["mime_type"] == "video/mp4"
            media_ids.append(uploaded_video.json()["id"])

            payload = {
                "recipient_id": 89502,
                "body": "Фото с поездки",
                "media_ids": media_ids,
            }
            sent = await client.post(
                "/api/messages/album",
                headers={**sender, "Idempotency-Key": "album-idempotency-key-0001"},
                json=payload,
            )
            assert sent.status_code == 201
            album = sent.json()
            assert album["status"] == "sent"
            assert album["count"] == 2
            assert len(album["messages"]) == 2
            album_id = album["album_id"]
            assert len(album_id) == 32
            assert [item["media_album_index"] for item in album["messages"]] == [0, 1]
            assert [item["media_type"] for item in album["messages"]] == ["image/png", "video/mp4"]
            assert all(item["media_album_id"] == album_id for item in album["messages"])
            assert all(item["media_album_count"] == 2 for item in album["messages"])
            assert album["messages"][0]["body"] == "Фото с поездки"
            assert album["messages"][1]["body"] == ""

            repeated = await client.post(
                "/api/messages/album",
                headers={**sender, "Idempotency-Key": "album-idempotency-key-0001"},
                json=payload,
            )
            assert repeated.status_code == 201
            assert repeated.json()["album_id"] == album_id
            assert [item["id"] for item in repeated.json()["messages"]] == [
                item["id"] for item in album["messages"]
            ]

            history = await client.get("/api/messages?with=89501", headers=recipient)
            assert history.status_code == 200
            received = [
                item for item in history.json()["messages"]
                if item.get("media_album_id") == album_id
            ]
            assert len(received) == 2
            assert [item["media_album_index"] for item in received] == [0, 1]

            for media_id in media_ids:
                allowed = await client.get(f"/api/media/{media_id}", headers=recipient)
                denied = await client.get(f"/api/media/{media_id}", headers=intruder)
                assert allowed.status_code == 200
                assert denied.status_code == 404

            with sqlite3.connect(path) as db:
                db.execute("UPDATE accounts SET stars=40 WHERE telegram_id=89501")
            fee = await client.put("/api/me/message-fee", headers=recipient, json={"stars": 5})
            assert fee.status_code == 200
            paid_headers = {**sender, "Idempotency-Key": "paid-album-idempotency-key"}
            blocked = await client.post("/api/messages/album", headers=paid_headers, json=payload)
            assert blocked.status_code == 402 and blocked.json()["detail"]["stars"] == 10
            paid_payload = {**payload, "approved_fee_stars": 10}
            paid = await client.post("/api/messages/album", headers=paid_headers, json=paid_payload)
            assert paid.status_code == 201, paid.text
            assert [item["paid_message_stars"] for item in paid.json()["messages"]] == [5, 5]
            duplicate = await client.post("/api/messages/album", headers=paid_headers, json=paid_payload)
            assert duplicate.json()["album_id"] == paid.json()["album_id"]
            with sqlite3.connect(path) as db:
                assert db.execute("SELECT stars FROM accounts WHERE telegram_id=89501").fetchone()[0] == 30

    run(scenario())


def test_retired_mtproto_gift_is_available_from_historical_catalog(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 88101, "retired_gift_user")
    add_session(path, 88101, "retired-gift-session")
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET stars=200 WHERE telegram_id=88101")
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute(
            """INSERT INTO telegram_gift_sync_state(id,last_synced_at,gift_count,source)
               VALUES(1,?,0,'telegram_bot_api')""",
            (now,),
        )
        db.execute(
            """INSERT INTO telegram_mtproto_gift_catalog
               (gift_id,title,source_payload,is_available,synced_at)
               VALUES(?,?,?,?,?)""",
            (
                "retired_987654",
                "Исторический подарок",
                '{"id":"retired_987654","title":"Исторический подарок"}',
                0,
                now - 86400,
            ),
        )
        db.execute(
            """INSERT INTO telegram_gift_prices
               (gift_id,price_stars,supply,sold,updated_at)
               VALUES(?,50,2,0,?)""",
            ("retired_987654", now),
        )

    async def scenario() -> None:
        async with await client_for(app) as client:
            auth = {"Authorization": "Bearer retired-gift-session"}
            catalog = await client.get("/api/telegram/gifts?all=1", headers=auth)
            assert catalog.status_code == 200
            gift = next(
                item for item in catalog.json()["gifts"]
                if item["id"] == "retired_987654"
            )
            assert gift["title"] == "Исторический подарок"
            assert gift["catalog_source"] == "telegram_mtproto"
            assert gift["for_sale"] is True

            purchase = await client.post(
                "/api/telegram/gifts/retired_987654/purchase",
                headers={**auth, "Idempotency-Key": "retired-gift-purchase-0001"},
                json={},
            )
            assert purchase.status_code == 201
            assert purchase.json()["gift"]["gift_name"] == "Исторический подарок"

            inventory = await client.get("/api/me/gifts", headers=auth)
            assert inventory.status_code == 200
            assert inventory.json()["gifts"][0]["telegram_gift_id"] == "retired_987654"

    run(scenario())

    admin_rows = run(bot_module.telegram_gift_rows())
    retired = next(row for row in admin_rows if row["id"] == "retired_987654")
    assert retired["catalog_source"] == "telegram_mtproto"
    assert retired["telegram_available"] is False


def test_manual_telegram_gift_id_without_catalog_metadata_is_purchasable_in_waysgram(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 88102, "manual_gift_user")
    add_session(path, 88102, "manual-gift-session")
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET stars=100 WHERE telegram_id=88102")
        db.execute(
            """INSERT INTO telegram_gift_sync_state(id,last_synced_at,gift_count,source)
               VALUES(1,?,0,'telegram_bot_api')""",
            (now,),
        )
        db.execute(
            """INSERT INTO telegram_gift_prices
               (gift_id,price_stars,supply,sold,updated_at)
               VALUES('5807641025165919973',25,2,0,?)""",
            (now,),
        )

    async def scenario() -> None:
        async with await client_for(app) as client:
            auth = {"Authorization": "Bearer manual-gift-session"}
            catalog = await client.get("/api/telegram/gifts?all=1", headers=auth)
            assert catalog.status_code == 200
            gift = next(item for item in catalog.json()["gifts"] if item["id"] == "5807641025165919973")
            assert gift["catalog_source"] == "waysgram_manual"
            assert gift["title"] == "Подарок Telegram"
            assert gift["for_sale"] is True
            assert gift["sticker"]["url"].endswith("/5807641025165919973/sticker")

            purchase = await client.post(
                "/api/telegram/gifts/5807641025165919973/purchase",
                headers={**auth, "Idempotency-Key": "manual-gift-purchase-0001"},
                json={},
            )
            assert purchase.status_code == 201
            assert purchase.json()["gift"]["gift_name"] == "Подарок Telegram"

            inventory = await client.get("/api/me/gifts", headers=auth)
            assert inventory.status_code == 200
            assert inventory.json()["gifts"][0]["telegram_gift_id"] == "5807641025165919973"
            assert inventory.json()["gifts"][0]["gift_name"] == "Подарок Telegram"

            sticker = await client.get(
                "/api/telegram/gifts/5807641025165919973/sticker",
                headers=auth,
            )
            assert sticker.status_code == 404

    run(scenario())

    manual_rows = run(bot_module.telegram_gift_rows())
    manual = next(row for row in manual_rows if row["id"] == "5807641025165919973")
    assert manual["catalog_source"] == "waysgram_manual"
    assert manual["telegram_available"] is False

def test_admin_labels_are_exposed_on_account_and_channel_profiles(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 85001, "label_viewer")
    add_account(api_env, 85002, "label_target")
    token = "label-viewer-session"
    add_session(path, 85001, token)
    headers = {"Authorization": f"Bearer {token}"}

    async def scenario() -> None:
        async with await client_for(app) as client:
            created = await client.post(
                "/api/channels",
                headers=headers,
                json={"username": "label_target_channel", "title": "Label Target Channel"},
            )
            assert created.status_code == 201
            channel_id = created.json()["id"]

            now = int(time.time())
            with db_split.sqlite_connect(path) as db:
                cursor = db.execute(
                    "INSERT INTO waysgram_labels(label_text,color,created_by,created_at) VALUES(?,?,?,?)",
                    ("Official", "#1769AA", 424242, now),
                )
                label_id = int(cursor.lastrowid)
                db.executemany(
                    """INSERT INTO waysgram_label_assignments
                       (label_id,target_type,target_id,assigned_by,assigned_at)
                       VALUES(?,?,?,?,?)""",
                    [
                        (label_id, "account", 85002, 424242, now),
                        (label_id, "channel", channel_id, 424242, now),
                    ],
                )

            profile = await client.get("/api/users/85002", headers=headers)
            assert profile.status_code == 200
            assert profile.json()["labels"] == [{"text": "Official", "color": "#1769AA"}]

            channel = await client.get(f"/api/channels/{channel_id}", headers=headers)
            assert channel.status_code == 200
            assert channel.json()["labels"] == [{"text": "Official", "color": "#1769AA"}]

            searched = await client.get("/api/users?q=label_target", headers=headers)
            assert searched.status_code == 200
            assert searched.json()["users"][0]["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            added = await client.post(
                "/api/contacts", headers=headers, json={"user_id": 85002}
            )
            assert added.status_code == 201
            contacts = await client.get("/api/contacts", headers=headers)
            assert contacts.status_code == 200
            assert contacts.json()["contacts"][0]["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            sent = await client.post(
                "/api/messages", headers=headers,
                json={"recipient_id": 85002, "body": "Label directory test"},
            )
            assert sent.status_code == 201
            conversations = await client.get("/api/conversations", headers=headers)
            assert conversations.status_code == 200
            labeled_conversation = next(
                item for item in conversations.json()["conversations"]
                if item["id"] == 85002
            )
            assert labeled_conversation["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            blocked = await client.post(
                "/api/blocks", headers=headers, json={"user_id": 85002}
            )
            assert blocked.status_code == 201
            blocks = await client.get("/api/blocks", headers=headers)
            assert blocks.status_code == 200
            assert blocks.json()["blocked_users"][0]["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            channels = await client.get("/api/channels", headers=headers)
            assert channels.status_code == 200
            listed_channel = next(
                item for item in channels.json()["channels"]
                if item["id"] == channel_id
            )
            assert listed_channel["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            added_admin = await client.post(
                f"/api/channels/{channel_id}/admins",
                headers=headers,
                json={"telegram_id": 85002},
            )
            assert added_admin.status_code == 201
            admins = await client.get(
                f"/api/channels/{channel_id}/admins", headers=headers
            )
            assert admins.status_code == 200
            target_admin = next(
                item for item in admins.json()["admins"]
                if item["telegram_id"] == 85002
            )
            assert target_admin["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

            group = await client.post(
                "/api/groups", headers=headers, json={"title": "Label Test Group"}
            )
            assert group.status_code == 201
            group_id = group.json()["id"]
            added_member = await client.post(
                f"/api/groups/{group_id}/members",
                headers=headers,
                json={"telegram_id": 85002},
            )
            assert added_member.status_code == 201
            group_detail = await client.get(
                f"/api/groups/{group_id}", headers=headers
            )
            assert group_detail.status_code == 200
            target_member = next(
                item for item in group_detail.json()["members"]
                if item["telegram_id"] == 85002
            )
            assert target_member["labels"] == [
                {"text": "Official", "color": "#1769AA"}
            ]

    run(scenario())


def test_mtproto_sticker_proxy_falls_back_without_catalog_row(api_env) -> None:
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88120, "plush_preview_user")
    add_session(path, 88120, "plush-preview-session")

    class FakeMTProtoProvider:
        async def download_sticker_preview(self, gift_id: str):
            assert gift_id == "5936013938331222567"
            return test_preview_png(), "image/png"

        async def download_sticker(self, gift_id: str):
            assert gift_id == "5936013938331222567"
            return test_preview_png(), "image/png"

    provider = FakeMTProtoProvider()
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/telegram/gifts/5936013938331222567/sticker",
                headers={"Authorization": "Bearer plush-preview-session"},
            )
            assert response.status_code == 200
            assert response.content.startswith(bytes.fromhex("89504e470d0a1a0a"))
            assert response.headers["content-type"].startswith("image/png")

    run(scenario())

def test_video_gift_preview_prefers_mtproto_over_bot_api_thumbnail(api_env, monkeypatch) -> None:
    # Exercise the upstream path when no bundled original is available.
    monkeypatch.setattr(messenger_api, "_bundled_gift_artwork", lambda gift_id, animated: None)
    path, auth_store, fake_bot, _old_app = api_env
    gift_id = "5936013938331222567"
    add_account(api_env, 88121, "plush_pepe_preview_user")
    add_session(path, 88121, "plush-pepe-preview-session")

    expected_webm = bytes.fromhex("1a45dfa3") + b"plush-pepe-mtproto-video"

    class FakeMTProtoClient:
        def __init__(self):
            self.document = SimpleNamespace(
                id=9902,
                dc_id=2,
                size=len(expected_webm),
                mime_type="video/webm",
                attributes=[],
                thumbs=[],
            )
            self.gift = SimpleNamespace(
                id=int(gift_id),
                title="Telegram Gift",
                sticker=self.document,
                stars=25,
                limited=True,
                sold_out=False,
            )

        async def __call__(self, request):
            return SimpleNamespace(gifts=[self.gift])

        async def download_media(self, document, file=bytes, thumb=None):
            assert document is self.document
            return expected_webm

    provider = TelegramMTProtoGiftCatalog(FakeMTProtoClient())
    run(provider.sync(path))

    wrong_bot_thumbnail = test_preview_png()
    bot_fetch_calls: list[str] = []

    async def fake_fetch_telegram_sticker(bot, file_id: str, preferred_mime: str = ""):
        bot_fetch_calls.append(file_id)
        return wrong_bot_thumbnail, "image/png"

    monkeypatch.setattr(messenger_api, "fetch_telegram_sticker", fake_fetch_telegram_sticker)

    with db_split.sqlite_connect(path) as db:
        db.execute(
            """INSERT INTO telegram_gift_catalog
               (gift_id,title,sticker_file_id,sticker_is_video,sticker_mime_type,
                source_payload,synced_at)
               VALUES(?,?,?,?,?,?,?)""",
            (gift_id, "Plush Pepe", "stale-bot-thumbnail", 0, "image/png", "{}", int(time.time())),
        )
        db.execute(
            "UPDATE telegram_gift_sync_state SET source='telegram_bot_api' WHERE id=1"
        )
        db.commit()

    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                f"/api/telegram/gifts/{gift_id}/sticker",
                headers={"Authorization": "Bearer plush-pepe-preview-session"},
            )
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("video/webm")
            assert response.content == expected_webm
            assert bot_fetch_calls == []

    run(scenario())



class FakeAttributesProvider:
    """MTProto provider that exposes Telegram's official upgrade attributes."""

    def __init__(self, tmp_path: Path):
        self.asset_directory = tmp_path / "gift_assets"
        self.asset_directory.mkdir(parents=True, exist_ok=True)
        self.attribute_requests = []
        self.document_requests = []
        self.prefetch_calls = 0

    def asset_path(self, document_id: int, database_path=None):
        return self.asset_directory / f"{int(document_id)}.bin"

    async def attributes(self, database_path, gift_id: str, refresh: bool = False):
        self.attribute_requests.append((gift_id, refresh))
        return [
            {
                "kind": "model",
                "name": "Gucci Leap",
                "position": 0,
                "rarity": "rare",
                "permille": 10,
                "document_id": 7001,
                "dc_id": 2,
                "mime_type": "application/x-tgsticker",
                "size": 2048,
                "center_color": None,
                "edge_color": None,
                "pattern_color": None,
                "text_color": None,
            },
            {
                "kind": "pattern",
                "name": "Cheese",
                "position": 0,
                "rarity": "",
                "permille": 5,
                "document_id": 7002,
                "dc_id": 2,
                "mime_type": "application/x-tgsticker",
                "size": 1024,
                "center_color": None,
                "edge_color": None,
                "pattern_color": None,
                "text_color": None,
            },
            {
                "kind": "backdrop",
                "name": "Purple",
                "position": 0,
                "rarity": "",
                "permille": 10,
                "document_id": 0,
                "dc_id": None,
                "mime_type": "",
                "size": None,
                "center_color": 11431086,
                "edge_color": 8669060,
                "pattern_color": 4656199,
                "text_color": 15977459,
            },
        ]

    async def download_attribute(self, database_path, gift_id: str, document_id: int):
        self.document_requests.append((gift_id, document_id))
        return b"\x1f\x8b\x08telegram-model-animation", "application/x-tgsticker"

    def prefetch_state(self):
        return {"enabled": True, "running": False, "total": 3, "done": 3, "failed": 0}

    async def start_prefetch(self, database_path, gift_ids=None):
        self.prefetch_calls += 1
        return {"enabled": True, "running": True, "total": 3, "done": 0, "failed": 0}


def test_telegram_gift_attributes_endpoint_returns_official_documents(
    api_env, tmp_path: Path
) -> None:
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88130, "attributes_user")
    add_session(path, 88130, "attributes-session")
    provider = FakeAttributesProvider(tmp_path)
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/telegram/gifts/123456789/attributes",
                headers={"Authorization": "Bearer attributes-session"},
            )
        assert response.status_code == 200
        payload = response.json()
        assert [model["name"] for model in payload["models"]] == ["Gucci Leap"]
        assert payload["models"][0]["document_id"] == 7001
        assert payload["models"][0]["mime_type"] == "application/x-tgsticker"
        assert payload["models"][0]["url"] == "/api/telegram/gifts/123456789/attributes/7001"
        assert payload["models"][0]["rarity"] == "rare"
        assert payload["patterns"][0]["name"] == "Cheese"
        assert payload["backdrops"][0]["center_color"] == 11431086
        assert payload["count"] == 3

    run(scenario())


def test_telegram_gift_attribute_document_streams_the_animation(
    api_env, tmp_path: Path
) -> None:
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88131, "attribute_document_user")
    add_session(path, 88131, "attribute-document-session")
    provider = FakeAttributesProvider(tmp_path)
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/telegram/gifts/123456789/attributes/7001",
                headers={"Authorization": "Bearer attribute-document-session"},
            )
        assert response.status_code == 200
        assert response.content.startswith(b"\x1f\x8b\x08")
        assert response.headers["content-type"].startswith("application/x-tgsticker")
        assert provider.document_requests == [("123456789", 7001)]

    run(scenario())


def test_telegram_gift_prefetch_endpoints_prepare_the_whole_catalog(
    api_env, tmp_path: Path
) -> None:
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88132, "prefetch_user")
    add_session(path, 88132, "prefetch-session")
    provider = FakeAttributesProvider(tmp_path)
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            started = await client.post(
                "/api/telegram/gifts/prefetch",
                headers={"Authorization": "Bearer prefetch-session"},
            )
            state = await client.get(
                "/api/telegram/gifts/prefetch",
                headers={"Authorization": "Bearer prefetch-session"},
            )
        assert started.status_code == 200
        assert started.json()["running"] is True
        assert provider.prefetch_calls == 1
        assert state.status_code == 200
        assert state.json()["total"] == 3

    run(scenario())


def test_mtproto_sticker_proxy_serves_official_animation_for_a_stale_bot_row(api_env, monkeypatch) -> None:
    """Without a bundled original, a stale Bot API row falls back to MTProto."""
    monkeypatch.setattr(messenger_api, "_bundled_gift_artwork", lambda gift_id, animated: None)
    path, auth_store, fake_bot, _old_app = api_env
    add_account(api_env, 88140, "stale_row_user")
    add_session(path, 88140, "stale-row-session")
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute(
            """INSERT INTO telegram_gift_sync_state(id,last_synced_at,gift_count,source)
               VALUES(1,?,1,'telegram_bot_api')
               ON CONFLICT(id) DO UPDATE SET source='telegram_bot_api'""",
            (now,),
        )
        db.execute(
            """INSERT INTO telegram_gift_catalog
               (gift_id,title,sticker_file_id,sticker_type,sticker_is_animated,
                sticker_mime_type,star_count,source_payload,synced_at)
               VALUES('5936013938331222567','Plush Pepe','expired-file-id','regular',0,
                      'image/webp',25,'{}',?)""",
            (now,),
        )

    class FakeMTProtoProvider:
        def __init__(self):
            self.animation_requests = []

        async def download_sticker_preview(self, gift_id: str):
            return b"preview", "image/png"

        async def download_sticker(self, gift_id: str):
            self.animation_requests.append(gift_id)
            return b"\x1f\x8b\x08official-model-animation", "application/x-tgsticker"

    provider = FakeMTProtoProvider()
    app = FastAPI()
    app.include_router(
        build_messenger_router(
            path,
            auth_store,
            lambda: fake_bot,
            bot_module.account_is_banned,
            lambda: provider,
        )
    )

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get(
                "/api/telegram/gifts/5936013938331222567/sticker?animated=1",
                headers={"Authorization": "Bearer stale-row-session"},
            )
        assert response.status_code == 200
        assert response.content.startswith(b"\x1f\x8b\x08")
        assert provider.animation_requests == ["5936013938331222567"]

    run(scenario())


def test_labels_refresh_visibility_for_owner_and_viewer_after_edit_and_removal(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 87901, "refresh_owner")
    add_account(api_env, 87902, "refresh_viewer")
    add_session(path, 87901, "refresh-owner-session")
    add_session(path, 87902, "refresh-viewer-session")
    with db_split.sqlite_connect(path) as db:
        label_id = db.execute(
            "INSERT INTO waysgram_labels(label_text,color,created_by,created_at) VALUES(?,?,?,?)",
            ("Original", "#1769AA", 87901, 1_800_000_000),
        ).lastrowid
        db.execute(
            "INSERT INTO waysgram_label_assignments(label_id,target_type,target_id,assigned_by,assigned_at) VALUES(?,?,?,?,?)",
            (label_id, "account", 87901, 87901, 1_800_000_000),
        )
        db.commit()

    async def scenario() -> None:
        async with await client_for(app) as client:
            async def check(expected):
                for token in ("refresh-owner-session", "refresh-viewer-session"):
                    headers = {"Authorization": f"Bearer {token}"}
                    batch = await client.get("/api/labels?targets=account:87901", headers=headers)
                    profile = await client.get("/api/users/87901", headers=headers)
                    assert batch.status_code == profile.status_code == 200
                    assert batch.json()["labels"]["account:87901"] == expected
                    assert profile.json()["labels"] == expected
                own = await client.get("/api/me", headers={"Authorization": "Bearer refresh-owner-session"})
                assert own.status_code == 200
                assert own.json()["labels"] == expected

            await check([{"text": "Original", "color": "#1769AA"}])
            with db_split.sqlite_connect(path) as db:
                db.execute("UPDATE waysgram_labels SET label_text=?, color=? WHERE id=?", ("Changed", "#22C55E", label_id))
                db.commit()
            await check([{"text": "Changed", "color": "#22C55E"}])
            with db_split.sqlite_connect(path) as db:
                db.execute("DELETE FROM waysgram_label_assignments WHERE label_id=?", (label_id,))
                db.commit()
            await check([])

    run(scenario())


def test_push_outbox_is_durable_idempotent_and_does_not_delay_message(api_env, monkeypatch) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 98701, "queue_sender")
    add_account(api_env, 98702, "queue_recipient")
    add_session(path, 98701, "queue-sender-session")
    add_session(path, 98702, "queue-recipient-session")
    monkeypatch.setattr(messenger_api, "_firebase_service_account", lambda: {
        "project_id": "test", "token_uri": "https://oauth.test/token",
    })
    monkeypatch.setattr(messenger_api, "_firebase_assertion", lambda credentials, now: "fake")
    with db_split.sqlite_connect(path) as db:
        db.execute(
            "INSERT INTO push_devices(token_hash,token_value,telegram_id,session_token_hash,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("device-test", "token-test", 98702, hashlib.sha256(b"queue-recipient-session").hexdigest(), 1, 1),
        )
        db.commit()
    original_post = httpx.AsyncClient.post

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_post(self, url, *args, **kwargs):
            if str(url) == "https://oauth.test/token":
                return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600},
                                      request=httpx.Request("POST", str(url)))
            if str(url).startswith("https://fcm.googleapis.com/"):
                started.set()
                await release.wait()
                return httpx.Response(200, json={}, request=httpx.Request("POST", str(url)))
            return await original_post(self, url, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
        # Persist while no worker runs, simulating a process restart after committing.
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer queue-sender-session", "Idempotency-Key": "queue-test-key-0001"}
            sent = await client.post("/api/messages", headers=headers, json={"recipient_id": 98702, "body": "hello"})
            retry = await client.post("/api/messages", headers=headers, json={"recipient_id": 98702, "body": "hello"})
            assert sent.status_code == retry.status_code == 201
            assert retry.json() == sent.json()
            with db_split.sqlite_connect(path) as db:
                assert db.execute("SELECT COUNT(*) FROM push_outbox").fetchone()[0] == 1
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(started.wait(), timeout=5)
                # While Firebase is blocked, a different send must still return.
                sent2 = await asyncio.wait_for(client.post(
                    "/api/messages", headers={"Authorization": "Bearer queue-sender-session"},
                    json={"recipient_id": 98702, "body": "second"},
                ), timeout=2)
                assert sent2.status_code == 201
                release.set()
                for _ in range(100):
                    with db_split.sqlite_connect(path) as db:
                        pending = db.execute("SELECT COUNT(*) FROM push_outbox").fetchone()[0]
                    if not pending:
                        break
                    await asyncio.sleep(0.05)
                assert pending == 0
    run(scenario())


def test_upload_does_not_hold_sqlite_write_lock_during_file_write(api_env, monkeypatch) -> None:
    import threading
    path, _store, _bot, app = api_env
    add_account(api_env, 98711, "upload_owner")
    add_account(api_env, 98712, "upload_recipient")
    add_session(path, 98711, "upload-owner-session")
    add_session(path, 98712, "upload-recipient-session")
    started, release = threading.Event(), threading.Event()
    original_write = Path.write_bytes

    def delayed_write(file, data):
        if file.parent.name == "waysgram_media":
            started.set()
            if not release.wait(8):
                raise RuntimeError("test timed out")
        return original_write(file, data)

    monkeypatch.setattr(Path, "write_bytes", delayed_write)
    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer upload-owner-session"}
            image = BytesIO()
            Image.new("RGB", (4, 4)).save(image, format="PNG")
            upload = asyncio.create_task(client.post(
                "/api/media/images", headers={**owner, "Content-Type": "image/png"}, content=image.getvalue(),
            ))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                message = await asyncio.wait_for(client.post(
                    "/api/messages", headers=owner, json={"recipient_id": 98712, "body": "not blocked"},
                ), timeout=3)
                assert message.status_code == 201
            finally:
                release.set()
            assert (await upload).status_code == 201
    run(scenario())


def test_quota_rejection_removes_file_written_before_transaction(api_env, monkeypatch) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 98721, "quota_owner")
    add_session(path, 98721, "quota-owner-session")
    monkeypatch.setattr(messenger_api, "MAX_USER_MEDIA_BYTES", 1)
    async def scenario() -> None:
        image = BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="PNG")
        async with await client_for(app) as client:
            response = await client.post(
                "/api/media/images", headers={"Authorization": "Bearer quota-owner-session", "Content-Type": "image/png"},
                content=image.getvalue(),
            )
            assert response.status_code == 413
        assert list((path.parent / "waysgram_media").iterdir()) == []
        with db_split.sqlite_connect(path) as db:
            assert db.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0] == 0
    run(scenario())


def test_push_outbox_retries_firebase_failure(api_env, monkeypatch) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 98731, "retry_sender")
    add_account(api_env, 98732, "retry_recipient")
    add_session(path, 98731, "retry-sender-session")
    add_session(path, 98732, "retry-recipient-session")
    monkeypatch.setattr(messenger_api, "_firebase_service_account", lambda: {"project_id": "test", "token_uri": "https://oauth.test/token"})
    monkeypatch.setattr(messenger_api, "_firebase_assertion", lambda credentials, now: "fake")
    with db_split.sqlite_connect(path) as db:
        db.execute("INSERT INTO push_devices(token_hash,token_value,telegram_id,session_token_hash,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                   ("retry-device", "token-test", 98732, hashlib.sha256(b"retry-recipient-session").hexdigest(), 1, 1))
        db.commit()
    original_post = httpx.AsyncClient.post

    async def scenario() -> None:
        attempts = 0
        async def fake_post(self, url, *args, **kwargs):
            nonlocal attempts
            if str(url) == "https://oauth.test/token":
                return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600}, request=httpx.Request("POST", str(url)))
            if str(url).startswith("https://fcm.googleapis.com/"):
                attempts += 1
                return httpx.Response(503 if attempts == 1 else 200, request=httpx.Request("POST", str(url)))
            return await original_post(self, url, *args, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
        async with await client_for(app) as client:
            sent = await client.post("/api/messages", headers={"Authorization": "Bearer retry-sender-session"},
                                     json={"recipient_id": 98732, "body": "retry"})
            assert sent.status_code == 201
            async with app.router.lifespan_context(app):
                for _ in range(100):
                    with db_split.sqlite_connect(path) as db:
                        row = db.execute("SELECT attempts FROM push_outbox").fetchone()
                    if row and row[0] == 1:
                        break
                    await asyncio.sleep(0.05)
                assert row and row[0] == 1
                with db_split.sqlite_connect(path) as db:
                    db.execute("UPDATE push_outbox SET next_attempt_at=0")
                    db.commit()
                for _ in range(100):
                    with db_split.sqlite_connect(path) as db:
                        remaining = db.execute("SELECT COUNT(*) FROM push_outbox").fetchone()[0]
                    if remaining == 0:
                        break
                    await asyncio.sleep(0.05)
                assert remaining == 0 and attempts == 2
    run(scenario())


def test_media_full_download_streams_without_path_read_bytes(api_env, monkeypatch) -> None:
    path, _store, _bot, app = api_env
    add_account(api_env, 98741, "stream_owner")
    add_session(path, 98741, "stream-owner-session")
    async def scenario() -> None:
        async with await client_for(app) as client:
            headers = {"Authorization": "Bearer stream-owner-session", "Content-Type": "application/octet-stream", "X-Filename": "notes.txt"}
            uploaded = await client.post("/api/media/documents", headers=headers, content=b"streaming test")
            assert uploaded.status_code == 201
            original = Path.read_bytes
            def reject_media_read(file):
                if file.parent.name == "waysgram_media":
                    raise AssertionError("file should be streamed")
                return original(file)
            monkeypatch.setattr(Path, "read_bytes", reject_media_read)
            downloaded = await client.get(uploaded.json()["url"], headers={"Authorization": "Bearer stream-owner-session"})
            assert downloaded.status_code == 200 and downloaded.content == b"streaming test"
    run(scenario())


def test_bundled_original_plush_pepe_artwork_and_manual_inventory(api_env) -> None:
    import gzip
    import json
    path, _, _, app = api_env
    uid = 88159
    token = "bundled-plush-session"
    gift_id = "5936013938331222567"
    add_account(api_env, uid, "bundled_plush")
    add_account(api_env, 88160, "plush_viewer")
    add_session(path, uid, token)
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute("UPDATE accounts SET stars=500 WHERE telegram_id=?", (uid,))
        db.execute("""INSERT INTO telegram_gift_sync_state(id,last_synced_at,gift_count,source)
                      VALUES(1,?,0,'telegram_bot_api')""", (now,))
        db.execute("""INSERT INTO telegram_gift_prices(gift_id,price_stars,supply,sold,updated_at)
                      VALUES(?,100,10,0,?)""", (gift_id, now))
        db.execute("""INSERT INTO user_gifts(serial_number,gift_name,telegram_gift_id,owner_telegram_id,acquired_at)
                      VALUES('WG-PLUSH000001','Подарок Telegram',?,?,?)""", (gift_id, uid, now))
        db.commit()

    async def scenario():
        async with await client_for(app) as client:
            base = f"/api/telegram/gifts/{gift_id}/sticker"
            assert (await client.get(base)).status_code == 401
            still = await client.get(base, headers={"Authorization": f"Bearer {token}"})
            assert still.status_code == 200 and still.headers["content-type"].startswith("image/png")
            image = Image.open(BytesIO(still.content))
            assert image.size == (256, 256)
            image.verify()
            animation = await client.get(base + "?animated=1", headers={"Authorization": f"Bearer {token}"})
            assert animation.status_code == 200
            assert animation.headers["content-type"].startswith("application/x-tgsticker")
            lottie = json.loads(gzip.decompress(animation.content))
            assert lottie["nm"] == "003_PEPE" and lottie["w"] == 512

            inventory = await client.get("/api/me/gifts", headers={"Authorization": f"Bearer {token}"})
            assert inventory.status_code == 200
            item = inventory.json()["gifts"][0]
            assert item["gift_name"] == "Plush Pepe"
            assert item["sticker_available"] is True and item["sticker_url"] == base

            catalog = await client.get("/api/telegram/gifts", headers={"Authorization": f"Bearer {token}"})
            assert catalog.status_code == 200
            listed = catalog.json()["gifts"]
            # Sold-out Telegram gifts sort after the available ones, so find it by id.
            assert next(g for g in listed if g["id"] == gift_id)["title"] == "Plush Pepe"
            bought = await client.post(f"/api/telegram/gifts/{gift_id}/purchase",
                                       headers={"Authorization": f"Bearer {token}"},
                                       json={"recipient_id": 88160})
            assert bought.status_code == 201
            public = await client.get("/api/users/88160/gifts", headers={"Authorization": f"Bearer {token}"})
            assert public.status_code == 200
            assert public.json()["gifts"][0]["sticker_available"] is True
            messages = await client.get("/api/messages?with=88160", headers={"Authorization": f"Bearer {token}"})
            assert messages.status_code == 200
            gift_message = next(m for m in messages.json()["messages"] if m.get("gift_telegram_gift_id") == gift_id)
            assert gift_message["gift_telegram_metadata"]["sticker_available"] is True
            unknown = await client.get("/api/telegram/gifts/unknown/sticker", headers={"Authorization": f"Bearer {token}"})
            assert unknown.status_code != 200
    run(scenario())


def test_heart_locket_model_fallback_respects_live_provider_and_fails_closed(api_env):
    import gift_model_fallbacks
    path, store, bot, _ = api_env
    add_account(api_env, 88421, 'heart_model_reader')
    add_session(path, 88421, 'heart-model-reader-session')
    model = gift_model_fallbacks.model_for_name(gift_model_fallbacks.HEART_LOCKET_ID, 'Mirror')
    manifest = __import__('json').loads((model['path'].parent / 'manifest.json').read_text())
    actual_id = next(x['telegram_document_id'] for x in manifest['models'] if x['name'] == 'Mirror')

    class Provider:
        failing = False
        async def download_attribute(self, db_path, gift_id, document_id):
            if self.failing:
                raise RuntimeError('expired file reference')
            return b'authoritative-live-document', 'application/x-tgsticker'

    provider = Provider()
    app = FastAPI()
    app.include_router(build_messenger_router(path, store, lambda: bot, bot_module.account_is_banned, lambda: provider))
    async def scenario():
        headers = {'Authorization': 'Bearer heart-model-reader-session'}
        base = f"/api/telegram/gifts/{gift_model_fallbacks.HEART_LOCKET_ID}/attributes/"
        async with await client_for(app) as client:
            live = await client.get(base + str(actual_id), headers=headers)
            assert live.status_code == 200 and live.content == b'authoritative-live-document'
            provider.failing = True
            offline = await client.get(base + str(actual_id), headers=headers)
            assert offline.status_code == 200 and offline.content == model['path'].read_bytes()
            unknown = await client.get(base + '999999', headers=headers)
            assert unknown.status_code == 502
            local = await client.get(base + str(model['document_id']), headers=headers)
            assert local.status_code == 200 and local.content == model['path'].read_bytes()
    run(scenario())


def test_plush_pepe_model_fallback_serves_webm_artwork(api_env):
    """The WaysGram-exclusive model is WebM: the app's Lottie renderer ignores raster layers."""
    import gift_model_fallbacks
    path, store, bot, _ = api_env
    add_account(api_env, 88422, 'pepe_model_reader')
    add_session(path, 88422, 'pepe-model-reader-session')
    model = gift_model_fallbacks.model_for_name(gift_model_fallbacks.PLUSH_PEPE_ID, 'WaysGram')
    assert model is not None
    assert model['mime'] == 'video/webm'
    assert model['path'].read_bytes()[:4] == b'\x1aE\xdf\xa3'  # EBML/WebM signature

    app = FastAPI()
    app.include_router(build_messenger_router(path, store, lambda: bot, bot_module.account_is_banned, lambda: None))

    async def scenario():
        headers = {'Authorization': 'Bearer pepe-model-reader-session'}
        base = f"/api/telegram/gifts/{gift_model_fallbacks.PLUSH_PEPE_ID}/attributes/"
        async with await client_for(app) as client:
            response = await client.get(base + str(model['document_id']), headers=headers)
            assert response.status_code == 200
            assert response.headers['content-type'].split(';')[0] == 'video/webm'
            assert response.content == model['path'].read_bytes()
            # Unknown synthetic IDs keep failing closed instead of guessing artwork.
            unknown = await client.get(base + '-5936013938331229999', headers=headers)
            assert unknown.status_code in (502, 503)
    run(scenario())


def test_group_channel_history_pages_and_authorization(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for uid, name in ((88001, 'history_owner'), (88002, 'history_outsider')):
        add_account(api_env, uid, name)
        add_session(path, uid, f'history-{uid}')

    async def scenario() -> None:
        owner = {'Authorization': 'Bearer history-88001'}
        outsider = {'Authorization': 'Bearer history-88002'}
        async with await client_for(app) as client:
            group = await client.post('/api/groups', headers=owner, json={'title': 'History'})
            channel = await client.post('/api/channels', headers=owner,
                                        json={'title': 'History channel', 'is_public': False})
            assert group.status_code == channel.status_code == 201
            gid, cid = group.json()['id'], channel.json()['id']
            with db_split.sqlite_connect(path) as db:
                db.executemany('INSERT INTO group_messages(group_id,sender_telegram_id,body,created_at) VALUES(?,?,?,?)',
                               [(gid, 88001, f'g{i}', i + 1) for i in range(237)])
                db.executemany('INSERT INTO channel_messages(channel_id,author_telegram_id,body,created_at) VALUES(?,?,?,?)',
                               [(cid, 88001, f'c{i}', i + 1) for i in range(237)])
                db.commit()
            for base in (f'/api/groups/{gid}/messages', f'/api/channels/{cid}/messages'):
                assert (await client.get(base, headers=outsider)).status_code == 403
                seen = []
                before = 0
                while True:
                    page = await client.get(base, params={'before_id': before, 'limit': 43}, headers=owner)
                    assert page.status_code == 200, page.text
                    ids = [m['id'] for m in page.json()['messages']]
                    assert ids == sorted(ids)
                    if not ids:
                        break
                    seen = ids + seen
                    before = ids[0]
                assert len(seen) == len(set(seen)) == 237
                first_page = await client.get(base, params={'after_id': seen[0], 'limit': 5}, headers=owner)
                assert [m['id'] for m in first_page.json()['messages']] == seen[1:6]
                assert (await client.get(base, params={'after_id': 1, 'before_id': 2}, headers=owner)).status_code == 400
                assert (await client.get(base, params={'limit': 101}, headers=owner)).status_code == 422
    run(scenario())


def test_exact_username_search_precedes_similar_accounts(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 87000, 'target')
    add_session(path, 87000, 'exact-username-session')
    for i in range(31):
        add_account(api_env, 87001 + i, f'target_{i}')
    async def scenario():
        async with await client_for(app) as client:
            result = await client.get('/api/users?q=TARGET', headers={'Authorization': 'Bearer exact-username-session'})
            assert result.status_code == 200
            assert result.json()['users'][0]['username'] == 'target'
    run(scenario())


def test_forward_rejects_hidden_and_structured_messages_without_leaking_or_losing_content(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87601, 87602, 87603):
        add_account(api_env, uid, f'forward_safety_{uid}')
        add_session(path, uid, f'forward-safety-{uid}')
    async def scenario():
        a = {'Authorization': 'Bearer forward-safety-87601'}
        b = {'Authorization': 'Bearer forward-safety-87602'}
        async with await client_for(app) as client:
            msg = await client.post('/api/messages', headers=a, json={'recipient_id': 87602, 'body': 'private'})
            mid = msg.json()['id']
            assert (await client.delete(f'/api/messages/{mid}?for=me', headers=b)).status_code == 200
            result = await client.post(f'/api/messages/{mid}/forward', headers=b, json={'recipient_id': 87603})
            assert result.status_code == 404
            msg = await client.post('/api/messages', headers=a, json={
                'recipient_id': 87602, 'contact': {'name': 'Example', 'phone': '+1234567890'}})
            assert msg.status_code == 201, msg.text
            result = await client.post(f'/api/messages/{msg.json()["id"]}/forward', headers=b,
                                       json={'recipient_id': 87603})
            assert result.status_code == 400
            received = await client.get('/api/messages?with=87602', headers={
                'Authorization': 'Bearer forward-safety-87603'})
            assert received.json()['messages'] == []
    run(scenario())


def test_private_channel_media_requires_channel_access(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87701, 87702, 87703):
        add_account(api_env, uid, f'private_media_{uid}')
        add_session(path, uid, f'private-media-{uid}')
    image = BytesIO()
    Image.new('RGB', (3, 3)).save(image, format='PNG')
    async def scenario():
        owner = {'Authorization': 'Bearer private-media-87701'}
        member = {'Authorization': 'Bearer private-media-87702'}
        outsider = {'Authorization': 'Bearer private-media-87703'}
        async with await client_for(app) as client:
            upload = await client.post('/api/media/images', headers={**owner, 'Content-Type': 'image/png'},
                                       content=image.getvalue())
            assert upload.status_code == 201
            channel = await client.post('/api/channels', headers=owner, json={'title': 'Private', 'is_public': False})
            assert channel.status_code == 201
            channel_id = channel.json()['id']
            post = await client.post(f'/api/channels/{channel_id}/messages', headers=owner,
                                     json={'media_id': upload.json()['id']})
            assert post.status_code == 201
            assert (await client.get(upload.json()['url'], headers=outsider)).status_code == 404
            joined = await client.post('/api/channels/join', headers=member,
                                       json={'invite_link': channel.json()['invite_link']})
            assert joined.status_code == 200, joined.text
            assert (await client.get(upload.json()['url'], headers=member)).status_code == 200
            assert (await client.get(upload.json()['url'], headers=outsider)).status_code == 404
    run(scenario())


def test_atomic_forward_across_chats_with_media_album_provenance_and_privacy(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87501, 87502, 87503, 87504):
        add_account(api_env, uid, f'batch_forward_{uid}')
        add_session(path, uid, f'batch-forward-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer batch-forward-{n}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(87501), json={'title': 'Group'})).json()['id']
            private = (await client.post('/api/channels', headers=h(87501), json={'title': 'Private Channel', 'is_public': False})).json()
            channel = private['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(87501), json={'telegram_id': 87502})).status_code == 201
            image = await client.post('/api/media/images', headers={**h(87502), 'Content-Type': 'image/png'}, content=test_preview_png())
            image2 = await client.post('/api/media/images', headers={**h(87502), 'Content-Type': 'image/png'}, content=test_preview_png())
            assert image.status_code == image2.status_code == 201
            album = await client.post('/api/messages/album', headers=h(87502), json={
                'recipient_id': 87501, 'body': 'Album caption', 'media_ids': [image.json()['id'], image2.json()['id']]})
            assert album.status_code == 201, album.text
            ids = [m['id'] for m in album.json()['messages']]
            request = {'source_scope': 'dm', 'source_peer_id': 87502, 'target_scope': 'group',
                       'target_peer_id': group, 'message_ids': ids, 'silent': True}
            key = {**h(87501), 'Idempotency-Key': 'cross-forward-key-0001'}
            sent = await client.post('/api/forward', headers=key, json=request)
            assert sent.status_code == 201, sent.text
            payload = sent.json()
            assert payload['count'] == 2
            assert payload['messages'][0]['body'] == 'Album caption'
            assert payload['messages'][0]['forwarded_from_display_name'] == 'User 87502'
            assert payload['messages'][0]['media_album_id'] == payload['messages'][1]['media_album_id']
            assert payload['messages'][0]['media_album_id'] != album.json()['album_id']
            assert [m['media_album_index'] for m in payload['messages']] == [0, 1]
            replay = await client.post('/api/forward', headers=key, json=request)
            assert replay.status_code == 201 and replay.json() == payload
            assert (await client.post('/api/forward', headers=key, json={**request, 'silent': False})).status_code == 409
            history = (await client.get(f'/api/groups/{group}/messages', headers=h(87502))).json()['messages']
            assert [m['id'] for m in history] == [m['id'] for m in payload['messages']]
            assert history[0]['forwarded_from_display_name'] == 'User 87502'
            assert (await client.get(image.json()['url'], headers=h(87503))).status_code == 404
            assert (await client.get(image.json()['url'], headers=h(87502))).status_code == 200

            # Every source and destination scope, including saved messages.
            sources = [('dm', 87502, ids[0]), ('group', group, history[0]['id'])]
            channel_post = await client.post(f'/api/channels/{channel}/messages', headers=h(87501), json={'body': 'Channel post'})
            sources.append(('channel', channel, channel_post.json()['id']))
            for scope, peer, mid in sources:
                for dest, destination in [('dm', 87501), ('dm', 87503), ('group', group), ('channel', channel)]:
                    body = {'source_scope': scope, 'source_peer_id': peer, 'target_scope': dest,
                            'target_peer_id': destination, 'message_ids': [mid], 'silent': True}
                    result = await client.post('/api/forward', headers=h(87501), json=body)
                    assert result.status_code == 201, (body, result.text)
                    created = result.json()['messages'][0]
                    path2 = (f'/api/messages?with={destination}' if dest == 'dm' else f'/api/{"groups" if dest == "group" else "channels"}/{destination}/messages')
                    restored = (await client.get(path2, headers=h(87501))).json()['messages'][-1]
                    assert restored['id'] == created['id']
                    assert restored['forwarded_from_display_name'] == created['forwarded_from_display_name']
                    if scope == 'channel':
                        assert created['forwarded_from_display_name'] == 'Private Channel'
            # Forwarded files become accessible only in the destination, and survive loss of access to source.
            result = await client.post('/api/forward', headers=h(87501), json={
                'source_scope': 'group', 'source_peer_id': group, 'target_scope': 'dm',
                'target_peer_id': 87503, 'message_ids': [history[0]['id']], 'silent': True})
            assert result.status_code == 201
            assert (await client.get(image.json()['url'], headers=h(87503))).status_code == 200
            assert (await client.get(image.json()['url'], headers=h(87504))).status_code == 404

            # Hiding provenance and captions must persist after reloading.
            stripped = await client.post('/api/forward', headers=h(87501), json={**request, 'message_ids': ids[:1],
                'target_scope': 'dm', 'target_peer_id': 87504, 'drop_author': True, 'drop_media_captions': True})
            assert stripped.status_code == 201
            assert stripped.json()['messages'][0]['body'] == ''
            saved = (await client.get('/api/messages?with=87501', headers=h(87504))).json()['messages'][-1]
            assert not saved.get('forwarded_from_display_name') and saved['body'] == ''
    run(scenario())


def test_batch_forward_denies_unauthorized_and_never_partially_writes(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87401, 87402, 87403):
        add_account(api_env, uid, f'batch_denied_{uid}')
        add_session(path, uid, f'batch-denied-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer batch-denied-{n}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(87401), json={'title': 'Restricted'})).json()['id']
            private = (await client.post('/api/channels', headers=h(87401), json={'title': 'Private', 'is_public': False})).json()['id']
            m1 = (await client.post('/api/messages', headers=h(87402), json={'recipient_id': 87401, 'body': 'safe'})).json()['id']
            base = {'source_scope': 'dm', 'source_peer_id': 87402, 'target_scope': 'group', 'target_peer_id': group, 'message_ids': [m1, 999999]}
            assert (await client.post('/api/forward', headers=h(87401), json=base)).status_code == 404
            assert (await client.get(f'/api/groups/{group}/messages', headers=h(87401))).json()['messages'] == []
            outsider = {**base, 'message_ids': [m1], 'source_peer_id': 87402, 'target_scope': 'dm', 'target_peer_id': 87403}
            assert (await client.post('/api/forward', headers=h(87403), json=outsider)).status_code == 404
            assert (await client.post('/api/forward', headers=h(87403), json={**outsider, 'source_scope': 'group', 'source_peer_id': group})).status_code == 403
            assert (await client.post('/api/forward', headers=h(87403), json={**outsider, 'source_scope': 'channel', 'source_peer_id': private})).status_code == 403
            assert (await client.post('/api/forward', headers=h(87402), json={**outsider, 'source_peer_id': 87401, 'target_scope': 'channel', 'target_peer_id': private})).status_code == 403
            assert (await client.delete(f'/api/messages/{m1}?for=me', headers=h(87401))).status_code == 200
            assert (await client.post('/api/forward', headers=h(87401), json={**base, 'message_ids': [m1]})).status_code == 404
            contact = await client.post('/api/messages', headers=h(87402), json={'recipient_id': 87401, 'contact': {'name': 'User', 'phone': '+1234567890'}})
            copied = await client.post('/api/forward', headers=h(87401), json={**base, 'message_ids': [contact.json()['id']]})
            assert copied.status_code == 201
            assert copied.json()['messages'][0]['contact_phone'] == '+1234567890'
            history = (await client.get(f'/api/groups/{group}/messages', headers=h(87401))).json()['messages']
            assert len(history) == 1 and history[0]['contact_name'] == 'User'
    run(scenario())


def test_forward_batch_retry_slow_mode_block_and_cleanup(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87301, 87302, 87303):
        add_account(api_env, uid, f'forward_limit_{uid}')
        add_session(path, uid, f'forward-limit-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer forward-limit-{n}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(87301), json={'title': 'Slow'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(87301), json={'telegram_id': 87302})).status_code == 201
            assert (await client.put(f'/api/groups/{group}/slow-mode', headers=h(87301), json={'seconds': 10})).status_code == 200
            ids = []
            for body in ('one', 'two'):
                ids.append((await client.post('/api/messages', headers=h(87301), json={'recipient_id': 87302, 'body': body})).json()['id'])
            req = {'source_scope': 'dm', 'source_peer_id': 87301, 'target_scope': 'group',
                   'target_peer_id': group, 'message_ids': ids, 'silent': True}
            assert (await client.post('/api/forward', headers=h(87302), json=req)).status_code == 429
            req['message_ids'] = ids[:1]
            key = {**h(87302), 'Idempotency-Key': 'retry-forward-concurrent'}
            first, second = await asyncio.gather(*(client.post('/api/forward', headers=key, json=req) for _ in range(2)))
            assert first.status_code == second.status_code == 201
            assert first.json() == second.json()
            denied = await client.post('/api/forward', headers=h(87302), json=req)
            assert denied.status_code == 429 and denied.headers.get('retry-after')
            result_id = first.json()['messages'][0]['id']
            with db_split.sqlite_connect(path) as db:
                assert db.execute("SELECT count(*) FROM group_messages WHERE id=?", (result_id,)).fetchone()[0] == 1
                db.execute('DELETE FROM group_messages WHERE id=?', (result_id,))
                assert db.execute("SELECT count(*) FROM message_forward_sources WHERE scope='group' AND message_id=?", (result_id,)).fetchone()[0] == 0
            assert (await client.post('/api/blocks', headers=h(87303), json={'user_id': 87302})).status_code == 201
            blocked = await client.post('/api/forward', headers=h(87302), json={**req, 'target_scope': 'dm', 'target_peer_id': 87303})
            assert blocked.status_code == 403
    run(scenario())


def test_forward_batch_enforces_limits_and_cleans_all_scopes(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87201, 87202):
        add_account(api_env, uid, f'forward_rate_{uid}')
        add_session(path, uid, f'forward-rate-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer forward-rate-{n}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(87201), json={'title': 'Limits'})).json()['id']
            channel = (await client.post('/api/channels', headers=h(87201), json={'title': 'Limits channel', 'is_public': False})).json()['id']
            one = (await client.post('/api/messages', headers=h(87202), json={'recipient_id': 87201, 'body': 'One'})).json()['id']
            two = (await client.post('/api/messages', headers=h(87202), json={'recipient_id': 87201, 'body': 'Two'})).json()['id']
            base = {'source_scope': 'dm', 'source_peer_id': 87202, 'target_scope': 'channel', 'target_peer_id': channel, 'message_ids': [one, two], 'silent': True}
            for malformed in ({**base, 'message_ids': [one, one]}, {**base, 'message_ids': [True]},
                              {**base, 'message_ids': list(range(1, 22))}, {**base, 'silent': 'false'}):
                assert (await client.post('/api/forward', headers=h(87201), json=malformed)).status_code == 400

            with db_split.sqlite_connect(path) as db:
                for i in range(messenger_api.CHANNEL_POSTS_PER_MINUTE - 1):
                    db.execute('INSERT INTO channel_messages(channel_id,author_telegram_id,body,created_at) VALUES(?,?,?,?)', (channel, 87201, str(i), int(time.time())))
            limited = await client.post('/api/forward', headers=h(87201), json=base)
            assert limited.status_code == 429
            with db_split.sqlite_connect(path) as db:
                assert db.execute('SELECT COUNT(*) FROM channel_messages WHERE channel_id=?', (channel,)).fetchone()[0] == messenger_api.CHANNEL_POSTS_PER_MINUTE - 1
                db.execute('DELETE FROM channel_messages WHERE channel_id=?', (channel,))
            created = []
            for scope, peer in [('dm', 87202), ('group', group), ('channel', channel)]:
                result = await client.post('/api/forward', headers=h(87201), json={**base, 'target_scope': scope, 'target_peer_id': peer, 'message_ids': [one]})
                assert result.status_code == 201, result.text
                created.append((scope, result.json()['messages'][0]['id']))
            with db_split.sqlite_connect(path) as db:
                for scope, mid in created:
                    assert db.execute('SELECT count(*) FROM message_forward_sources WHERE scope=? AND message_id=?', (scope, mid)).fetchone()[0] == 1
                    table = {'dm': 'messages', 'group': 'group_messages', 'channel': 'channel_messages'}[scope]
                    db.execute(f'DELETE FROM {table} WHERE id=?', (mid,))
                    assert db.execute('SELECT count(*) FROM message_forward_sources WHERE scope=? AND message_id=?', (scope, mid)).fetchone()[0] == 0
    run(scenario())


def test_static_location_forward_cross_chat_is_a_private_snapshot(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87101, 87102, 87103):
        add_account(api_env, uid, f'geo_forward_{uid}')
        add_session(path, uid, f'geo-forward-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer geo-forward-{n}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(87101), json={'title': 'Geo group'})).json()['id']
            channel = (await client.post('/api/channels', headers=h(87101), json={'title': 'Geo channel', 'is_public': False})).json()['id']
            original = await client.post('/api/messages', headers=h(87102), json={'recipient_id': 87101, 'location': {'latitude': 52.0, 'longitude': 4.2, 'label': 'Place'}})
            assert original.status_code == 201
            mid = original.json()['id']
            base = {'source_scope': 'dm', 'source_peer_id': 87102, 'target_scope': 'group', 'target_peer_id': group, 'message_ids': [mid], 'silent': True}
            first = await client.post('/api/forward', headers=h(87101), json=base)
            assert first.status_code == 201, first.text
            group_msg = first.json()['messages'][0]
            assert (group_msg['location_latitude'], group_msg['location_longitude'], group_msg['location_label']) == (52.0, 4.2, 'Place')
            assert (await client.get(f'/api/groups/{group}/messages', headers=h(87103))).status_code == 403
            history = (await client.get(f'/api/groups/{group}/messages', headers=h(87101))).json()['messages']
            assert history[0]['location_label'] == 'Place'
            channel_copy = await client.post('/api/forward', headers=h(87101), json={**base, 'source_scope': 'group', 'source_peer_id': group,
                    'target_scope': 'channel', 'target_peer_id': channel, 'message_ids': [group_msg['id']]})
            assert channel_copy.status_code == 201, channel_copy.text
            channel_mid = channel_copy.json()['messages'][0]['id']
            assert (await client.get(f'/api/channels/{channel}/messages', headers=h(87103))).status_code == 403
            assert (await client.get(f'/api/channels/{channel}/messages', headers=h(87101))).json()['messages'][0]['location_longitude'] == 4.2
            dm_copy = await client.post('/api/forward', headers=h(87101), json={**base, 'source_scope': 'channel', 'source_peer_id': channel,
                    'target_scope': 'dm', 'target_peer_id': 87103, 'message_ids': [channel_mid]})
            assert dm_copy.status_code == 201
            copied = (await client.get('/api/messages?with=87101', headers=h(87103))).json()['messages'][0]
            assert copied['location_latitude'] == 52.0 and copied['location_label'] == 'Place'
            # Each copy is independent of deleting the original or the intermediate message.
            assert (await client.delete(f'/api/messages/{mid}?for=all', headers=h(87101))).status_code == 200
            with db_split.sqlite_connect(path) as db:
                db.execute('DELETE FROM group_messages WHERE id=?', (group_msg['id'],))
                assert db.execute("SELECT COUNT(*) FROM message_forward_locations WHERE scope='group' AND message_id=?", (group_msg['id'],)).fetchone()[0] == 0
            assert (await client.get('/api/messages?with=87101', headers=h(87103))).json()['messages'][0]['location_latitude'] == 52.0
    run(scenario())


def test_voice_video_metadata_upload_and_history(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89601, "media_sender")
    add_account(api_env, 89602, "media_receiver")
    add_session(path, 89601, "media-sender-session")
    add_session(path, 89602, "media-receiver-session")
    def encoded(value):
        return base64.b64encode(json.dumps(value).encode()).decode()

    async def scenario():
        async with await client_for(app) as client:
            sender = {"Authorization": "Bearer media-sender-session"}
            receiver = {"Authorization": "Bearer media-receiver-session"}
            clips = [
                ("voice", "voice.opus", b"OggS" + b"\0" * 32, {"duration": 12, "waveform": "AQID"}),
                ("video_note", "round.mp4", b"\x00\x00\x00\x18ftypisom" + b"\0" * 8,
                 {"duration": 4.5, "width": 384, "height": 384}),
            ]
            for kind, name, data, metadata in clips:
                headers = {**sender, "Content-Type": "application/octet-stream", "X-Filename": name,
                           "X-Media-Kind": kind, "X-Media-Metadata": encoded(metadata)}
                upload = await client.post("/api/media/documents", headers=headers, content=data)
                assert upload.status_code == 201, upload.text
                asset = upload.json()
                assert asset["media_kind"] == kind
                assert json.loads(asset["media_metadata"]) == metadata
                sent = await client.post("/api/messages", headers=sender,
                                         json={"recipient_id": 89602, "media_id": asset["id"]})
                assert sent.status_code == 201, sent.text
                assert sent.json()["media_kind"] == kind
                bad = await client.post("/api/media/documents", headers={**headers, "X-Media-Metadata": encoded({"duration": -1})}, content=data)
                assert bad.status_code == 400
                bad = await client.post("/api/media/documents", headers={**headers, "X-Media-Metadata": "!!!"}, content=data)
                assert bad.status_code == 400
            group = await client.post("/api/groups", headers=sender, json={"title": "Media group", "username": "media_group"})
            channel = await client.post("/api/channels", headers=sender, json={"title": "Media channel", "username": "media_channel"})
            assert group.status_code == channel.status_code == 201
            for scope, peer in (("groups", group.json()["id"]), ("channels", channel.json()["id"])):
                sent = await client.post(f"/api/{scope}/{peer}/messages", headers=sender, json={"media_id": asset["id"]})
                assert sent.status_code == 201, sent.text
                history = await client.get(f"/api/{scope}/{peer}/messages", headers=sender)
                assert history.status_code == 200
                item = history.json()["messages"][0]
                assert item["media_kind"] == "video_note"
                assert json.loads(item["media_metadata"]) == clips[-1][3]
            history = await client.get("/api/messages?with=89601", headers=receiver)
            assert history.status_code == 200
            messages = history.json()["messages"]
            assert [m["media_kind"] for m in messages] == ["voice", "video_note"]
            assert [json.loads(m["media_metadata"]) for m in messages] == [item[3] for item in clips]

    run(scenario())


def test_silent_single_group_and_channel_messages_persist_without_push(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (88601, 88602, 88603):
        add_account(api_env, uid, f'quiet_scope_{uid}')
        add_session(path, uid, f'quiet-scope-{uid}')
    checks = []
    def capture_push_setup():
        checks.append(True)
        return None
    monkeypatch.setattr(messenger_api, '_firebase_service_account', capture_push_setup)

    async def scenario():
        h = lambda n: {'Authorization': f'Bearer quiet-scope-{n}'}
        async with await client_for(app) as client:
            group_result = await client.post('/api/groups', headers=h(88601), json={'title': 'Quiet group'})
            assert group_result.status_code == 201, group_result.text
            gid = group_result.json()['id']
            assert (await client.post(f'/api/groups/{gid}/members', headers=h(88601), json={'telegram_id': 88602})).status_code == 201
            channel = await client.post('/api/channels', headers=h(88601), json={'title': 'Quiet channel', 'is_public': False})
            assert channel.status_code == 201, channel.text
            cid = channel.json()['id']
            assert (await client.post('/api/channels/join', headers=h(88602), json={'invite_link': channel.json()['invite_link']})).status_code == 200
            upload = await client.post('/api/media/images', headers={**h(88601), 'Content-Type': 'image/png'}, content=test_preview_png())
            assert upload.status_code == 201, upload.text
            checks.clear()

            for path in (f'/api/groups/{gid}/messages', f'/api/channels/{cid}/messages'):
                baseline_checks = len(checks)
                for payload in ({'body': 'quiet text', 'silent': True},
                                {'body': 'quiet media', 'media_id': upload.json()['id'], 'silent': True}):
                    response = await client.post(path, headers=h(88601), json=payload)
                    assert response.status_code == 201, response.text
                    assert response.json()['body'] == payload['body']
                    assert len(checks) == baseline_checks
                history = await client.get(path, headers=h(88602))
                assert history.status_code == 200, history.text
                assert [m['body'] for m in history.json()['messages']] == ['quiet text', 'quiet media']
                bad = await client.post(path, headers=h(88601), json={'body': 'bad flag', 'silent': 'true'})
                assert bad.status_code == 400
                unauthorized = await client.post(path, headers=h(88603), json={'body': 'no access', 'silent': True})
                assert unauthorized.status_code == 403
                before = len(checks)
                normal = await client.post(path, headers=h(88601), json={'body': 'normal'})
                assert normal.status_code == 201, normal.text
                assert len(checks) == before + 1
            channel_path = f'/api/channels/{cid}/messages'
            headers = {**h(88601), 'Idempotency-Key': 'quiet-channel-retry-001'}
            data = {'body': 'retry', 'silent': True}
            first = await client.post(channel_path, headers=headers, json=data)
            retry = await client.post(channel_path, headers=headers, json=data)
            assert first.status_code == retry.status_code == 201
            assert first.json()['id'] == retry.json()['id']
            assert (await client.post(channel_path, headers=headers, json={**data, 'silent': False})).status_code == 409
    run(scenario())


def test_clear_bounded_history_for_both_and_sync_all_sessions(api_env) -> None:
    path, _, _, app = api_env
    for uid in (88501, 88502, 88503):
        add_account(api_env, uid, f'clear_both_{uid}')
        add_session(path, uid, f'clear-both-{uid}')
    add_session(path, 88501, 'clear-both-second-device')

    async def scenario():
        h = lambda n: {'Authorization': f'Bearer clear-both-{n}'}
        other_device = {'Authorization': 'Bearer clear-both-second-device'}
        async with await client_for(app) as client:
            first = await client.post('/api/messages', headers=h(88501), json={'recipient_id': 88502, 'body': 'one'})
            second = await client.post('/api/messages', headers=h(88502), json={'recipient_id': 88501, 'body': 'two'})
            third = await client.post('/api/messages', headers=h(88501), json={'recipient_id': 88502, 'body': 'keep newer'})
            unrelated = await client.post('/api/messages', headers=h(88501), json={'recipient_id': 88503, 'body': 'other conversation'})
            assert all(r.status_code == 201 for r in (first, second, third, unrelated))
            id1, id2, id3, id_other = (r.json()['id'] for r in (first, second, third, unrelated))
            # A message hidden for the actor must still be removed for both.
            assert (await client.delete(f'/api/messages/{id1}?for=me', headers=h(88502))).status_code == 200
            cursor = (await client.get('/api/events', headers=h(88501))).json()['latest_id']
            with db_split.sqlite_connect(path) as db:
                now = int(time.time())
                db.execute("INSERT INTO message_reactions(scope,chat_id,message_id,user_telegram_id,reaction,created_at) VALUES('dm',0,?,?,?,?)", (id1, 88501, '👍', now))
                db.execute("INSERT INTO pinned_messages(scope,chat_id,message_id,pinned_by,created_at) VALUES('dm',0,?,?,?)", (id1, 88501, now))
                for mid in (id1, id3, id_other):
                    db.execute("INSERT INTO push_outbox(recipient_telegram_id,sender_telegram_id,title,body,data_json,created_at,next_attempt_at) VALUES(?,?,?,?,?,?,?)",
                               (88502, 88501, 'title', 'body', json.dumps({'scope':'dm','message_id':str(mid)}), now, now))
            cleared = await client.delete(f'/api/conversations/88501/messages?for=all&max_id={id2}', headers=h(88502))
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()['status'] == 'cleared_for_all'
            assert cleared.json()['deleted_count'] == 2
            assert cleared.json()['max_id'] == id2
            for headers, peer in ((h(88501), 88502), (other_device, 88502), (h(88502), 88501)):
                history = await client.get(f'/api/messages?with={peer}', headers=headers)
                assert [m['id'] for m in history.json()['messages']] == [id3]
                changes = await client.get(f'/api/events?after_id={cursor}', headers=headers)
                assert [e['message_id'] for e in changes.json()['events'] if e['kind'] == 'delete_for_all_sync'] == [id1, id2]
            outsider = await client.get(f'/api/events?after_id={cursor}', headers=h(88503))
            assert not any(e['kind'] == 'delete_for_all_sync' for e in outsider.json()['events'])
            other_history = await client.get('/api/messages?with=88503', headers=h(88501))
            assert [m['id'] for m in other_history.json()['messages']] == [id_other]
            # Retry with the same bound cannot remove a later message.
            again = await client.delete(f'/api/conversations/88501/messages?for=all&max_id={id2}', headers=h(88502))
            assert again.json()['deleted_count'] == 0
            assert (await client.delete('/api/conversations/88501/messages?for=all&max_id=0', headers=h(88502))).status_code == 422
            assert (await client.delete('/api/conversations/123/messages?for=all', headers=h(88502))).status_code == 404
            with db_split.sqlite_connect(path) as db:
                assert db.execute('SELECT COUNT(*) FROM message_reactions WHERE message_id=?', (id1,)).fetchone()[0] == 0
                assert db.execute('SELECT COUNT(*) FROM pinned_messages WHERE message_id=?', (id1,)).fetchone()[0] == 0
                push_ids = {int(json.loads(row[0])['message_id']) for row in db.execute('SELECT data_json FROM push_outbox').fetchall()}
                assert push_ids == {id3, id_other}
    run(scenario())


def test_clear_history_events_page_and_private_visibility(api_env) -> None:
    path, _, _, app = api_env
    for uid in (88401, 88402, 88403):
        add_account(api_env, uid, f'clear_pages_{uid}')
        add_session(path, uid, f'clear-pages-{uid}')
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.executemany('INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)',
                       [(88401, 88402, f'message {i}', now) for i in range(205)])
        ids = [row[0] for row in db.execute('SELECT id FROM messages WHERE sender_telegram_id=? AND recipient_telegram_id=? ORDER BY id', (88401, 88402))]
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer clear-pages-{n}'}
        async with await client_for(app) as client:
            cursor = (await client.get('/api/events', headers=h(88401))).json()['latest_id']
            cleared = await client.delete('/api/conversations/88402/messages?for=me', headers=h(88401))
            assert cleared.status_code == 200 and cleared.json()['deleted_count'] == 205
            all_events = []
            for _ in range(3):
                page = (await client.get(f'/api/events?after_id={cursor}', headers=h(88401))).json()
                all_events.extend(page['events'])
                cursor = page['latest_id']
                if not page['events']:
                    break
            assert [e['message_id'] for e in all_events if e['kind'] == 'delete_for_me'] == ids
            recipient = await client.get('/api/messages?with=88401', headers=h(88402))
            assert len(recipient.json()['messages']) == 100  # API page limit; partner was not cleared.
            assert len((await client.get('/api/messages?with=88402', headers=h(88401))).json()['messages']) == 0
            partner_events = (await client.get('/api/events?after_id=0', headers=h(88402))).json()['events']
            assert not any(e['kind'] in ('delete_for_me', 'clear_for_me') for e in partner_events)
    run(scenario())


def test_clear_for_me_bound_and_saved_messages(api_env) -> None:
    path, _, _, app = api_env
    for uid in (88301, 88302):
        add_account(api_env, uid, f'clear_bound_{uid}')
        add_session(path, uid, f'clear-bound-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer clear-bound-{n}'}
        async with await client_for(app) as client:
            first = (await client.post('/api/messages', headers=h(88302), json={'recipient_id': 88301, 'body': 'old'})).json()['id']
            newer = (await client.post('/api/messages', headers=h(88302), json={'recipient_id': 88301, 'body': 'new'})).json()['id']
            cleared = await client.delete(f'/api/conversations/88302/messages?for=me&max_id={first}', headers=h(88301))
            assert cleared.status_code == 200 and cleared.json()['deleted_count'] == 1
            assert [m['id'] for m in (await client.get('/api/messages?with=88302', headers=h(88301))).json()['messages']] == [newer]
            assert [m['id'] for m in (await client.get('/api/messages?with=88301', headers=h(88302))).json()['messages']] == [first, newer]
            saved = await client.post('/api/messages', headers=h(88301), json={'recipient_id': 88301, 'body': 'saved'})
            assert saved.status_code == 201
            self_clear = await client.delete('/api/conversations/88301/messages?for=all', headers=h(88301))
            assert self_clear.status_code == 200 and self_clear.json()['deleted_count'] == 1
            assert (await client.get('/api/messages?with=88301', headers=h(88301))).json()['messages'] == []
    run(scenario())


def test_clear_for_both_revokes_media_access_for_recipient(api_env) -> None:
    path, _, _, app = api_env
    for uid in (88201, 88202):
        add_account(api_env, uid, f'clear_media_{uid}')
        add_session(path, uid, f'clear-media-{uid}')
    async def scenario():
        h = lambda n: {'Authorization': f'Bearer clear-media-{n}'}
        async with await client_for(app) as client:
            image = await client.post('/api/media/images', headers={**h(88201), 'Content-Type': 'image/png'}, content=test_preview_png())
            assert image.status_code == 201
            sent = await client.post('/api/messages', headers=h(88201), json={'recipient_id': 88202, 'media_id': image.json()['id']})
            assert sent.status_code == 201
            url = image.json()['url']
            assert (await client.get(url, headers=h(88202))).status_code == 200
            clear = await client.delete('/api/conversations/88201/messages?for=all', headers=h(88202))
            assert clear.status_code == 200 and clear.json()['deleted_count'] == 1
            assert (await client.get(url, headers=h(88202))).status_code == 404
            assert (await client.get(url, headers=h(88201))).status_code == 200  # owned file is retained
    run(scenario())


def test_static_group_and_channel_locations_are_scoped_forwardable_and_validated(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (88101, 88102, 88103):
        add_account(api_env, uid, f'group_geo_{uid}')
        add_session(path, uid, f'group-geo-{uid}')
    push_checks = []
    def observe_push():
        push_checks.append(True)
        return None
    monkeypatch.setattr(messenger_api, '_firebase_service_account', observe_push)
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer group-geo-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(88101), json={'title': 'Geo group'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(88101), json={'telegram_id': 88102})).status_code == 201
            channel_result = await client.post('/api/channels', headers=h(88101), json={'title': 'Geo channel', 'is_public': False})
            assert channel_result.status_code == 201
            channel = channel_result.json()['id']
            assert (await client.post('/api/channels/join', headers=h(88102), json={'invite_link': channel_result.json()['invite_link']})).status_code == 200
            image = await client.post('/api/media/images', headers={**h(88101), 'Content-Type': 'image/png'}, content=test_preview_png())
            assert image.status_code == 201
            push_checks.clear()
            for scope, peer in (('group', group), ('channel', channel)):
                url = f'/api/{scope}s/{peer}/messages'
                payload = {'location': {'latitude': 52.0, 'longitude': 4.3, 'label': 'Place'}, 'silent': True}
                key = {**h(88101), 'Idempotency-Key': f'geo-{scope}-retry-key-001'}
                first = await client.post(url, headers=key, json=payload)
                retry = await client.post(url, headers=key, json=payload)
                assert first.status_code == retry.status_code == 201, first.text
                assert first.json() == retry.json()
                assert first.json()['body'] == 'Place'
                assert first.json()['location'] == {'latitude': 52.0, 'longitude': 4.3, 'label': 'Place'}
                assert push_checks == []
                changed = await client.post(url, headers=key, json={**payload, 'body': 'other'})
                assert changed.status_code == 409
                history = await client.get(url, headers=h(88102))
                assert history.status_code == 200
                msg = history.json()['messages'][0]
                assert (msg['location_latitude'], msg['location_longitude'], msg['location_label']) == (52.0, 4.3, 'Place')
                assert (await client.get(url, headers=h(88103))).status_code == 403
                assert (await client.post(url, headers=h(88103), json=payload)).status_code == 403
                if scope == 'channel':
                    assert (await client.post(url, headers=h(88102), json=payload)).status_code == 403
                forward = await client.post('/api/forward', headers=h(88101), json={
                    'source_scope': scope, 'source_peer_id': peer, 'target_scope': 'dm',
                    'target_peer_id': 88103, 'message_ids': [msg['id']], 'silent': True})
                assert forward.status_code == 201, forward.text
                copy = forward.json()['messages'][0]
                assert (copy['location_latitude'], copy['location_longitude'], copy['location_label']) == (52.0, 4.3, 'Place')
                for bad in (True, {'latitude': True, 'longitude': 0}, {'latitude': 91, 'longitude': 0},
                            {'latitude': 'NaN', 'longitude': 0}, {'latitude': 0, 'longitude': 181},
                            {'latitude': 1, 'longitude': 2, 'label': 'x' * 121}):
                    assert (await client.post(url, headers=h(88101), json={'location': bad})).status_code == 400
                assert (await client.post(url, headers=h(88101), json={'location': payload['location'], 'media_id': image.json()['id']})).status_code == 400
                empty_label = await client.post(url, headers=h(88101), json={
                    'location': {'latitude': 0, 'longitude': 0}, 'silent': True, 'reply_to_id': msg['id']})
                assert empty_label.status_code == 201 and empty_label.json()['body'] == 'Местоположение'
                assert empty_label.json()['reply_to_id'] == msg['id']
                delete_url = f'/api/group-messages/{msg["id"]}' if scope == 'group' else f'/api/channels/{peer}/messages/{msg["id"]}'
                assert (await client.delete(delete_url, headers=h(88101))).status_code == 200
                with db_split.sqlite_connect(path) as db:
                    assert db.execute('SELECT COUNT(*) FROM message_forward_locations WHERE scope=? AND message_id=?', (scope, msg['id'])).fetchone()[0] == 0
                copied = (await client.get('/api/messages?with=88101', headers=h(88103))).json()['messages']
                assert any(m['id'] == copy['id'] and m['location_latitude'] == 52.0 for m in copied)
    run(scenario())


def test_single_group_idempotency_and_slow_mode(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (88001, 88002, 88003):
        add_account(api_env, uid, f'group_retry_{uid}')
        add_session(path, uid, f'group-retry-{uid}')
    checks = []
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: checks.append(True) or None)
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer group-retry-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(88001), json={'title': 'Safe retries'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(88001), json={'telegram_id': 88002})).status_code == 201
            assert (await client.put(f'/api/groups/{group}/slow-mode', headers=h(88001), json={'seconds': 10})).status_code == 200
            checks.clear()
            headers = {**h(88002), 'Idempotency-Key': 'single-group-retry-key-001'}
            url = f'/api/groups/{group}/messages'
            data = {'body': 'retry this'}
            first, second = await asyncio.gather(client.post(url, headers=headers, json=data), client.post(url, headers=headers, json=data))
            assert first.status_code == second.status_code == 201
            assert first.json() == second.json()
            assert len(checks) == 1
            assert (await client.post(url, headers=headers, json={'body': 'different'})).status_code == 409
            assert (await client.post(url, headers={**h(88002), 'Idempotency-Key': 'another-group-key-001'}, json=data)).status_code == 429
            assert (await client.post(url, headers={**h(88003), 'Idempotency-Key': 'single-group-retry-key-001'}, json=data)).status_code == 403
            history = (await client.get(url, headers=h(88001))).json()['messages']
            assert len(history) == 1 and history[0]['body'] == 'retry this'
            assert (await client.delete(f'/api/groups/{group}/members/88002', headers=h(88001))).status_code == 200
            assert (await client.post(url, headers=headers, json=data)).status_code == 403
    run(scenario())


def test_native_contact_fields_are_private_persistent_and_idempotent(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87901, 87902, 87903):
        add_account(api_env, uid, f'native_contact_{uid}')
        add_session(path, uid, f'native-contact-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer native-contact-{uid}'}
        async with await client_for(app) as client:
            vcard = 'BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Анна Example\r\nEMAIL:a@example.com\r\nEND:VCARD\r\n'
            contact = {'first_name': 'Анна', 'last_name': 'Example', 'phone': '+31 6 12345678', 'vcard': vcard}
            request = {'recipient_id': 87902, 'contact': contact, 'silent': True}
            headers = {**h(87901), 'Idempotency-Key': 'native-contact-retry-001'}
            first = await client.post('/api/messages', headers=headers, json=request)
            retry = await client.post('/api/messages', headers=headers, json=request)
            assert first.status_code == retry.status_code == 201
            assert first.json() == retry.json()
            assert first.json()['body'] == 'Контакт: Анна Example'
            assert first.json()['contact'] == {**contact, 'name': 'Анна Example', 'email': ''}
            changed = await client.post('/api/messages', headers=headers, json={**request, 'contact': {**contact, 'vcard': 'different'}})
            assert changed.status_code == 409
            for actor, peer in ((87901, 87902), (87902, 87901)):
                history = (await client.get(f'/api/messages?with={peer}', headers=h(actor))).json()['messages']
                assert len(history) == 1
                row = history[0]
                assert (row['contact_name'], row['contact_first_name'], row['contact_last_name'], row['contact_phone'], row['contact_vcard']) == ('Анна Example', 'Анна', 'Example', '+31 6 12345678', vcard)
                search = (await client.get(f'/api/messages/search?with={peer}&q=Example', headers=h(actor))).json()['messages']
                assert search[0]['contact_vcard'] == vcard
            assert (await client.get('/api/messages?with=87901', headers=h(87903))).json()['messages'] == []
            for bad in ({**contact, 'vcard': 'x' * 16385}, {**contact, 'vcard': 'BEGIN\x00END'},
                        {**contact, 'vcard': 123}, {**contact, 'first_name': True},
                        {**contact, 'name': 'different'}, {**contact, 'phone': 'bad'}):
                response = await client.post('/api/messages', headers=h(87901), json={**request, 'contact': bad})
                assert response.status_code == 400, response.text
            forward = await client.post('/api/forward', headers=h(87902), json={'source_scope':'dm', 'source_peer_id':87901,
                'target_scope':'dm', 'target_peer_id':87903, 'message_ids':[first.json()['id']]})
            assert forward.status_code == 201, forward.text
            forwarded = (await client.get('/api/messages?with=87902', headers=h(87903))).json()['messages']
            assert len(forwarded) == 1 and forwarded[0]['contact_vcard'] == vcard
            saved = await client.post('/api/messages', headers=h(87901), json={**request, 'recipient_id': 87901})
            assert saved.status_code == 201
            saved_history = (await client.get('/api/messages?with=87901', headers=h(87901))).json()['messages']
            assert saved_history[0]['contact_vcard'] == vcard
            cleared = await client.delete('/api/conversations/87901/messages?for=all', headers=h(87902))
            assert cleared.status_code == 200 and cleared.json()['deleted_count'] == 1
            with db_split.sqlite_connect(path) as db:
                assert db.execute('SELECT COUNT(*) FROM message_contacts WHERE message_id=?', (first.json()['id'],)).fetchone()[0] == 0
    run(scenario())


def test_contact_schema_migrates_old_rows_and_supports_group_cards(api_env) -> None:
    path, _, _, app = api_env
    for uid in (87801, 87802):
        add_account(api_env, uid, f'old_contact_{uid}')
        add_session(path, uid, f'old-contact-{uid}')
    # Simulate the pre-vCard database and retain a legacy card through two startups.
    with db_split.sqlite_connect(path) as db:
        for col in ('contact_first_name', 'contact_last_name', 'contact_vcard'):
            db.execute(f'ALTER TABLE messenger.message_contacts DROP COLUMN {col}')
        now = int(time.time())
        cur = db.execute('INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)', (87801, 87802, 'Контакт: Old User', now))
        mid = cur.lastrowid
        db.execute('INSERT INTO message_contacts(message_id,contact_name,contact_phone,contact_email) VALUES(?,?,?,?)', (mid, 'Old User', '+31 6 12345678', 'old@example.com'))
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer old-contact-{uid}'}
        async with await client_for(app) as client:
            messages = (await client.get('/api/messages?with=87801', headers=h(87802))).json()['messages']
            old = next(row for row in messages if row['id'] == mid)
            assert (old['contact_name'], old['contact_email'], old['contact_first_name'], old['contact_last_name'], old['contact_vcard']) == ('Old User', 'old@example.com', '', '', '')
            group = (await client.post('/api/groups', headers=h(87801), json={'title': 'Contacts'})).json()['id']
            channel = (await client.post('/api/channels', headers=h(87801), json={'title': 'Contacts', 'is_public': False})).json()['id']
            for url in (f'/api/groups/{group}/messages', f'/api/channels/{channel}/messages'):
                response = await client.post(url, headers=h(87801), json={'body': 'Contact card', 'contact': {'name':'Example','phone':'+31 6 12345678'}})
                assert response.status_code == 201, response.text
                history = (await client.get(url, headers=h(87801))).json()['messages']
                assert len(history) == 1 and history[0]['contact_name'] == 'Example'
    run(scenario())


def test_contacts_in_all_chats_and_cross_scope_forwarding(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (86901, 86902, 86903):
        add_account(api_env, uid, f'contact_all_{uid}')
        add_session(path, uid, f'contact-all-{uid}')
    checks = []
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: checks.append(True) or None)
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer contact-all-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(86901), json={'title': 'Cards'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(86901), json={'telegram_id': 86902})).status_code == 201
            channel_data = (await client.post('/api/channels', headers=h(86901), json={'title': 'Cards private', 'is_public': False})).json()
            channel = channel_data['id']
            assert (await client.post('/api/channels/join', headers=h(86902), json={'invite_link': channel_data['invite_link']})).status_code == 200
            card = {'first_name': 'Ada', 'last_name': 'Lovelace', 'phone': '+31 6 12345678', 'email': 'a@example.com', 'vcard': 'BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Ada Lovelace\r\nEND:VCARD\r\n'}
            checks.clear()
            paths = [('dm', '/api/messages', {'recipient_id': 86902, 'contact':card, 'silent':True}),
                     ('group', f'/api/groups/{group}/messages', {'contact':card, 'silent':True}),
                     ('channel', f'/api/channels/{channel}/messages', {'contact':card, 'silent':True})]
            mids = {}
            for scope, url, payload in paths:
                key = {**h(86901), 'Idempotency-Key': f'contact-native-{scope}-key-001'}
                first = await client.post(url, headers=key, json=payload)
                retry = await client.post(url, headers=key, json=payload)
                assert first.status_code == retry.status_code == 201, first.text
                assert first.json() == retry.json()
                assert first.json()['body'] == 'Контакт: Ada Lovelace'
                assert first.json()['contact']['vcard'] == card['vcard']
                mids[scope] = first.json()['id']
                assert checks == []
                target_url = f'/api/messages?with=86901' if scope == 'dm' else url
                history = (await client.get(target_url, headers=h(86902))).json()['messages']
                found = next(m for m in history if m['id'] == mids[scope])
                assert (found['contact_name'], found['contact_phone'], found['contact_email'], found['contact_vcard']) == ('Ada Lovelace', card['phone'], card['email'], card['vcard'])
                if scope != 'dm':
                    assert (await client.get(url, headers=h(86903))).status_code == 403
                    assert (await client.post(url, headers=h(86903), json=payload)).status_code == 403
                    if scope == 'channel':
                        assert (await client.post(url, headers=h(86902), json=payload)).status_code == 403
                    bads = [{'contact':card,'location':{'latitude':0,'longitude':0}},
                            {'contact':card,'media_id':'a'*32}, {'contact':{**card,'phone':'invalid'}}]
                    for bad in bads:
                        assert (await client.post(url, headers=h(86901), json=bad)).status_code == 400
            sources = [('dm', 86902, mids['dm']), ('group', group, mids['group']), ('channel', channel, mids['channel'])]
            for scope, peer, mid in sources:
                for target_scope, target_id in (('dm',86903), ('dm',86901), ('group',group), ('channel',channel)):
                    req = {'source_scope':scope, 'source_peer_id':peer, 'target_scope':target_scope,
                           'target_peer_id':target_id, 'message_ids':[mid], 'silent':True}
                    result = await client.post('/api/forward', headers=h(86901), json=req)
                    assert result.status_code == 201, (req, result.text)
                    copy = result.json()['messages'][0]
                    assert (copy['contact_name'], copy['contact_phone'], copy['contact_vcard']) == ('Ada Lovelace', card['phone'], card['vcard'])
                    url = f'/api/messages?with={target_id}' if target_scope == 'dm' else f'/api/{target_scope}s/{target_id}/messages'
                    history = (await client.get(url, headers=h(86901))).json()['messages']
                    restored = next(m for m in history if m['id'] == copy['id'])
                    assert restored['contact_vcard'] == card['vcard']
            # Failed batches create no partial copies.
            before = len((await client.get(f'/api/groups/{group}/messages', headers=h(86901))).json()['messages'])
            denied = await client.post('/api/forward', headers=h(86901), json={'source_scope':'channel','source_peer_id':channel,
                'target_scope':'group','target_peer_id':group,'message_ids':[mids['channel'], 999999], 'silent':True})
            assert denied.status_code == 404
            assert len((await client.get(f'/api/groups/{group}/messages', headers=h(86901))).json()['messages']) == before
            # Cleanup one source does not remove its channel twin or forwarded copies.
            assert (await client.delete(f'/api/group-messages/{mids["group"]}', headers=h(86901))).status_code == 200
            with db_split.sqlite_connect(path) as db:
                assert db.execute("SELECT COUNT(*) FROM message_scoped_contacts WHERE scope='group' AND message_id=?", (mids['group'],)).fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM message_scoped_contacts WHERE scope='channel' AND message_id=?", (mids['channel'],)).fetchone()[0] == 1
            assert any(m.get('contact_vcard') == card['vcard'] for m in (await client.get('/api/messages?with=86901', headers=h(86903))).json()['messages'])
    run(scenario())


def test_forward_idempotency_rechecks_revoked_access_and_hidden_sources(api_env) -> None:
    path, _, _, app = api_env
    for uid in (86801, 86802, 86803):
        add_account(api_env, uid, f'contact_revoke_{uid}')
        add_session(path, uid, f'contact-revoke-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer contact-revoke-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(86801), json={'title':'Revocation'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(86801), json={'telegram_id':86802})).status_code == 201
            card = {'name':'Private', 'phone':'+1234567890', 'vcard':'BEGIN:VCARD\r\nEND:VCARD'}
            source = await client.post(f'/api/groups/{group}/messages', headers=h(86801), json={'contact':card, 'silent':True})
            assert source.status_code == 201
            req = {'source_scope':'group','source_peer_id':group,'target_scope':'dm','target_peer_id':86803,'message_ids':[source.json()['id']], 'silent':True}
            key = {**h(86802), 'Idempotency-Key':'contact-forward-revocation-001'}
            first = await client.post('/api/forward', headers=key, json=req)
            assert first.status_code == 201
            assert (await client.post('/api/forward', headers=key, json=req)).json() == first.json()
            assert (await client.delete(f'/api/groups/{group}/members/86802', headers=h(86801))).status_code == 200
            assert (await client.post('/api/forward', headers=key, json=req)).status_code == 403
            dm = await client.post('/api/messages', headers=h(86801), json={'recipient_id':86802,'contact':card,'silent':True})
            assert dm.status_code == 201
            req = {'source_scope':'dm','source_peer_id':86801,'target_scope':'dm','target_peer_id':86803,'message_ids':[dm.json()['id']], 'silent':True}
            key = {**h(86802), 'Idempotency-Key':'contact-forward-hidden-001'}
            assert (await client.post('/api/forward', headers=key, json=req)).status_code == 201
            assert (await client.delete(f'/api/messages/{dm.json()["id"]}?for=me', headers=h(86802))).status_code == 200
            assert (await client.post('/api/forward', headers=key, json=req)).status_code == 404
    run(scenario())


def test_venue_round_trip_in_all_chats_and_forwarding(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (86701, 86702, 86703):
        add_account(api_env, uid, f'venue_{uid}')
        add_session(path, uid, f'venue-{uid}')
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: None)
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer venue-{uid}'}
        venue = {'address': 'Straat 5, Naaldwijk', 'provider': 'example', 'venue_id': 'abc:123', 'venue_type': 'cafe'}
        location = {'latitude': 52.0, 'longitude': 4.2, 'label': 'Café 🌷', 'venue': venue}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(86701), json={'title': 'Places'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(86701), json={'telegram_id': 86702})).status_code == 201
            channel_data = (await client.post('/api/channels', headers=h(86701), json={'title': 'Places', 'is_public': False})).json()
            channel = channel_data['id']
            assert (await client.post('/api/channels/join', headers=h(86702), json={'invite_link': channel_data['invite_link']})).status_code == 200
            sources = []
            for scope, peer, url, extra in (
                ('dm', 86702, '/api/messages', {'recipient_id': 86702}),
                ('group', group, f'/api/groups/{group}/messages', {}),
                ('channel', channel, f'/api/channels/{channel}/messages', {}),
            ):
                payload = {**extra, 'location': location, 'silent': True}
                key = {**h(86701), 'Idempotency-Key': f'venue-idempotency-{scope}-001'}
                first = await client.post(url, headers=key, json=payload)
                assert first.status_code == 201, first.text
                assert (await client.post(url, headers=key, json=payload)).json() == first.json()
                assert first.json()['location'] == location
                changed = {**payload, 'location': {**location, 'venue': {**venue, 'address': 'Changed'}}}
                assert (await client.post(url, headers=key, json=changed)).status_code == 409
                mid = first.json()['id']
                sources.append((scope, peer, mid))
                history_url = '/api/messages?with=86701' if scope == 'dm' else url
                rows = (await client.get(history_url, headers=h(86702))).json()['messages']
                found = next(row for row in rows if row['id'] == mid)
                assert found['location_label'] == location['label']
                assert json.loads(found['location_venue_json']) == venue
                if scope != 'dm':
                    assert (await client.get(url, headers=h(86703))).status_code == 403
            for scope, peer, mid in sources:
                for dest, target in (('dm', 86701), ('dm', 86703), ('group', group), ('channel', channel)):
                    request = {'source_scope': scope, 'source_peer_id': peer, 'target_scope': dest,
                               'target_peer_id': target, 'message_ids': [mid], 'silent': True}
                    forwarded = await client.post('/api/forward', headers=h(86701), json=request)
                    assert forwarded.status_code == 201, forwarded.text
                    item = forwarded.json()['messages'][0]
                    assert json.loads(item['location_venue_json']) == venue
                    history_url = f'/api/messages?with={target}' if dest == 'dm' else f'/api/{dest}s/{target}/messages'
                    history = (await client.get(history_url, headers=h(86701))).json()['messages']
                    saved = next(row for row in history if row['id'] == item['id'])
                    assert saved['location_label'] == location['label']
                    assert json.loads(saved['location_venue_json']) == venue
            search = (await client.get('/api/messages/search?with=86702&q=Café', headers=h(86701))).json()['messages']
            assert json.loads(search[0]['location_venue_json']) == venue
            for bad in (None, True, [], {'address': 42}, {'address': 'x' * 513},
                        {'venue_id': 'bad\x00id'}, {'unexpected': 'value'}):
                response = await client.post('/api/messages', headers=h(86701), json={
                    'recipient_id': 86702, 'location': {**location, 'venue': bad}})
                assert response.status_code == 400, (bad, response.text)
            empty_title = await client.post('/api/messages', headers=h(86701), json={
                'recipient_id': 86702, 'location': {**location, 'label': ''}})
            assert empty_title.status_code == 400
    run(scenario())


def test_venue_schema_migrates_existing_location_rows(api_env) -> None:
    path, _, _, app = api_env
    for uid in (86601, 86602):
        add_account(api_env, uid, f'old_geo_{uid}')
        add_session(path, uid, f'old-geo-{uid}')
    with db_split.sqlite_connect(path) as db:
        for table in ('message_locations', 'message_forward_locations'):
            db.execute(f'ALTER TABLE messenger.{table} DROP COLUMN venue_json')
        mid = db.execute('INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)',
                         (86601, 86602, 'Old place', int(time.time()))).lastrowid
        db.execute('INSERT INTO message_locations(message_id,latitude,longitude,label) VALUES(?,?,?,?)',
                   (mid, 52.0, 4.0, 'Old place'))
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))
    async def scenario():
        async with await client_for(app) as client:
            response = await client.get('/api/messages?with=86601', headers={'Authorization': 'Bearer old-geo-86602'})
            row = next(row for row in response.json()['messages'] if row['id'] == mid)
            assert (row['location_latitude'], row['location_longitude'], row['location_label'], row['location_venue_json']) == (52.0, 4.0, 'Old place', '')
    run(scenario())


def test_text_entities_round_trip_all_scopes_and_forward(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (86901, 86902, 86903):
        add_account(api_env, uid, f'entity_{uid}')
        add_session(path, uid, f'entity-{uid}')
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: None)

    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer entity-{uid}'}
        body = '  A🌷bc  '
        entities = [{'type': 'custom_emoji', 'offset': 3, 'length': 2, 'document_id': '5832279504491381685'},
                    {'type': 'bold', 'offset': 3, 'length': 2},
                    {'type': 'italic', 'offset': 3, 'length': 4},
                    {'type': 'text_url', 'offset': 5, 'length': 2, 'url': 'https://example.org/a'},
                    {'type': 'pre', 'offset': 0, 'length': 2, 'language': 'python'}]
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(86901), json={'title': 'Entities'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(86901), json={'telegram_id': 86902})).status_code == 201
            channel_data = (await client.post('/api/channels', headers=h(86901), json={'title': 'Entities', 'is_public': False})).json()
            channel = channel_data['id']
            assert (await client.post('/api/channels/join', headers=h(86902), json={'invite_link': channel_data['invite_link']})).status_code == 200
            sources = []
            for scope, peer, url, extra in (('dm', 86902, '/api/messages', {'recipient_id': 86902}),
                                             ('group', group, f'/api/groups/{group}/messages', {}),
                                             ('channel', channel, f'/api/channels/{channel}/messages', {})):
                payload = {**extra, 'body': body, 'entities': entities, 'silent': True}
                key = {**h(86901), 'Idempotency-Key': f'entities-{scope}-0001'}
                first = await client.post(url, headers=key, json=payload)
                assert first.status_code == 201, first.text
                assert first.json()['entities'] == entities
                assert (await client.post(url, headers=key, json=payload)).json() == first.json()
                assert (await client.post(url, headers=key, json={**payload, 'entities': []})).status_code == 409
                mid = first.json()['id']
                sources.append((scope, peer, mid, url))
                history_url = '/api/messages?with=86901' if scope == 'dm' else url
                rows = (await client.get(history_url, headers=h(86902))).json()['messages']
                found = next(row for row in rows if row['id'] == mid)
                assert found['body'] == body and found['entities'] == entities
                search_url = '/api/messages/search?with=86902&q=bc' if scope == 'dm' else f'/api/{scope}s/{peer}/messages/search?q=bc'
                found = next(row for row in (await client.get(search_url, headers=h(86901))).json()['messages'] if row['id'] == mid)
                assert found['entities'] == entities
                if scope != 'dm':
                    assert (await client.get(url, headers=h(86903))).status_code == 403
            for scope, peer, mid, url in sources:
                for dest, target in (('dm', 86903), ('group', group), ('channel', channel)):
                    req = {'source_scope': scope, 'source_peer_id': peer, 'target_scope': dest,
                           'target_peer_id': target, 'message_ids': [mid], 'silent': True}
                    response = await client.post('/api/forward', headers=h(86901), json=req)
                    assert response.status_code == 201, response.text
                    item = response.json()['messages'][0]
                    assert item['body'] == body and item['entities'] == entities
                    history = f'/api/messages?with={target}' if dest == 'dm' else f'/api/{dest}s/{target}/messages'
                    saved = next(row for row in (await client.get(history, headers=h(86901))).json()['messages'] if row['id'] == item['id'])
                    assert saved['entities'] == entities
                edit_url = f'/api/messages/{mid}' if scope == 'dm' else f'{url}/{mid}'
                edited = await client.patch(edit_url, headers=h(86901), json={'body': '🌷X ', 'entities': [{'type': 'underline', 'offset': 0, 'length': 2}]})
                assert edited.status_code == 200 and edited.json()['entities'][0]['length'] == 2
                history = '/api/messages?with=86902' if scope == 'dm' else url
                found = next(row for row in (await client.get(history, headers=h(86901))).json()['messages'] if row['id'] == mid)
                assert found['body'] == '🌷X ' and found['entities'] == edited.json()['entities']
                rejected = await client.patch(edit_url, headers=h(86901), json={'body': ' legacy '})
                assert rejected.status_code == 409
                unchanged = next(row for row in (await client.get(history, headers=h(86901))).json()['messages'] if row['id'] == mid)
                assert unchanged['entities'] == edited.json()['entities']
                cleared = await client.patch(edit_url, headers=h(86901), json={'body': ' legacy ', 'entities': []})
                assert cleared.status_code == 200 and cleared.json()['body'] == ' legacy '
                found = next(row for row in (await client.get(history, headers=h(86901))).json()['messages'] if row['id'] == mid)
                assert 'entities' not in found
            src = await client.post('/api/messages', headers=h(86901), json={'recipient_id': 86902, 'body': body, 'entities': entities, 'silent': True})
            legacy = await client.post(f"/api/messages/{src.json()['id']}/forward", headers=h(86901), json={'recipient_id': 86903})
            assert legacy.status_code == 201 and legacy.json()['entities'] == entities
    run(scenario())


def test_text_entities_validation_and_legacy_compatibility(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (86911, 86912):
        add_account(api_env, uid, f'entity_{uid}')
        add_session(path, uid, f'entity-{uid}')
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: None)
    async def scenario():
        headers = {'Authorization': 'Bearer entity-86911'}
        async with await client_for(app) as client:
            base = {'recipient_id': 86912, 'body': '🌷ab', 'silent': True}
            bad_entities = [None, {}, [None], [{'type': 'unknown', 'offset': 0, 'length': 2}],
                [{'type': 'bold', 'offset': 1, 'length': 1}], [{'type': 'bold', 'offset': 0, 'length': 1}],
                [{'type': 'bold', 'offset': 0, 'length': 5}], [{'type': 'bold', 'offset': True, 'length': 2}],
                [{'type': 'bold', 'offset': 0, 'length': 0}], [{'type': 'bold', 'offset': 0, 'length': 2, 'other': 1}],
                [{'type': 'text_url', 'offset': 0, 'length': 2, 'url': 'https://[invalid'}],
                [{'type': 'text_url', 'offset': 0, 'length': 2, 'url': 'javascript:alert(1)'}],
                [{'type': 'text_url', 'offset': 0, 'length': 2, 'url': 'https://a:bad'}],
                [{'type': 'pre', 'offset': 0, 'length': 2, 'language': 'x\n'}],
                [{'type': 'bold', 'offset': 0, 'length': 2}] * 101,
                [{'type': 'bold', 'offset': 0, 'length': 2}] * 2]
            for entities in bad_entities:
                r = await client.post('/api/messages', headers=headers, json={**base, 'entities': entities})
                assert r.status_code == 400, (entities, r.text)
            r = await client.post('/api/messages', headers=headers, json={**base, 'contact': {'name': 'A', 'phone': '+31612345678'}, 'entities': []})
            assert r.status_code == 400
            r = await client.post('/api/messages', headers=headers, json={**base, 'body': '  old  '})
            assert r.status_code == 201 and r.json()['body'] == 'old' and 'entities' not in r.json()
            contact = await client.post('/api/messages', headers=headers, json={**base, 'contact': {'name': 'A', 'phone': '+31612345678'}})
            assert contact.status_code == 201, contact.text
            edit = await client.patch(f"/api/messages/{contact.json()['id']}", headers=headers, json={'body': 'X', 'entities': []})
            assert edit.status_code == 200  # explicitly empty formatting is safe for existing attachments
            edit = await client.patch(f"/api/messages/{contact.json()['id']}", headers=headers, json={'body': 'X', 'entities': [{'type': 'bold', 'offset': 0, 'length': 1}]})
            assert edit.status_code == 400
            for endpoint in ('/api/messages/schedule', '/api/messages/when-online', '/api/messages/album'):
                r = await client.post(endpoint, headers=headers, json={**base, 'media_ids': ['a' * 32, 'b' * 32], 'entities': []})
                assert r.status_code == 400, (endpoint, r.text)
            for bad in ('\ud800', '\udfff'):
                with pytest.raises(messenger_api.HTTPException):
                    messenger_api._message_body_and_entities({'body': bad + 'a', 'entities': []})
    run(scenario())


def test_text_entities_schema_upgrade_is_repeatable(api_env) -> None:
    path, _, _, _ = api_env
    with db_split.sqlite_connect(path) as db:
        mid = db.execute("INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(1,2,'Old text',100)").lastrowid
        for table in ('messages', 'group_messages', 'channel_messages'):
            db.execute(f'ALTER TABLE messenger.{table} DROP COLUMN entities_json')
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        for table in ('messages', 'group_messages', 'channel_messages'):
            columns = {row[1] for row in db.execute(f'PRAGMA messenger.table_info({table})')}
            assert 'entities_json' in columns
        assert db.execute('SELECT body, entities_json FROM messages WHERE id=?', (mid,)).fetchone() == ('Old text', '[]')


def test_formatting_media_caption_round_trip_and_drop(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid in (86921, 86922):
        add_account(api_env, uid, f'caption_{uid}')
        add_session(path, uid, f'caption-{uid}')
    monkeypatch.setattr(messenger_api, '_firebase_service_account', lambda: None)
    async def scenario():
        h = {'Authorization': 'Bearer caption-86921'}
        async with await client_for(app) as client:
            upload = await client.post('/api/media/images', headers={**h, 'Content-Type': 'image/png'}, content=test_preview_png())
            assert upload.status_code == 201, upload.text
            media_id = upload.json()['id']
            group = (await client.post('/api/groups', headers=h, json={'title': 'Format captions'})).json()['id']
            channel = (await client.post('/api/channels', headers=h, json={'title': 'Format captions', 'is_public': False})).json()['id']
            body = '🌷 @test #tag example.com'
            entities = [{'type': 'bold', 'offset': 0, 'length': 2}, {'type': 'mention', 'offset': 3, 'length': 5},
                        {'type': 'hashtag', 'offset': 9, 'length': 4}, {'type': 'url', 'offset': 14, 'length': 11}]
            for scope, peer, url, extra in (('dm', 86922, '/api/messages', {'recipient_id': 86922}),
                                             ('group', group, f'/api/groups/{group}/messages', {}),
                                             ('channel', channel, f'/api/channels/{channel}/messages', {})):
                payload = {**extra, 'body': body, 'entities': entities, 'media_id': media_id, 'silent': True}
                key = {**h, 'Idempotency-Key': f'caption-idempotency-{scope}-001'}
                sent = await client.post(url, headers=key, json=payload)
                assert sent.status_code == 201, sent.text
                assert sent.json()['entities'] == entities
                assert (await client.post(url, headers=key, json=payload)).json() == sent.json()
                mid = sent.json()['id']
                history_url = '/api/messages?with=86922' if scope == 'dm' else url
                found = next(row for row in (await client.get(history_url, headers=h)).json()['messages'] if row['id'] == mid)
                assert found['body'] == body and found['entities'] == entities and found['media_id'] == media_id
                forward = {'source_scope': scope, 'source_peer_id': peer, 'target_scope': 'dm',
                           'target_peer_id': 86922, 'message_ids': [mid], 'silent': True}
                result = await client.post('/api/forward', headers=h, json=forward)
                assert result.status_code == 201, result.text
                assert result.json()['messages'][0]['entities'] == entities
                result = await client.post('/api/forward', headers=h, json={**forward, 'drop_media_captions': True})
                assert result.status_code == 201, result.text
                assert result.json()['messages'][0]['body'] == '' and 'entities' not in result.json()['messages'][0]
                edit_url = f'/api/messages/{mid}' if scope == 'dm' else f'{url}/{mid}'
                changed = await client.patch(edit_url, headers=h, json={'body': '🌷 edited', 'entities': [{'type': 'italic', 'offset': 0, 'length': 2}]})
                assert changed.status_code == 200, changed.text
                history = (await client.get(history_url, headers=h)).json()['messages']
                found = next(row for row in history if row['id'] == mid)
                assert found['entities'] == changed.json()['entities'] and found['media_id'] == media_id
    run(scenario())


def test_typing_active_snapshot_is_private_paginated_and_ephemeral(api_env) -> None:
    path, _, _, app = api_env
    for uid in (86931, 86932, 86933, 86934):
        add_account(api_env, uid, f'typing_snapshot_{uid}')
        add_session(path, uid, f'typing-snapshot-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer typing-snapshot-{uid}'}
        async with await client_for(app) as client:
            assert (await client.get('/api/typing/active')).status_code == 401
            group = (await client.post('/api/groups', headers=h(86931), json={'title': 'Typing snapshot'})).json()['id']
            for uid in (86932, 86933):
                assert (await client.post(f'/api/groups/{group}/members', headers=h(86931), json={'telegram_id': uid})).status_code == 201
            for uid, scope, peer in ((86932, 'dm', 86931), (86933, 'dm', 86931),
                                      (86932, 'group', group), (86933, 'group', group),
                                      (86934, 'dm', 86932)):
                assert (await client.put('/api/typing', headers=h(uid), json={'scope': scope, 'peer_id': peer, 'is_typing': True})).status_code == 200
            cursor = {}
            combined = []
            for _ in range(10):
                r = await client.get('/api/typing/active', headers=h(86931), params={'limit': 1, **cursor})
                assert r.status_code == 200, r.text
                data = r.json()
                assert len(data['typing_users']) <= 1 and data['server_time'] > 0
                combined.extend(data['typing_users'])
                if not data['has_more']:
                    assert data['next_cursor'] is None
                    break
                c = data['next_cursor']
                cursor = {'after_scope': c['scope'], 'after_peer_id': c['peer_id'], 'after_user_id': c['user_id']}
            else:
                pytest.fail('cursor did not terminate')
            assert [(r['scope'], r['peer_id'], r['id']) for r in combined] == [
                ('dm', 86932, 86932), ('dm', 86933, 86933), ('group', group, 86932), ('group', group, 86933)]
            assert all(0 < r['expires_at'] - data['server_time'] <= 8 for r in combined)
            assert 'phone' not in str(combined)
            outsider = (await client.get('/api/typing/active', headers=h(86934))).json()['typing_users']
            assert outsider == []
            own = (await client.get('/api/typing/active', headers=h(86932))).json()['typing_users']
            assert all(r['id'] != 86932 for r in own)
            for params in ({'after_scope': 'bogus', 'after_peer_id': 1, 'after_user_id': 1},
                           {'after_scope': 'dm'}, {'after_peer_id': 1}, {'limit': 501}):
                assert (await client.get('/api/typing/active', headers=h(86931), params=params)).status_code in (400, 422)
            # A new block hides a pre-existing active indicator immediately, not after its TTL.
            assert (await client.post('/api/blocks', headers=h(86931), json={'user_id': 86932})).status_code == 201
            visible = (await client.get('/api/typing/active', headers=h(86931))).json()['typing_users']
            assert ('dm', 86932) not in [(r['scope'], r['id']) for r in visible]
            assert ('group', 86932) in [(r['scope'], r['id']) for r in visible]  # group policy matches /api/typing
            assert (await client.delete('/api/blocks/86932', headers=h(86931))).status_code == 200
            assert (await client.post('/api/blocks', headers=h(86932), json={'user_id': 86931})).status_code == 201
            visible = (await client.get('/api/typing/active', headers=h(86931))).json()['typing_users']
            assert ('dm', 86932) not in [(r['scope'], r['id']) for r in visible]
            assert (await client.delete(f'/api/groups/{group}/members/86933', headers=h(86931))).status_code == 200
            visible = (await client.get('/api/typing/active', headers=h(86931))).json()['typing_users']
            assert ('group', 86933) not in [(r['scope'], r['id']) for r in visible]
            with db_split.sqlite_connect(path) as db:
                db.execute("UPDATE typing_indicator_sessions SET expires_at=? WHERE user_telegram_id=?", (int(time.time()) - 1, 86933))
                db.execute("UPDATE accounts SET is_banned=1 WHERE telegram_id=?", (86932,))
            visible = (await client.get('/api/typing/active', headers=h(86931))).json()['typing_users']
            assert visible == []
    run(scenario())


def test_typing_sessions_aggregate_and_cancel_independently(api_env) -> None:
    path, _, _, app = api_env
    for uid in (86941, 86942, 86943):
        add_account(api_env, uid, f'typing_session_{uid}')
    add_session(path, 86941, 'typing-session-first')
    add_session(path, 86941, 'typing-session-second')
    add_session(path, 86942, 'typing-session-viewer')
    add_session(path, 86943, 'typing-session-outsider')
    async def scenario():
        first = {'Authorization': 'Bearer typing-session-first'}
        second = {'Authorization': 'Bearer typing-session-second'}
        viewer = {'Authorization': 'Bearer typing-session-viewer'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=viewer, json={'title': 'Two devices'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=viewer, json={'telegram_id': 86941})).status_code == 201
            for scope, peer in (('dm', 86942), ('group', group)):
                payload = {'scope': scope, 'peer_id': peer, 'is_typing': True}
                responses = await asyncio.gather(client.put('/api/typing', headers=first, json=payload),
                                                 client.put('/api/typing', headers=second, json=payload))
                assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
            async def rows():
                # Limit one catches duplicate user rows breaking cursor boundaries.
                result, cursor = [], {}
                for _ in range(5):
                    data = (await client.get('/api/typing/active', headers=viewer, params={'limit': 1, **cursor})).json()
                    result.extend(data['typing_users'])
                    if not data['has_more']:
                        return result
                    c = data['next_cursor']
                    cursor = {'after_scope': c['scope'], 'after_peer_id': c['peer_id'], 'after_user_id': c['user_id']}
                pytest.fail('typing pagination did not terminate')
            found = await rows()
            assert [(r['scope'], r['peer_id'], r['id']) for r in found] == [('dm', 86941, 86941), ('group', group, 86941)]
            assert 'session_hash' not in str(found) and 'typing-session-' not in str(found)
            for scope, peer in (('dm', 86942), ('group', group)):
                stop = await client.put('/api/typing', headers=first, json={'scope': scope, 'peer_id': peer, 'is_typing': False})
                assert stop.status_code == 200
            assert len(await rows()) == 2  # second device remains active
            one = await client.get('/api/typing', headers=viewer, params={'scope': 'dm', 'peer_id': 86941})
            assert one.json()['count'] == 1 and one.json()['typing_users'][0]['id'] == 86941
            # Restart one session, revoke the other; no stale session leaks into results.
            assert (await client.put('/api/typing', headers=first, json={'scope': 'dm', 'peer_id': 86942, 'is_typing': True})).status_code == 200
            assert (await client.post('/api/auth/logout', headers=second)).status_code == 200
            remaining = await rows()
            assert [(r['scope'], r['id']) for r in remaining] == [('dm', 86941)]
            assert (await client.put('/api/typing', headers=second, json={'scope': 'dm', 'peer_id': 86942, 'is_typing': True})).status_code == 401
            assert (await client.put('/api/typing', headers=first, json={'scope': 'dm', 'peer_id': 86942, 'is_typing': False})).status_code == 200
            assert await rows() == []
            with db_split.sqlite_connect(path) as db:
                saved = db.execute('SELECT session_hash FROM typing_indicator_sessions').fetchall()
                assert all(token not in str(saved) for token in ('typing-session-first', 'typing-session-second'))
    run(scenario())


def test_typing_session_upgrade_is_idempotent_and_drops_no_legacy_data(api_env) -> None:
    path, _, _, _ = api_env
    now = int(time.time())
    with db_split.sqlite_connect(path) as db:
        db.execute('DROP TABLE messenger.typing_indicator_sessions')
        db.execute("INSERT INTO typing_indicators(scope,chat_id,user_telegram_id,updated_at,expires_at) VALUES('dm',1,2,?,?)", (now, now + 8))
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        assert db.execute("SELECT count(*) FROM typing_indicators WHERE chat_id=1 AND user_telegram_id=2").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM typing_indicator_sessions").fetchone()[0] == 0
        assert 'typing_indicator_sessions' in {row[0] for row in db.execute("SELECT name FROM messenger.sqlite_master WHERE type='table'")}


def test_typing_snapshot_does_not_outlive_authenticated_session(api_env) -> None:
    path, _, _, app = api_env
    for uid in (86951, 86952):
        add_account(api_env, uid, f'typing_expiry_{uid}')
    add_session(path, 86951, 'typing-session-short')
    add_session(path, 86952, 'typing-session-observer')
    async def scenario():
        sender = {'Authorization': 'Bearer typing-session-short'}
        observer = {'Authorization': 'Bearer typing-session-observer'}
        async with await client_for(app) as client:
            assert (await client.put('/api/typing', headers=sender, json={'scope': 'dm', 'peer_id': 86952, 'is_typing': True})).status_code == 200
            digest = hashlib.sha256(b'typing-session-short').hexdigest()
            with db_split.sqlite_connect(path) as db:
                deadline = int(time.time()) + 2
                db.execute('UPDATE api_sessions SET expires_at=? WHERE token_hash=?', (deadline, digest))
            data = (await client.get('/api/typing/active', headers=observer)).json()
            assert len(data['typing_users']) == 1 and data['typing_users'][0]['expires_at'] == deadline
            with db_split.sqlite_connect(path) as db:
                db.execute('UPDATE api_sessions SET expires_at=? WHERE token_hash=?', (int(time.time()) - 1, digest))
            assert (await client.get('/api/typing/active', headers=observer)).json()['typing_users'] == []
            legacy = await client.get('/api/typing', headers=observer, params={'scope': 'dm', 'peer_id': 86951})
            assert legacy.json()['count'] == 0
    run(scenario())


def test_pin_visibility_and_private_channel_access(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98101, "pin-visible-owner"), (98102, "pin-hidden-peer"), (98103, "pin-private-guest")):
        add_account(api_env, uid, f"pin_visibility_{uid}")
        add_session(path, uid, token)

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = {"Authorization": "Bearer pin-visible-owner"}
            peer = {"Authorization": "Bearer pin-hidden-peer"}
            guest = {"Authorization": "Bearer pin-private-guest"}
            sent = await client.post("/api/messages", headers=owner,
                                     json={"recipient_id": 98102, "body": "hidden pin"})
            assert sent.status_code == 201
            message_id = sent.json()["id"]
            owner_args = {"scope": "dm", "peer_id": 98102, "message_id": message_id}
            peer_args = {"scope": "dm", "peer_id": 98101, "message_id": message_id}
            assert (await client.post("/api/pins", headers=owner, json=owner_args)).status_code == 200
            assert (await client.delete(f"/api/messages/{message_id}?for=me", headers=peer)).status_code == 200
            cursor = (await client.get("/api/events", headers=owner)).json()["latest_id"]
            assert (await client.delete("/api/pins", headers=peer, params=peer_args)).status_code == 404
            assert (await client.post("/api/pins", headers=peer, json=peer_args)).status_code == 404
            assert (await client.get(f"/api/events?after_id={cursor}", headers=owner)).json()["events"] == []
            assert (await client.get("/api/pins", headers=owner, params={"scope": "dm", "peer_id": 98102})).json()["count"] == 1
            assert (await client.delete("/api/pins", headers=owner, params=owner_args)).status_code == 200
            assert (await client.post("/api/pins", headers=peer, json=peer_args)).status_code == 404

            created = await client.post("/api/channels", headers=owner,
                                        json={"title": "Private pins", "is_public": False})
            assert created.status_code == 201
            channel_id = created.json()["id"]
            post = await client.post(f"/api/channels/{channel_id}/messages", headers=owner,
                                     json={"body": "private pinned post"})
            assert post.status_code == 201
            assert (await client.post("/api/pins", headers=owner,
                                     json={"scope": "channel", "peer_id": channel_id,
                                           "message_id": post.json()["id"]})).status_code == 200
            params = {"scope": "channel", "peer_id": channel_id}
            assert (await client.get("/api/pins", headers=guest, params=params)).status_code == 403
            assert (await client.post("/api/channels/join", headers=guest,
                                      json={"invite_link": created.json()["invite_link"]})).status_code == 200
            listed = await client.get("/api/pins", headers=guest, params=params)
            assert listed.status_code == 200 and listed.json()["count"] == 1
            with db_split.sqlite_connect(path) as db:
                db.execute("DELETE FROM channel_members WHERE channel_id=? AND telegram_id=?", (channel_id, 98103))
            assert (await client.get("/api/pins", headers=guest, params=params)).status_code == 403
            assert (await client.get("/api/pins", headers=owner, params=params)).json()["count"] == 1
            assert (await client.get("/api/pins", headers=owner,
                                     params={"scope": "channel", "peer_id": 999999})).status_code == 404
    run(scenario())


def test_personal_pins_and_keyset_paging(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98201, "pins-a"), (98202, "pins-b"), (98203, "pins-x")):
        add_account(api_env, uid, f"pins_user_{uid}")
        add_session(path, uid, token)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a, b, x = ({"Authorization": f"Bearer pins-{token}"} for token in ("a", "b", "x"))
            sent = await client.post("/api/messages", headers=a, json={"recipient_id": 98202, "body": "first"})
            assert sent.status_code == 201
            mid = sent.json()["id"]
            args_a = {"scope": "dm", "peer_id": 98202, "message_id": mid}
            args_b = {"scope": "dm", "peer_id": 98201, "message_id": mid}
            ca = (await client.get('/api/events', headers=a)).json()['latest_id']
            cb = (await client.get('/api/events', headers=b)).json()['latest_id']
            assert (await client.post('/api/pins/v2', headers=a, json={**args_a, 'one_side': True})).json()['status'] == 'pinned'
            assert (await client.post('/api/pins', headers=a, json={**args_a, 'one_side': True})).json()['status'] == 'already_pinned'
            assert [e['kind'] for e in (await client.get(f'/api/events?after_id={ca}', headers=a)).json()['events']] == ['pin_local']
            assert (await client.get(f'/api/events?after_id={cb}', headers=b)).json()['events'] == []
            async def ids(h, peer):
                result = await client.get('/api/pins', headers=h, params={'scope':'dm','peer_id':peer,'order_by_id':True})
                assert result.status_code == 200
                return [m['message_id'] for m in result.json()['pinned_messages']]
            assert await ids(a, 98202) == [mid]
            assert await ids(b, 98201) == []
            assert (await client.post('/api/pins', headers=b, json=args_b)).json()['status'] == 'pinned'
            assert await ids(a, 98202) == [mid] and await ids(b, 98201) == [mid]
            assert (await client.delete('/api/pins', headers=b, params={**args_b, 'one_side': True})).json()['status'] == 'unpinned'
            assert await ids(a, 98202) == [mid] and await ids(b, 98201) == []
            assert (await client.post('/api/pins', headers=a, json=args_a)).json()['status'] == 'pinned'
            assert await ids(b, 98201) == [mid]
            assert (await client.delete('/api/pins', headers=a, params=args_a)).json()['status'] == 'unpinned'
            assert await ids(a, 98202) == await ids(b, 98201) == []
            assert (await client.post('/api/pins', headers=x, json={**args_b, 'one_side': True})).status_code == 404
            assert (await client.post('/api/pins/v2', headers=a, json={**args_a, 'one_side': 'yes'})).status_code == 400
            assert (await client.post('/api/pins/v2', headers=a, json={**args_a, 'notify': 'yes'})).status_code == 400
            assert (await client.get('/api/pins', headers=a, params={'scope':'dm','peer_id':98202,'before_id':mid})).status_code == 400
            # Seed >100 messages without hitting the send rate limit.
            with db_split.sqlite_connect(path) as db:
                for i in range(105):
                    cur = db.execute('INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(98201,98202,?,?)', (f'p{i}', 1000+i))
                    db.execute("INSERT INTO pinned_messages(scope,chat_id,message_id,pinned_by,created_at) VALUES('dm',0,?,98201,?)", (cur.lastrowid, 1000+i))
            seen = []
            before = 0
            while True:
                response = await client.get('/api/pins', headers=a, params={'scope':'dm','peer_id':98202, 'order_by_id':True, 'limit':17, 'before_id':before})
                assert response.status_code == 200
                data = response.json()
                assert data['total_count'] == 105
                page = [r['message_id'] for r in data['pinned_messages']]
                assert page == sorted(page, reverse=True)
                seen.extend(page)
                if len(page) < 17: break
                before = page[-1]
            assert len(seen) == len(set(seen)) == 105
            # Per-user overrides are cleaned up when a message is deleted for all.
            assert (await client.post('/api/pins', headers=a, json={**args_a, 'one_side': True})).status_code == 200
            assert (await client.delete(f'/api/messages/{mid}?for=all', headers=b)).status_code == 200
            with db_split.sqlite_connect(path) as db:
                assert db.execute('SELECT COUNT(*) FROM dm_pin_overrides WHERE message_id=?', (mid,)).fetchone()[0] == 0
    run(scenario())


def test_clear_pins_is_bounded_authorized_and_idempotent(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98301, 'clear-pin-a'), (98302, 'clear-pin-b'), (98303, 'clear-pin-x')):
        add_account(api_env, uid, f'clear_pin_{uid}')
        add_session(path, uid, token)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization':'Bearer clear-pin-a'}
            b = {'Authorization':'Bearer clear-pin-b'}
            x = {'Authorization':'Bearer clear-pin-x'}
            ids = []
            for body in ('one', 'two', 'three'):
                r = await client.post('/api/messages', headers=a, json={'recipient_id':98302,'body':body})
                ids.append(r.json()['id'])
                assert (await client.post('/api/pins', headers=a, json={'scope':'dm','peer_id':98302,'message_id':ids[-1]})).status_code == 200
            cursor = (await client.get('/api/events', headers=b)).json()['latest_id']
            payload = {'scope':'dm','peer_id':98302,'max_id':ids[1]}
            assert (await client.post('/api/pins/clear', headers=a, json=payload)).status_code == 400
            key = {**a, 'Idempotency-Key':'clear-pins-key-123456'}
            result = await client.post('/api/pins/clear', headers=key, json=payload)
            assert result.status_code == 200 and result.json()['count'] == 2
            events = (await client.get(f'/api/events?after_id={cursor}', headers=b)).json()['events']
            assert [e['message_id'] for e in events if e['kind']=='unpin'] == ids[:2]
            assert (await client.post('/api/pins', headers=a, json={'scope':'dm','peer_id':98302,'message_id':ids[0]})).status_code == 200
            assert (await client.post('/api/pins/clear', headers=key, json=payload)).json() == result.json()
            listed = await client.get('/api/pins', headers=a, params={'scope':'dm','peer_id':98302,'order_by_id':True})
            assert [v['message_id'] for v in listed.json()['pinned_messages']] == [ids[2],ids[0]]
            assert (await client.post('/api/pins/clear', headers=key, json={**payload,'max_id':ids[2]})).status_code == 409
            outsider = await client.post('/api/pins/clear', headers={**x,'Idempotency-Key':'outsider-key-123456'}, json={'scope':'dm','peer_id':98302,'max_id':ids[2]})
            assert outsider.status_code == 200 and outsider.json()['count'] == 0
            assert (await client.get('/api/pins', headers=a, params={'scope':'dm','peer_id':98302})).json()['count'] == 2
            group = await client.post('/api/groups', headers=a, json={'title':'clear pins group'})
            gid = group.json()['id']
            assert (await client.post(f'/api/groups/{gid}/members', headers=a, json={'telegram_id':98302})).status_code == 201
            msg = await client.post(f'/api/groups/{gid}/messages', headers=b, json={'body':'group pin'})
            gm = msg.json()['id']
            assert (await client.post('/api/pins', headers=a, json={'scope':'group','peer_id':gid,'message_id':gm})).status_code == 200
            gp = {'scope':'group','peer_id':gid,'max_id':gm}
            assert (await client.post('/api/pins/clear', headers={**b,'Idempotency-Key':'clear-group-pin-123'}, json=gp)).status_code == 403
            assert (await client.post('/api/pins/clear', headers={**a,'Idempotency-Key':'clear-group-pin-123'}, json=gp)).json()['count'] == 1
            assert (await client.get('/api/pins/capabilities', headers=a)).json()['one_side'] is True
    run(scenario())


def test_personal_pins_are_not_disclosed_or_cleared_by_peer(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98401, 'personal-owner'), (98402, 'personal-peer')):
        add_account(api_env, uid, f'personal_pin_{uid}')
        add_session(path, uid, token)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization':'Bearer personal-owner'}
            b = {'Authorization':'Bearer personal-peer'}
            m = await client.post('/api/messages', headers=a, json={'recipient_id':98402,'body':'private pin'})
            mid = m.json()['id']
            pa = {'scope':'dm','peer_id':98402,'message_id':mid}
            pb = {'scope':'dm','peer_id':98401,'message_id':mid}
            cursor = (await client.get('/api/events', headers=b)).json()['latest_id']
            assert (await client.post('/api/pins', headers=a, json={**pa,'one_side':True})).status_code == 200
            assert (await client.delete('/api/pins', headers=a, params=pa)).json()['status'] == 'unpinned'
            assert (await client.get(f'/api/events?after_id={cursor}', headers=b)).json()['events'] == []
            assert (await client.post('/api/pins', headers=b, json={**pb,'one_side':True})).status_code == 200
            assert (await client.post('/api/pins', headers=a, json=pa)).status_code == 200
            assert (await client.delete('/api/pins', headers=a, params=pa)).status_code == 200
            listed = await client.get('/api/pins', headers=b, params={'scope':'dm','peer_id':98401})
            assert listed.json()['count'] == 1
            assert (await client.get('/api/pins', headers=a, params={'scope':'dm','peer_id':98402})).json()['count'] == 0
            assert (await client.post('/api/pins', headers=a, json={**pa,'one_side':True})).status_code == 200
            cursor = (await client.get('/api/events', headers=b)).json()['latest_id']
            clear = await client.post('/api/pins/clear', headers={**a,'Idempotency-Key':'private-clear-test-123'}, json={'scope':'dm','peer_id':98402,'max_id':mid})
            assert clear.status_code == 200 and clear.json()['count'] == 1
            assert (await client.get(f'/api/events?after_id={cursor}', headers=b)).json()['events'] == []
            assert (await client.get('/api/pins', headers=b, params={'scope':'dm','peer_id':98401})).json()['count'] == 1
    run(scenario())


def test_pin_notifications_only_for_requested_shared_changes(api_env, monkeypatch) -> None:
    path, _, _, app = api_env
    for uid, token in ((98501, 'pin-notify-a'), (98502, 'pin-notify-b')):
        add_account(api_env, uid, f'pin_notify_{uid}')
        add_session(path, uid, token)
    calls = []
    def unavailable_firebase():
        calls.append('attempted')
        return None
    monkeypatch.setattr(messenger_api, '_firebase_service_account', unavailable_firebase)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization':'Bearer pin-notify-a'}
            sent = await client.post('/api/messages', headers=a, json={'recipient_id':98502,'body':'message','silent':True})
            mid = sent.json()['id']
            p = {'scope':'dm','peer_id':98502,'message_id':mid}
            calls.clear()
            assert (await client.post('/api/pins/v2', headers=a, json={**p,'one_side':True,'notify':True})).status_code == 200
            assert calls == []
            assert (await client.post('/api/pins/v2', headers=a, json={**p,'notify':True})).status_code == 200
            assert calls == ['attempted']
            assert (await client.post('/api/pins/v2', headers=a, json={**p,'notify':True})).status_code == 200
            assert calls == ['attempted']
            assert (await client.delete('/api/pins/v2', headers=a, params=p)).status_code == 200
            assert (await client.post('/api/pins/v2', headers=a, json={**p,'notify':False})).status_code == 200
            assert calls == ['attempted']
    run(scenario())


def test_pin_overrides_survive_storage_reinitialization(api_env) -> None:
    path, _, _, app = api_env
    add_account(api_env, 98601, 'pin_migration_a')
    add_account(api_env, 98602, 'pin_migration_b')
    add_session(path, 98601, 'pin-migration-session')
    async def create() -> int:
        async with await client_for(app) as client:
            h = {'Authorization':'Bearer pin-migration-session'}
            sent = await client.post('/api/messages', headers=h, json={'recipient_id':98602,'body':'migrate pin'})
            mid = sent.json()['id']
            assert (await client.post('/api/pins/v2', headers=h, json={'scope':'dm','peer_id':98602,'message_id':mid,'one_side':True})).status_code == 200
            return mid
    mid = run(create())
    run(init_messenger_storage(path))
    run(init_messenger_storage(path))
    with db_split.sqlite_connect(path) as db:
        assert tuple(db.execute('SELECT message_id,user_telegram_id,is_pinned FROM dm_pin_overrides').fetchone()) == (mid,98601,1)
        assert db.execute("SELECT count(*) FROM messenger.sqlite_master WHERE name='dm_pin_overrides'").fetchone()[0] == 1


def test_pin_clear_snapshot_protects_concurrent_changes_and_private_pins(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98701, 'snapshot-owner'), (98702, 'snapshot-peer')):
        add_account(api_env, uid, f'snapshot_pin_{uid}')
        add_session(path, uid, token)

    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization': 'Bearer snapshot-owner'}
            b = {'Authorization': 'Bearer snapshot-peer'}
            ids = []
            for body in ('unchanged', 'repinned', 'private peer', 'new private'):
                r = await client.post('/api/messages', headers=a, json={'recipient_id': 98702, 'body': body})
                assert r.status_code == 201
                ids.append(r.json()['id'])
            def args(mid, peer=98702):
                return {'scope': 'dm', 'peer_id': peer, 'message_id': mid}
            for mid in ids[:3]:
                assert (await client.post('/api/pins/v2', headers=a, json=args(mid))).status_code == 200
            page = (await client.get('/api/pins/v2', headers=a, params={
                'scope': 'dm', 'peer_id': 98702, 'order_by_id': True, 'limit': 1})).json()
            snapshot = page['snapshot_event_id']
            assert (await client.delete('/api/pins/v2', headers=b, params=args(ids[1], 98701))).status_code == 200
            assert (await client.post('/api/pins/v2', headers=b, json=args(ids[1], 98701))).status_code == 200
            # The peer's private change must not influence or leak through this clear.
            assert (await client.delete('/api/pins/v2', headers=b, params={**args(ids[2], 98701), 'one_side': True})).status_code == 200
            assert (await client.post('/api/pins/v2', headers=a, json={**args(ids[3]), 'one_side': True})).status_code == 200
            payload = {'scope': 'dm', 'peer_id': 98702, 'max_id': ids[3], 'snapshot_event_id': snapshot}
            h = {**a, 'Idempotency-Key': 'snapshot-clear-123456'}
            assert (await client.post('/api/pins/clear/v2', headers=h, json={k:v for k,v in payload.items() if k != 'snapshot_event_id'})).status_code == 400
            assert (await client.post('/api/pins/clear', headers=h, json=payload)).status_code == 400
            assert (await client.post('/api/pins/clear/v2', headers=h, json={**payload, 'snapshot_event_id': True})).status_code == 400
            assert (await client.post('/api/pins/clear/v2', headers=h, json={**payload, 'snapshot_event_id': 2**63-1})).status_code == 400
            result = await client.post('/api/pins/clear/v2', headers=h, json=payload)
            assert result.status_code == 200 and result.json()['count'] == 2
            listed = (await client.get('/api/pins/v2', headers=a, params={'scope':'dm','peer_id':98702, 'order_by_id':True})).json()
            assert [p['message_id'] for p in listed['pinned_messages']] == [ids[3], ids[1]]
            assert (await client.post('/api/pins/clear/v2', headers=h, json=payload)).json() == result.json()
            assert (await client.post('/api/pins/clear/v2', headers=h, json={**payload, 'max_id':ids[1]})).status_code == 409
            group = await client.post('/api/groups', headers=a, json={'title':'snapshot pins group'})
            gid = group.json()['id']
            assert (await client.post(f'/api/groups/{gid}/members', headers=a, json={'telegram_id':98702})).status_code == 201
            gm = (await client.post(f'/api/groups/{gid}/messages', headers=b, json={'body':'group pin'})).json()['id']
            gp = {'scope':'group', 'peer_id':gid, 'message_id':gm}
            assert (await client.post('/api/pins/v2', headers=a, json=gp)).status_code == 200
            watermark = (await client.get('/api/pins/v2', headers=a, params={'scope':'group','peer_id':gid})).json()['snapshot_event_id']
            assert (await client.delete('/api/pins/v2', headers=a, params=gp)).status_code == 200
            assert (await client.post('/api/pins/v2', headers=a, json=gp)).status_code == 200
            payload = {'scope':'group', 'peer_id':gid, 'max_id':gm, 'snapshot_event_id':watermark}
            assert (await client.post('/api/pins/clear/v2', headers={**b, 'Idempotency-Key':'snapshot-member-123'}, json=payload)).status_code == 403
            cleared = await client.post('/api/pins/clear/v2', headers={**a, 'Idempotency-Key':'snapshot-group-123'}, json=payload)
            assert cleared.status_code == 200 and cleared.json()['count'] == 0
            assert (await client.get('/api/pins/v2', headers=a, params={'scope':'group','peer_id':gid})).json()['total_count'] == 1
            channel = await client.post('/api/channels', headers=a, json={'title':'snapshot channel', 'username':'snapshot_channel'})
            assert channel.status_code == 201
            cid = channel.json()['id']
            post = await client.post(f'/api/channels/{cid}/messages', headers=a, json={'body':'channel pin'})
            assert post.status_code == 201
            cp = {'scope':'channel', 'peer_id':cid, 'message_id':post.json()['id']}
            assert (await client.post('/api/pins/v2', headers=a, json=cp)).status_code == 200
            watermark = (await client.get('/api/pins/v2', headers=a, params={'scope':'channel','peer_id':cid})).json()['snapshot_event_id']
            assert (await client.delete('/api/pins/v2', headers=a, params=cp)).status_code == 200
            assert (await client.post('/api/pins/v2', headers=a, json=cp)).status_code == 200
            payload = {'scope':'channel', 'peer_id':cid, 'max_id':cp['message_id'], 'snapshot_event_id':watermark}
            assert (await client.post('/api/pins/clear/v2', headers={**b,'Idempotency-Key':'snapshot-channel-member'}, json=payload)).status_code == 403
            cleared = await client.post('/api/pins/clear/v2', headers={**a,'Idempotency-Key':'snapshot-channel-owner'}, json=payload)
            assert cleared.status_code == 200 and cleared.json()['count'] == 0
            assert (await client.get('/api/pins/v2', headers=a, params={'scope':'channel','peer_id':cid})).json()['total_count'] == 1
    run(scenario())


def test_batched_history_ids_are_bounded_scoped_and_match_history(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98801, 'batch-owner'), (98802, 'batch-peer'), (98803, 'batch-outsider')):
        add_account(api_env, uid, f'batch_history_{uid}')
        add_session(path, uid, token)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization':'Bearer batch-owner'}
            b = {'Authorization':'Bearer batch-peer'}
            x = {'Authorization':'Bearer batch-outsider'}
            sent = []
            for text in ('old', 'hidden', 'new'):
                r = await client.post('/api/messages', headers=a, json={'recipient_id':98802, 'body':text})
                assert r.status_code == 201
                sent.append(r.json()['id'])
            # Same history objects, including metadata and reactions, in normal chronological order.
            assert (await client.put(f'/api/messages/{sent[0]}/reactions', headers=a, json={'peer_id':98802, 'reactions':['👍']})).status_code == 200
            history = (await client.get('/api/messages', headers=a, params={'with':98802})).json()['messages']
            batch = await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':f'{sent[2]},{sent[0]}'})
            assert batch.status_code == 200
            assert batch.json()['messages'] == [m for m in history if m['id'] in (sent[0], sent[2])]
            assert (await client.delete(f'/api/messages/{sent[1]}?for=me', headers=a)).status_code == 200
            visible = (await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':','.join(map(str,sent))})).json()['messages']
            assert [m['id'] for m in visible] == [sent[0], sent[2]]
            assert (await client.get('/api/messages', headers=x, params={'with':98802, 'message_ids':str(sent[0])})).json()['messages'] == []
            for value in ('', '0', '-1', '1,1', '1,,2', '1, 2', str(2**63), ','.join(map(str, range(1,102)))):
                assert (await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':value})).status_code == 400
            for extra in ({'after_id':1}, {'before_id':1}, {'wait_seconds':1}):
                assert (await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':'1', **extra})).status_code == 400
            # Old IDs outside the most recent 100 messages remain retrievable.
            with db_split.sqlite_connect(path) as db:
                for i in range(105):
                    db.execute('INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(98801,98802,?,?)', (f'bulk {i}', 10000+i))
            assert (await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':str(sent[0])})).json()['messages'][0]['id'] == sent[0]
            with db_split.sqlite_connect(path) as db:
                last_ids = [row[0] for row in db.execute('SELECT id FROM messages WHERE sender_telegram_id=98801 AND recipient_telegram_id=98802 ORDER BY id DESC LIMIT 100')]
            selected = await client.get('/api/messages', headers=a, params={'with':98802, 'message_ids':','.join(map(str,last_ids))})
            assert selected.status_code == 200 and [m['id'] for m in selected.json()['messages']] == sorted(last_ids)
            group = await client.post('/api/groups', headers=a, json={'title':'Batch History Group'})
            assert group.status_code == 201
            gid = group.json()['id']
            gm = []
            for text in ('group a','group b'):
                r = await client.post(f'/api/groups/{gid}/messages', headers=a, json={'body':text})
                assert r.status_code == 201
                gm.append(r.json()['id'])
            url = f'/api/groups/{gid}/messages'
            expected = (await client.get(url, headers=a)).json()['messages']
            got = await client.get(url, headers=a, params={'message_ids':f'{gm[1]},{gm[0]}', 'limit':1})
            assert got.status_code == 200 and got.json()['messages'] == expected
            assert (await client.get(url, headers=x, params={'message_ids':str(gm[0])})).status_code == 403
            assert (await client.get(url, headers=a, params={'message_ids':'1,1'})).status_code == 400
            channel = await client.post('/api/channels', headers=a, json={'title':'Batch History Channel', 'username':'batch_history_channel', 'is_public':False})
            assert channel.status_code == 201
            cid = channel.json()['id']
            cm = []
            for text in ('channel a','channel b'):
                r = await client.post(f'/api/channels/{cid}/messages', headers=a, json={'body':text})
                assert r.status_code == 201
                cm.append(r.json()['id'])
            url = f'/api/channels/{cid}/messages'
            expected = (await client.get(url, headers=a)).json()['messages']
            got = await client.get(url, headers=a, params={'message_ids':f'{cm[1]},{cm[0]}', 'limit':1})
            assert got.status_code == 200 and got.json()['messages'] == expected
            assert (await client.get(url, headers=x, params={'message_ids':str(cm[0])})).status_code == 403
            assert (await client.get(url, headers=a, params={'message_ids':'1,1'})).status_code == 400
            assert (await client.get('/api/pins/capabilities', headers=a)).json()['batch_message_ids'] is True
    run(scenario())


def test_audio_files_retain_bytes_metadata_and_access_in_all_chat_types(api_env) -> None:
    path, _, _, app = api_env
    for uid, token in ((98901, 'audio-owner'), (98902, 'audio-peer'), (98903, 'audio-outsider')):
        add_account(api_env, uid, f'audio_file_{uid}')
        add_session(path, uid, token)
    async def scenario() -> None:
        async with await client_for(app) as client:
            a = {'Authorization': 'Bearer audio-owner'}
            b = {'Authorization': 'Bearer audio-peer'}
            x = {'Authorization': 'Bearer audio-outsider'}
            group = (await client.post('/api/groups', headers=a, json={'title': 'Audio group'})).json()['id']
            channel = (await client.post('/api/channels', headers=a, json={'title': 'Audio channel', 'is_public': False})).json()['id']
            payloads = [
                ('track.mp3', b'ID3\x04\0\0\0\0\0\0\xff\xfb\x90\x00'),
                ('track.m4a', b'\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00'),
                ('track.opus', b'OggS' + b'\0' * 32),
                ('track.ogg', b'OggS' + b'\0' * 32),
                ('track.flac', b'fLaC' + b'\0' * 32),
                ('track.wav', b'RIFF\x08\x00\x00\x00WAVE' + b'\0' * 8),
            ]
            metadata = {'duration': 123.5, 'title': 'Ночная песня', 'performer': 'Исполнитель'}
            encoded = base64.b64encode(json.dumps(metadata, ensure_ascii=False).encode('utf-8')).decode('ascii')
            invalid = await client.post('/api/media/documents', headers={**a, 'Content-Type':'application/octet-stream',
                'X-Filename':'broken.mp3', 'X-Media-Kind':'audio'}, content=b'not an mp3')
            assert invalid.status_code == 415
            empty = await client.post('/api/media/documents', headers={**a, 'Content-Type':'application/octet-stream',
                'X-Filename':'empty.mp3', 'X-Media-Kind':'audio'}, content=b'')
            assert empty.status_code == 400
            oversized = await client.post('/api/media/documents', headers={**a, 'Content-Type':'application/octet-stream',
                'X-Filename':'large.mp3', 'X-Media-Kind':'audio', 'Content-Length':str(25 * 1024 * 1024 + 1)}, content=b'ID3')
            assert oversized.status_code == 413
            for filename, data in payloads:
                uploaded = await client.post('/api/media/documents', headers={**a, 'Content-Type':'application/octet-stream',
                    'X-Filename': filename, 'X-Media-Kind': 'audio', 'X-Media-Metadata': encoded}, content=data)
                assert uploaded.status_code == 201, uploaded.text
                media = uploaded.json()
                assert media['media_kind'] == 'audio' and json.loads(media['media_metadata']) == metadata
                assert (await client.get(f"/api/media/{media['id']}", headers=x)).status_code in (403, 404)
                message = await client.post('/api/messages', headers=a, json={'recipient_id':98902, 'media_id':media['id']})
                assert message.status_code == 201
                fetched = await client.get(f"/api/media/{media['id']}", headers=b)
                assert fetched.status_code == 200 and fetched.content == data
                mid = message.json()['id']
                history = (await client.get('/api/messages', headers=b, params={'with':98901, 'message_ids':str(mid)})).json()['messages'][0]
                assert history['media_kind'] == 'audio' and history['media_name'] == filename
                assert json.loads(history['media_metadata']) == metadata
                for scope, peer in (('group',group), ('channel',channel)):
                    sent = await client.post(f'/api/{scope}s/{peer}/messages', headers=a, json={'media_id':media['id']})
                    assert sent.status_code == 201, sent.text
                    messages = (await client.get(f'/api/{scope}s/{peer}/messages', headers=a, params={'message_ids':str(sent.json()['id'])})).json()['messages']
                    assert messages[0]['media_kind'] == 'audio' and json.loads(messages[0]['media_metadata']) == metadata
                forwarded = await client.post('/api/forward', headers=b, json={'source_scope':'dm', 'source_peer_id':98901,
                    'target_scope':'dm', 'target_peer_id':98902, 'message_ids':[mid]})
                assert forwarded.status_code == 201, forwarded.text
                copied = (await client.get('/api/messages', headers=b, params={'with':98902,'message_ids':str(forwarded.json()['messages'][0]['id'])})).json()['messages'][0]
                assert copied['media_kind'] == 'audio' and json.loads(copied['media_metadata']) == metadata
    run(scenario())


def test_voice_send_history_download_and_forward(api_env) -> None:
    path, _, _, app = api_env
    for uid in (98801, 98802, 98803):
        add_account(api_env, uid, f'voice_scope_{uid}')
        add_session(path, uid, f'voice-scope-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer voice-scope-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(98801), json={'title': 'Voice group'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(98801), json={'telegram_id': 98802})).status_code == 201
            channel = (await client.post('/api/channels', headers=h(98801), json={'title': 'Voice channel', 'is_public': False})).json()['id']
            data = b'OggS' + b'\0' * 32
            metadata = {'duration': 7.25, 'waveform': base64.b64encode(bytes(range(100))).decode()}
            encoded = base64.b64encode(json.dumps(metadata).encode()).decode()
            headers = {**h(98801), 'Content-Type':'application/octet-stream', 'X-Filename':'recording.ogg',
                       'X-Media-Kind':'voice', 'X-Media-Metadata':encoded}
            upload = await client.post('/api/media/documents', headers=headers, content=data)
            assert upload.status_code == 201, upload.text
            media = upload.json()
            assert media['media_kind'] == 'voice' and json.loads(media['media_metadata']) == metadata
            assert (await client.get(f"/api/media/{media['id']}", headers=h(98803))).status_code in (403, 404)
            dm = await client.post('/api/messages', headers=h(98801), json={'recipient_id':98802,'media_id':media['id']})
            assert dm.status_code == 201, dm.text
            mid = dm.json()['id']
            history = (await client.get('/api/messages', headers=h(98802), params={'with':98801, 'message_ids':str(mid)})).json()['messages'][0]
            assert history['media_kind'] == 'voice' and json.loads(history['media_metadata']) == metadata
            fetched = await client.get(f"/api/media/{media['id']}", headers=h(98802))
            assert fetched.status_code == 200 and fetched.content == data
            for scope, peer in [('group',group), ('channel',channel), ('dm',98801)]:
                forward = await client.post('/api/forward', headers=h(98801), json={'source_scope':'dm','source_peer_id':98802,
                    'target_scope':scope,'target_peer_id':peer,'message_ids':[mid]})
                assert forward.status_code == 201, forward.text
                item = forward.json()['messages'][0]
                assert item['media_kind'] == 'voice' and json.loads(item['media_metadata']) == metadata
                if scope == 'group':
                    fetched = await client.get(f"/api/media/{item['media_id']}", headers=h(98802))
                    assert fetched.status_code == 200 and fetched.content == data
                if scope in ('group','channel'):
                    result = await client.get(f'/api/{scope}s/{peer}/messages', headers=h(98801), params={'message_ids':str(item['id'])})
                    assert result.status_code == 200 and result.json()['messages'][0]['media_kind'] == 'voice'
                    assert (await client.get(f'/api/{scope}s/{peer}/messages', headers=h(98803))).status_code in (403,404)
            malformed = base64.b64encode(json.dumps({'duration':7, 'waveform':base64.b64encode(b'x'*769).decode()}).encode()).decode()
            assert (await client.post('/api/media/documents', headers={**headers, 'X-Media-Metadata':malformed}, content=data)).status_code == 400
            assert (await client.post('/api/media/documents', headers=headers, content=b'invalid')).status_code == 415
    run(scenario())


def test_video_note_send_all_scopes_and_forward_preserves_metadata(api_env) -> None:
    path, _, _, app = api_env
    for uid in (98701, 98702, 98703):
        add_account(api_env, uid, f'video_note_scope_{uid}')
        add_session(path, uid, f'video-note-scope-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer video-note-scope-{uid}'}
        async with await client_for(app) as client:
            group = (await client.post('/api/groups', headers=h(98701), json={'title':'Video note group'})).json()['id']
            assert (await client.post(f'/api/groups/{group}/members', headers=h(98701), json={'telegram_id':98702})).status_code == 201
            channel = (await client.post('/api/channels', headers=h(98701), json={'title':'Video note channel', 'is_public':False})).json()['id']
            data = b'\x00\x00\x00\x18ftypisom' + b'\0' * 32
            meta = {'duration': 8.75, 'width': 360, 'height': 360}
            headers = {**h(98701), 'Content-Type':'application/octet-stream', 'X-Filename':'round.mp4', 'X-Media-Kind':'video_note',
                       'X-Media-Metadata': base64.b64encode(json.dumps(meta).encode()).decode()}
            upload = await client.post('/api/media/documents', headers=headers, content=data)
            assert upload.status_code == 201, upload.text
            media = upload.json()
            assert media['media_kind'] == 'video_note' and json.loads(media['media_metadata']) == meta
            assert (await client.get(media['url'], headers=h(98703))).status_code in (403,404)
            dm = await client.post('/api/messages', headers=h(98701), json={'recipient_id':98702,'media_id':media['id']})
            saved = await client.post('/api/messages', headers=h(98701), json={'recipient_id':98701,'media_id':media['id']})
            assert dm.status_code == saved.status_code == 201
            receiver_history = await client.get('/api/messages', headers=h(98702), params={'with':98701,'message_ids':str(dm.json()['id'])})
            item = receiver_history.json()['messages'][0]
            assert item['media_kind'] == 'video_note' and json.loads(item['media_metadata']) == meta
            downloaded = await client.get(media['url'], headers=h(98702))
            assert downloaded.status_code == 200 and downloaded.content == data
            for scope, peer in [('group',group),('channel',channel)]:
                sent = await client.post(f'/api/{scope}s/{peer}/messages', headers=h(98701), json={'media_id':media['id']})
                assert sent.status_code == 201, sent.text
                response = await client.get(f'/api/{scope}s/{peer}/messages', headers=h(98701), params={'message_ids':str(sent.json()['id'])})
                note = response.json()['messages'][0]
                assert note['media_kind'] == 'video_note' and json.loads(note['media_metadata']) == meta
                assert (await client.get(f'/api/{scope}s/{peer}/messages', headers=h(98703))).status_code in (403,404)
                forwarded = await client.post('/api/forward', headers=h(98701), json={'source_scope':scope,'source_peer_id':peer,
                    'target_scope':'dm','target_peer_id':98702,'message_ids':[note['id']]})
                assert forwarded.status_code == 201, forwarded.text
                copy = forwarded.json()['messages'][0]
                assert copy['media_kind'] == 'video_note' and json.loads(copy['media_metadata']) == meta
                fetched = await client.get(f"/api/media/{copy['media_id']}", headers=h(98702))
                assert fetched.status_code == 200 and fetched.content == data
            invalid = await client.post('/api/media/documents', headers=headers, content=b'invalid mp4')
            assert invalid.status_code == 415
            invalid_meta = base64.b64encode(json.dumps({'width':8193, 'height':360}).encode()).decode()
            assert (await client.post('/api/media/documents', headers={**headers,'X-Media-Metadata':invalid_meta}, content=data)).status_code == 400
            oversized = await client.post('/api/media/documents', headers={**headers,'Content-Length':str(25*1024*1024+1)}, content=data)
            assert oversized.status_code == 413
    run(scenario())


def test_live_location_stop_block_and_expiry_redact_and_do_not_resume(api_env) -> None:
    path, _, _, app = api_env
    for uid in (98601, 98602, 98603):
        add_account(api_env, uid, f'live_privacy_{uid}')
        add_session(path, uid, f'live-privacy-{uid}')
    async def scenario():
        h = lambda uid: {'Authorization': f'Bearer live-privacy-{uid}'}
        async with await client_for(app) as client:
            async def start(sender, recipient, lat=52.1):
                result = await client.post('/api/messages/live-location', headers=h(sender),
                    json={'recipient_id':recipient,'latitude':lat,'longitude':4.3,'accuracy_m':8,'duration_seconds':900})
                assert result.status_code == 201, result.text
                return result.json()['id']
            async def assert_redacted(live_id):
                with db_split.sqlite_connect(path) as db:
                    row = db.execute('SELECT latitude,longitude,accuracy_m,stopped_at FROM live_locations WHERE id=?', (live_id,)).fetchone()
                    assert row[0:3] == (0,0,None) and row[3] is not None
            first = await start(98601,98602)
            stopped = await client.delete(f'/api/messages/live-location/{first}', headers=h(98601))
            assert stopped.status_code == 200
            assert (await client.delete(f'/api/messages/live-location/{first}', headers=h(98602))).json() == stopped.json()
            assert (await client.delete(f'/api/messages/live-location/{first}', headers=h(98603))).status_code == 404
            await assert_redacted(first)
            update = {'recipient_id':98602,'live_location_id':first,'latitude':53,'longitude':4}
            assert (await client.post('/api/messages/live-location', headers=h(98601), json=update)).status_code == 404

            a = await start(98601,98602)
            b = await start(98602,98601, lat=52.2)
            block = await client.post('/api/blocks', headers=h(98602), json={'user_id':98601})
            assert block.status_code == 201
            await assert_redacted(a); await assert_redacted(b)
            assert (await client.get('/api/messages/live-location?with=98601', headers=h(98602))).json()['count'] == 0
            assert (await client.delete('/api/blocks/98601', headers=h(98602))).status_code == 200
            assert (await client.get('/api/messages/live-location?with=98602', headers=h(98601))).json()['count'] == 0
            assert (await client.post('/api/messages/live-location', headers=h(98601), json={**update,'live_location_id':a})).status_code == 404
            fresh = await start(98601,98602)
            assert fresh not in (a,b)
            # A concurrently submitted update cannot resurrect a blocked stream.
            changed, blocked = await asyncio.gather(
                client.post('/api/messages/live-location', headers=h(98601), json={**update,'live_location_id':fresh}),
                client.post('/api/blocks', headers=h(98601), json={'user_id':98602}))
            assert changed.status_code in (201,403,404) and blocked.status_code == 201
            await assert_redacted(fresh)
            assert (await client.delete('/api/blocks/98602', headers=h(98601))).status_code == 200
            assert (await client.get('/api/messages/live-location?with=98602', headers=h(98601))).json()['count'] == 0
            for invalid in ({'accuracy_m':True}, {'duration_seconds':True}, {'duration_seconds':900.5}, {'recipient_id':98602.2}, {'recipient_id':True}, {'recipient_id':10**30}, {'latitude':float('inf')}):
                payload={'recipient_id':98602,'latitude':52,'longitude':4,'duration_seconds':900, **invalid}
                # httpx deliberately refuses to serialize infinity; send JSON raw for that case.
                if invalid.get('latitude') == float('inf'):
                    response = await client.post('/api/messages/live-location', headers={**h(98601),'Content-Type':'application/json'},
                        content='{"recipient_id":98602,"latitude":1e10000,"longitude":4,"duration_seconds":900}')
                else:
                    response = await client.post('/api/messages/live-location', headers=h(98601), json=payload)
                assert response.status_code == 400, response.text
            expired = await start(98601,98602)
            now = int(time.time())
            with db_split.sqlite_connect(path) as db:
                db.execute('UPDATE live_locations SET started_at=?,expires_at=? WHERE id=?', (now-1000,now-1,expired))
                # Legacy stopped records also need their old precise coordinates removed.
                db.execute('UPDATE live_locations SET latitude=52.2,longitude=4.1,accuracy_m=5 WHERE id=?', (first,))
                db.commit()
            assert (await client.get('/api/messages/live-location?with=98602', headers=h(98601))).json()['count'] == 0
            async with messenger_api.aiosqlite.connect(path) as db:
                assert await messenger_api._expire_live_locations(db, now, 1) == 1
                await db.commit()
                assert await messenger_api._expire_live_locations(db, now, 1) == 1
                await db.commit()
            await assert_redacted(first)
            await assert_redacted(expired)
            assert (await client.delete(f'/api/messages/live-location/{expired}', headers=h(98601))).status_code == 200
    run(scenario())


def test_live_location_block_check_is_part_of_the_read_snapshot(api_env) -> None:
    path, _, _, app = api_env
    for uid in (98501,98502):
        add_account(api_env,uid,f'live_snapshot_{uid}')
        add_session(path,uid,f'live-snapshot-{uid}')
    async def scenario():
        async with await client_for(app) as client:
            h = lambda uid: {'Authorization':f'Bearer live-snapshot-{uid}'}
            response = await client.post('/api/messages/live-location', headers=h(98501), json={
                'recipient_id':98502,'latitude':52,'longitude':4,'duration_seconds':900})
            assert response.status_code == 201
            # Simulate a pre-existing block from outside this API; the read must never expose a fix.
            with db_split.sqlite_connect(path) as db:
                db.execute('INSERT INTO blocked_users(owner_telegram_id,blocked_telegram_id,created_at) VALUES(?,?,?)', (98502,98501,int(time.time())))
                db.commit()
            assert (await client.get('/api/messages/live-location?with=98501',headers=h(98502))).json() == {'locations':[], 'count':0}
    run(scenario())

def test_edit_message_can_remove_single_attachment_but_not_album_member(api_env) -> None:
    path, _store, _bot, app = api_env
    for uid in (98701, 98702, 98703):
        add_account(api_env, uid, f"remove_media_{uid}")
        add_session(path, uid, f"remove-media-{uid}")

    image = BytesIO()
    Image.new("RGB", (5, 4), (30, 90, 150)).save(image, format="PNG")
    image_bytes = image.getvalue()

    async def scenario() -> None:
        async with await client_for(app) as client:
            h = lambda uid: {"Authorization": f"Bearer remove-media-{uid}"}
            uploaded = await client.post(
                "/api/media/documents",
                headers={**h(98701), "Content-Type": "text/plain", "X-Filename": "attachment.txt"},
                content=b"attachment payload",
            )
            assert uploaded.status_code == 201, uploaded.text
            sent = await client.post("/api/messages", headers=h(98701), json={
                "recipient_id": 98702, "body": "Keep this caption", "media_id": uploaded.json()["id"],
            })
            assert sent.status_code == 201, sent.text
            message_id = sent.json()["id"]

            removed = await client.put(
                f"/api/messages/{message_id}/media/v2",
                headers=h(98701),
                json={"remove_media": True},
            )
            assert removed.status_code == 200, removed.text
            assert removed.json()["media_removed"] is True
            history = await client.get("/api/messages?with=98701", headers=h(98702))
            assert history.status_code == 200, history.text
            row = next(item for item in history.json()["messages"] if item["id"] == message_id)
            assert row["media_id"] is None
            assert row["body"] == "Keep this caption"

            # A recipient may not edit the sender's attachment.
            second_upload = await client.post(
                "/api/media/documents",
                headers={**h(98701), "Content-Type": "text/plain", "X-Filename": "second.txt"},
                content=b"second attachment",
            )
            assert second_upload.status_code == 201, second_upload.text
            second = await client.post("/api/messages", headers=h(98701), json={
                "recipient_id": 98702, "body": "Protected attachment", "media_id": second_upload.json()["id"],
            })
            assert second.status_code == 201, second.text
            denied = await client.put(
                f"/api/messages/{second.json()['id']}/media/v2",
                headers=h(98702),
                json={"remove_media": True},
            )
            assert denied.status_code == 403, denied.text

            # An album is one logical message group; removing one member would corrupt it.
            album_ids = []
            for index in range(3):
                upload = await client.post(
                    "/api/media/images",
                    headers={**h(98701), "Content-Type": "image/png"},
                    content=image_bytes,
                )
                assert upload.status_code == 201, upload.text
                album_ids.append(upload.json()["id"])
            album = await client.post("/api/messages/album", headers={
                **h(98701), "Idempotency-Key": "remove-media-album-0001",
            }, json={"recipient_id": 98702, "media_ids": album_ids, "body": "Album caption"})
            assert album.status_code == 201, album.text
            original_album = album.json()["messages"]
            album_id = album.json()["album_id"]
            member_id = original_album[0]["id"]
            album_remove = await client.put(
                f"/api/messages/{member_id}/media/v2",
                headers=h(98701),
                json={"remove_media": True},
            )
            assert album_remove.status_code == 200, album_remove.text
            assert album_remove.json()["media_removed"] is True
            album_history = (await client.get("/api/messages?with=98701", headers=h(98702))).json()["messages"]
            detached = next(item for item in album_history if item["id"] == member_id)
            assert detached["media_id"] is None
            assert detached["body"] == "Album caption"
            survivors = [item for item in album_history if item["id"] in {row["id"] for row in original_album[1:]}]
            assert len(survivors) == 2
            assert all(item["media_album_id"] == album_id and item["media_album_count"] == 2 for item in survivors)
            assert sorted(item["media_album_index"] for item in survivors) == [0, 1]

    run(scenario())



def test_media_spoiler_and_video_cover_metadata_access(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 99101, "media_cover_owner")
    add_account(api_env, 99102, "media_cover_receiver")
    add_account(api_env, 99103, "media_cover_outsider")
    add_session(path, 99101, "media-cover-owner-session")
    add_session(path, 99102, "media-cover-receiver-session")
    add_session(path, 99103, "media-cover-outsider-session")

    def encoded(value: dict) -> str:
        return base64.b64encode(json.dumps(value).encode("utf-8")).decode("ascii")

    async def scenario() -> None:
        headers = lambda token: {"Authorization": f"Bearer {token}"}
        async with await client_for(app) as client:
            owner = headers("media-cover-owner-session")
            receiver = headers("media-cover-receiver-session")
            outsider = headers("media-cover-outsider-session")

            cover = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/png"},
                content=test_preview_png(),
            )
            assert cover.status_code == 201, cover.text
            cover_id = cover.json()["id"]
            assert json.loads(cover.json()["media_metadata"]) == {}

            video_metadata = {
                "duration": 8,
                "width": 1280,
                "height": 720,
                "spoiler": True,
                "video_cover_media_id": cover_id,
            }
            video_bytes = b"\x00\x00\x00\x18ftypisom" + (b"\x00" * 8)
            video = await client.post(
                "/api/media/documents",
                headers={
                    **owner,
                    "Content-Type": "video/mp4",
                    "X-Filename": "covered-video.mp4",
                    "X-Media-Kind": "video",
                    "X-Media-Metadata": encoded(video_metadata),
                },
                content=video_bytes,
            )
            assert video.status_code == 201, video.text
            video_id = video.json()["id"]
            assert json.loads(video.json()["media_metadata"]) == video_metadata

            sent = await client.post(
                "/api/messages",
                headers=owner,
                json={"recipient_id": 99102, "media_id": video_id},
            )
            assert sent.status_code == 201, sent.text
            message_id = sent.json()["id"]

            history = await client.get(
                "/api/messages",
                headers=receiver,
                params={"with": 99101, "message_ids": str(message_id)},
            )
            assert history.status_code == 200, history.text
            item = history.json()["messages"][0]
            assert item["media_id"] == video_id
            assert json.loads(item["media_metadata"]) == video_metadata

            # The recipient can fetch the separately stored cover because it is
            # linked to a visible video message in this DM.
            visible_cover = await client.get(f"/api/media/{cover_id}", headers=receiver)
            assert visible_cover.status_code == 200
            with Image.open(BytesIO(visible_cover.content)) as cover_image:
                assert cover_image.size == (16, 16)

            replacement_cover = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/png"},
                content=test_preview_png(),
            )
            assert replacement_cover.status_code == 201, replacement_cover.text
            replacement_cover_id = replacement_cover.json()["id"]
            edited_metadata = {"spoiler": False, "video_cover_media_id": replacement_cover_id}
            edited = await client.put(
                f"/api/messages/{message_id}/media/v2",
                headers=owner,
                json={"media_id": video_id, "media_metadata": edited_metadata},
            )
            assert edited.status_code == 200, edited.text
            edited_history = await client.get(
                "/api/messages",
                headers=receiver,
                params={"with": 99101, "message_ids": str(message_id)},
            )
            assert edited_history.status_code == 200, edited_history.text
            assert json.loads(edited_history.json()["messages"][0]["media_metadata"]) == {
                "video_cover_media_id": replacement_cover_id,
            }
            assert (await client.get(f"/api/media/{cover_id}", headers=receiver)).status_code == 404
            assert (await client.get(f"/api/media/{replacement_cover_id}", headers=receiver)).status_code == 200

            # The link must not make the cover public to unrelated accounts.
            hidden_from_outsider = await client.get(f"/api/media/{cover_id}", headers=outsider)
            assert hidden_from_outsider.status_code == 404

            # A receiver who hides the parent message loses access to its cover.
            hidden = await client.delete(f"/api/messages/{message_id}?for=me", headers=receiver)
            assert hidden.status_code == 200, hidden.text
            no_longer_visible = await client.get(f"/api/media/{replacement_cover_id}", headers=receiver)
            assert no_longer_visible.status_code == 404

            # An account cannot attach somebody else's uploaded image as a cover.
            other_video = await client.post(
                "/api/media/documents",
                headers={
                    **outsider,
                    "Content-Type": "video/mp4",
                    "X-Filename": "foreign-cover.mp4",
                    "X-Media-Kind": "video",
                    "X-Media-Metadata": encoded({"video_cover_media_id": cover_id}),
                },
                content=video_bytes,
            )
            assert other_video.status_code == 404

            invalid_image_spoiler = await client.post(
                "/api/media/images",
                headers={
                    **owner,
                    "Content-Type": "image/png",
                    "X-Media-Metadata": encoded({"spoiler": "true"}),
                },
                content=test_preview_png(),
            )
            assert invalid_image_spoiler.status_code == 400

    run(scenario())



def test_forwarded_video_cover_remains_scoped_to_destination_chat(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 99111, "cover_forward_sender")
    add_account(api_env, 99112, "cover_forward_recipient")
    add_account(api_env, 99113, "cover_forward_outsider")
    add_session(path, 99111, "cover-forward-sender-session")
    add_session(path, 99112, "cover-forward-recipient-session")
    add_session(path, 99113, "cover-forward-outsider-session")

    def encoded(value: dict) -> str:
        return base64.b64encode(json.dumps(value).encode("utf-8")).decode("ascii")

    async def scenario() -> None:
        headers = lambda token: {"Authorization": f"Bearer {token}"}
        sender = headers("cover-forward-sender-session")
        recipient = headers("cover-forward-recipient-session")
        outsider = headers("cover-forward-outsider-session")
        async with await client_for(app) as client:
            cover = await client.post(
                "/api/media/images",
                headers={**sender, "Content-Type": "image/png"},
                content=test_preview_png(),
            )
            assert cover.status_code == 201, cover.text
            cover_id = cover.json()["id"]
            metadata = {"spoiler": True, "video_cover_media_id": cover_id}
            video = await client.post(
                "/api/media/documents",
                headers={
                    **sender,
                    "Content-Type": "video/mp4",
                    "X-Filename": "forward-covered-video.mp4",
                    "X-Media-Kind": "video",
                    "X-Media-Metadata": encoded(metadata),
                },
                content=b"\x00\x00\x00\x18ftypisom" + (b"\x00" * 8),
            )
            assert video.status_code == 201, video.text
            sent = await client.post(
                "/api/messages",
                headers=sender,
                json={"recipient_id": 99112, "media_id": video.json()["id"]},
            )
            assert sent.status_code == 201, sent.text
            source_message_id = sent.json()["id"]

            group = await client.post(
                "/api/groups",
                headers=recipient,
                json={"title": "Forwarded video cover"},
            )
            assert group.status_code == 201, group.text
            group_id = group.json()["id"]
            forwarded = await client.post(
                "/api/forward",
                headers=recipient,
                json={
                    "source_scope": "dm",
                    "source_peer_id": 99111,
                    "target_scope": "group",
                    "target_peer_id": group_id,
                    "message_ids": [source_message_id],
                    "silent": True,
                },
            )
            assert forwarded.status_code == 201, forwarded.text
            forwarded_message = forwarded.json()["messages"][0]
            assert forwarded_message["media_id"] == video.json()["id"]
            assert json.loads(forwarded_message["media_metadata"]) == metadata

            group_history = await client.get(
                f"/api/groups/{group_id}/messages",
                headers=recipient,
            )
            assert group_history.status_code == 200, group_history.text
            group_message = group_history.json()["messages"][0]
            assert json.loads(group_message["media_metadata"]) == metadata
            visible_to_group_member = await client.get(f"/api/media/{cover_id}", headers=recipient)
            assert visible_to_group_member.status_code == 200
            assert (await client.get(f"/api/media/{cover_id}", headers=outsider)).status_code == 404

            # Forwarding does not make the standalone cover public or transfer its ownership.
            assert (await client.get(f"/api/media/{cover_id}", headers=sender)).status_code == 200
            assert (await client.get(f"/api/media/{video.json()['id']}", headers=outsider)).status_code == 404

    run(scenario())


def test_cloud_password_requires_otp_and_single_use_login_challenge(api_env):
    path, store, _, app = api_env
    number = add_account(api_env, 81001, 'alpha')

    async def scenario():
        async with await client_for(app) as client:
            async def issue(code):
                with db_split.sqlite_connect(path) as db:
                    db.execute('UPDATE numbers SET last_code_requested_at=0 WHERE number=?', (number,))
                    db.commit()
                assert await store.save_code(number, code, 300)

            code_endpoint = '/api/auth/verify-code'
            password_endpoint = '/api/auth/verify-password'
            await issue('111111')
            login = (await client.post(code_endpoint, json={'phone': number, 'code': '111111'})).json()
            auth = {'Authorization': 'Bearer ' + login['token']}
            settings = '/api/me/cloud-password'
            password = 'correct horse battery staple'
            assert (await client.get(settings, headers=auth)).json() == {'enabled': False}
            assert (await client.put(settings, headers=auth, json={'new_password': password, 'code': '111111'})).status_code == 401
            await issue('222222')
            assert (await client.put(settings, headers=auth, json={'new_password': password, 'code': '222222'})).json() == {'enabled': True}
            await issue('333333')
            data = {'phone': number, 'code': '333333'}
            challenge = (await client.post(code_endpoint, json=data)).json()
            assert challenge['status'] == 'password_required' and 'token' not in challenge
            assert (await client.post(code_endpoint, json=data)).status_code == 401
            body = {'challenge': challenge['challenge'], 'password': 'wrong password'}
            assert (await client.post(password_endpoint, json=body)).json()['detail'] == 'CLOUD_PASSWORD_INCORRECT'
            body['password'] = password
            assert (await client.post(password_endpoint, json=body)).json()['user']['id'] == 81001
            assert (await client.post(password_endpoint, json=body)).json()['detail'] == 'CLOUD_PASSWORD_CHALLENGE_INVALID'
            await issue('444444')
            assert (await client.put(settings, headers=auth, json={'new_password': None, 'code': '444444', 'current_password': password})).json() == {'enabled': False}

    run(scenario())


def test_rotate_virtual_number_keeps_account_and_retires_old_login(api_env):
    path, store, _, app = api_env
    old = add_account(api_env, 81001, 'alpha')

    async def scenario():
        async with await client_for(app) as client:
            async def code_for(number, code):
                with db_split.sqlite_connect(path) as db:
                    db.execute('UPDATE numbers SET last_code_requested_at=0 WHERE number=?', (number,))
                    db.commit()
                assert await store.save_code(number, code, 300)

            await code_for(old, '111111')
            verify = '/api/auth/verify-code'
            session = (await client.post(verify, json={'phone': old, 'code': '111111'})).json()
            auth = {'Authorization': 'Bearer ' + session['token']}
            route = '/api/me/rotate-number'
            assert (await client.post(route, headers=auth, json={'code': '111111'})).status_code == 401
            await code_for(old, '222222')
            assert (await client.get(route, headers=auth)).json() == {'phone': old, 'password_required': False}
            assert (await client.post(route, headers=auth, json={'phone': '+12000000000', 'code': '222222'})).status_code == 409
            rotated = await client.post(route, headers=auth, json={'phone': old, 'code': '222222'})
            assert rotated.status_code == 200
            user = rotated.json()['user']
            assert user['id'] == 81001 and user['username'] == 'alpha'
            new = user['phone']
            assert new != old
            assert (await client.get('/api/me', headers=auth)).json()['phone'] == new
            assert not await store.resolve_number(old)
            assert (await client.post(verify, json={'phone': old, 'code': '222222'})).status_code == 401
            await code_for(new, '333333')
            assert (await client.post(verify, json={'phone': new, 'code': '333333'})).json()['user']['id'] == 81001
            with db_split.sqlite_connect(path) as db:
                assert db.execute('SELECT 1 FROM retired_virtual_numbers WHERE number=?', (old,)).fetchone()
                assert db.execute('UPDATE numbers SET number=? WHERE number=?', (old, new)).rowcount == 0

    run(scenario())


def test_inactivity_deletion_is_opt_in_and_rechecks_activity_under_lock(api_env):
    path, store, _, app = api_env
    number = add_account(api_env, 81001, 'alpha')
    untouched = add_account(api_env, 81002, 'beta')
    add_session(path, 81001, 'inactivity-session')

    async def scenario():
        async with await client_for(app) as client:
            auth = {'Authorization': 'Bearer inactivity-session'}
            route = '/api/me/inactivity-deletion'
            assert (await client.get(route, headers=auth)).json() == {'days': 0, 'available': True}
            assert (await client.put(route, headers=auth, json={'days': 30})).status_code == 400
            assert (await client.put(route, headers=auth, json={'days': 30, 'confirm': True})).json() == {'days': 30}
            assert (await client.put(route, headers=auth, json={'days': 0})).json() == {'days': 0}
            assert not await store.delete_number(number, 81001, inactive_at=int(time.time())+730*86400)
            assert (await client.put(route, headers=auth, json={'days': 30, 'confirm': True})).status_code == 200
            now = int(time.time())
            with db_split.sqlite_connect(path) as db:
                db.execute('UPDATE account_inactivity_deletion SET enabled_at=? WHERE telegram_id=81001', (now-31*86400,))
                db.commit()
            assert not await store.delete_number(number, 81001, inactive_at=now)
            assert not await store.delete_number(untouched, 81002, inactive_at=now+730*86400)
            with db_split.sqlite_connect(path) as db:
                db.execute('UPDATE api_user_presence SET last_seen_at=? WHERE telegram_id=81001', (now-31*86400,))
                db.commit()
            for start in app.router.on_startup:
                await start()
            try:
                for _ in range(50):
                    if not await store.resolve_number(number):
                        break
                    await asyncio.sleep(.05)
                else:
                    raise AssertionError('inactive account was not removed')
                assert await store.resolve_number(untouched)
                assert (await client.get('/api/me', headers=auth)).status_code == 401
                with db_split.sqlite_connect(path) as db:
                    assert db.execute('SELECT 1 FROM retired_virtual_numbers WHERE number=?', (number,)).fetchone()
                    assert db.execute('SELECT 1 FROM accounts WHERE telegram_id=81001').fetchone() is None
            finally:
                for stop in app.router.on_shutdown:
                    await stop()

    run(scenario())


def test_secret_numbers_support_admin_creation_and_otp_login(api_env):
    _, store, _, app = api_env
    numbers = ('+111', '+999', '+0', '+333', '+666')

    async def scenario():
        async with await client_for(app) as client:
            owned = []
            for number in numbers:
                assert bot_module.normalize_admin_number(number) == number
                assert bot_module.normalize_admin_number(number[1:]) == number
                uid = await bot_module.admin_create_account(number, 0, 0)
                owned.append((number, uid))
                assert (await client.post('/api/auth/request-code', json={'phone': number})).status_code == 200
                code, _ = await store.latest_code(number)
                logged_in = (await client.post('/api/auth/verify-code', json={'phone': number, 'code': code})).json()
                assert logged_in['user']['id'] == uid and logged_in['user']['phone'] == number
                auth = {'Authorization': 'Bearer ' + logged_in['token']}
                assert (await client.get('/api/me', headers=auth)).json()['phone'] == number
            categories = bot_module.account_number_rows(owned, 'code', 'ru')
            assert [row[0].text for row in categories] == ['Секрет']
            assert [row[0].text for row in bot_module.account_number_rows(owned, 'code', 'ru', secret=True)] == list(numbers)
            assert (await client.post('/api/auth/request-code', json={'phone': '+222'})).status_code == 400
            assert bot_module.normalize_admin_number('+222') is None

            # Секретный номер с цифрами после префикса: «+0 000 0000» — это +00000000.
            suffixed = bot_module.normalize_admin_number('+0 000 0000')
            assert suffixed == '+00000000'
            uid = await bot_module.admin_create_account(suffixed, 0, 0)
            assert (await client.post('/api/auth/request-code', json={'phone': '+0 000 0000'})).status_code == 200
            code, _ = await store.latest_code(suffixed)
            logged_in = (await client.post('/api/auth/verify-code',
                                           json={'phone': suffixed, 'code': code})).json()
            assert logged_in['user']['id'] == uid and logged_in['user']['phone'] == suffixed
            auth = {'Authorization': 'Bearer ' + logged_in['token']}
            assert (await client.get('/api/me', headers=auth)).json()['phone'] == suffixed

    run(scenario())


def test_channel_and_group_avatar_can_be_set_only_by_managers(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89601, "chat_avatar_owner")
    add_account(api_env, 89602, "chat_avatar_member")
    add_session(path, 89601, "chat-avatar-owner")
    add_session(path, 89602, "chat-avatar-member")

    image_buffer = BytesIO()
    Image.new("RGB", (5, 5), (10, 20, 30)).save(image_buffer, format="PNG")
    image_bytes = image_buffer.getvalue()

    async def scenario() -> None:
        owner = {"Authorization": "Bearer chat-avatar-owner"}
        member = {"Authorization": "Bearer chat-avatar-member"}
        async with await client_for(app) as client:
            uploaded = await client.post(
                "/api/media/images",
                headers={**owner, "Content-Type": "image/png"},
                content=image_bytes,
            )
            assert uploaded.status_code == 201
            media_id = uploaded.json()["id"]

            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Avatar channel", "is_public": False})
            assert channel.status_code == 201
            chat_id = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=member,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200

            # A plain member cannot change the channel photo.
            forbidden = await client.put(f"/api/channels/{chat_id}/avatar", headers=member,
                                         json={"media_id": media_id})
            assert forbidden.status_code == 403

            assigned = await client.put(f"/api/channels/{chat_id}/avatar", headers=owner,
                                        json={"media_id": media_id})
            assert assigned.status_code == 200
            assert assigned.json()["avatar_media_id"] == media_id
            assert (await client.get(f"/api/channels/{chat_id}", headers=owner)).json()["avatar_media_id"] == media_id
            assert (await client.get("/api/channels", headers=owner)).json()["channels"][0]["avatar_media_id"] == media_id

            removed = await client.delete(f"/api/channels/{chat_id}/avatar", headers=owner)
            assert removed.status_code == 200
            assert (await client.get(f"/api/channels/{chat_id}", headers=owner)).json()["avatar_media_id"] == ""

            group = await client.post("/api/groups", headers=owner, json={"title": "Avatar group"})
            assert group.status_code == 201
            group_id = group.json()["id"]
            assert (await client.post(f"/api/groups/{group_id}/members", headers=owner,
                                      json={"telegram_id": 89602})).status_code == 201

            assert (await client.put(f"/api/groups/{group_id}/avatar", headers=member,
                                     json={"media_id": media_id})).status_code == 403
            assert (await client.put(f"/api/groups/{group_id}/avatar", headers=owner,
                                     json={"media_id": media_id})).status_code == 200
            assert (await client.get(f"/api/groups/{group_id}", headers=owner)).json()["avatar_media_id"] == media_id
            assert (await client.delete(f"/api/groups/{group_id}/avatar", headers=owner)).status_code == 200
            assert (await client.get(f"/api/groups/{group_id}", headers=owner)).json()["avatar_media_id"] == ""

    run(scenario())


def test_channel_settings_cover_signatures_slowmode_and_join_flags(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89701, "channel_settings_owner")
    add_account(api_env, 89702, "channel_settings_member")
    add_session(path, 89701, "channel-settings-owner")
    add_session(path, 89702, "channel-settings-member")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer channel-settings-owner"}
        member = {"Authorization": "Bearer channel-settings-member"}
        async with await client_for(app) as client:
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Settings channel", "is_public": False})
            chat_id = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=member,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200

            assert (await client.put(f"/api/channels/{chat_id}/settings", headers=member,
                                     json={"slow_mode_seconds": 60})).status_code == 403
            assert (await client.put(f"/api/channels/{chat_id}/settings", headers=owner,
                                     json={"slow_mode_seconds": 7})).status_code == 400

            applied = await client.put(f"/api/channels/{chat_id}/settings", headers=owner, json={
                "signatures_enabled": True, "signatures_profiles": True, "slow_mode_seconds": 300,
                "participants_hidden": True, "pre_history_hidden": True, "join_to_send": True,
                "join_request": True, "no_forwards": True, "color_id": 3, "background_emoji_id": 5368324170671202286,
            })
            assert applied.status_code == 200, applied.text
            row = (await client.get(f"/api/channels/{chat_id}", headers=owner)).json()
            assert row["signatures_enabled"] == 1 and row["signatures_profiles"] == 1
            assert row["slow_mode_seconds"] == 300 and row["participants_hidden"] == 1
            assert row["pre_history_hidden"] == 1 and row["join_to_send"] == 1 and row["join_request"] == 1
            assert row["no_forwards"] == 1 and row["color_id"] == 3

            group = await client.post("/api/groups", headers=owner, json={"title": "Settings group"})
            group_id = group.json()["id"]
            assert (await client.put(f"/api/groups/{group_id}/settings", headers=owner,
                                     json={"no_forwards": True, "slow_mode_seconds": 30,
                                           "pre_history_hidden": True, "join_request": True})).status_code == 200
            group_row = (await client.get(f"/api/groups/{group_id}", headers=owner)).json()
            assert group_row["no_forwards"] == 1
            assert group_row["pre_history_hidden"] is True
            assert group_row["join_request"] is True
            # Публичная ссылка группы: username хранится в chat_groups и проверяется на занятость.
            assert (await client.put(f"/api/groups/{group_id}", headers=owner,
                                     json={"username": "settings_group_link"})).status_code == 200
            assert (await client.get(f"/api/groups/{group_id}", headers=owner)).json()["username"] == "settings_group_link"
            # Группа с включёнными заявками: публичное вступление создаёт заявку, а не участника.
            request = await client.post(f"/api/groups/{group_id}/join", headers=member)
            assert request.status_code == 200, request.text
            assert request.json()["join_requested"] is True

    run(scenario())


def test_channel_post_comments_open_native_discussion_thread(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89931, "thread_owner")
    add_account(api_env, 89932, "thread_reader")
    add_account(api_env, 89933, "thread_outsider")
    add_session(path, 89931, "thread-owner")
    add_session(path, 89932, "thread-reader")
    add_session(path, 89933, "thread-outsider")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer thread-owner"}
        reader = {"Authorization": "Bearer thread-reader"}
        async with await client_for(app) as client:
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Thread channel", "is_public": False})
            channel_id = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=reader,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            group = await client.post("/api/groups", headers=owner, json={"title": "Thread chat"})
            group_id = group.json()["id"]
            assert (await client.post(f"/api/groups/{group_id}/members", headers=owner,
                                      json={"telegram_id": 89932})).status_code == 201
            bound = await client.put(f"/api/channels/{channel_id}/discussion-group", headers=owner,
                                     json={"group_id": group_id})
            assert bound.status_code == 200, bound.text

            post = await client.post(f"/api/channels/{channel_id}/messages", headers=owner,
                                     json={"body": "Пост с комментариями"})
            assert post.status_code == 201, post.text
            post_id = post.json()["id"]

            # Комментариев ещё нет, но группа обсуждений уже известна — кнопка комментариев должна быть.
            listed = (await client.get(f"/api/channels/{channel_id}/messages", headers=owner)).json()["messages"]
            row = next(item for item in listed if item["id"] == post_id)
            assert row["comments_count"] == 0 and row["discussion_group_id"] == group_id

            discussion = await client.get(f"/api/channels/{channel_id}/messages/{post_id}/discussion",
                                          headers=owner)
            assert discussion.status_code == 200, discussion.text
            body = discussion.json()
            root = body["root_message_id"]
            assert root > 0 and body["group_id"] == group_id and body["comments_count"] == 0

            empty_replies = await client.get(
                f"/api/groups/{group_id}/threads/{root}/replies", headers=owner)
            assert empty_replies.status_code == 200 and empty_replies.json()["ids"] == []

            # Обычный канал-подписчик открывает native discussion; это же добавляет
            # его в привязанную группу до отправки через обычный group-message API.
            reader_discussion = await client.get(
                f"/api/channels/{channel_id}/messages/{post_id}/discussion", headers=reader)
            assert reader_discussion.status_code == 200, reader_discussion.text
            assert reader_discussion.json()["root_message_id"] == root

            # Native UI отправляет reply на корневое сообщение через /groups/{id}/messages.
            comment = await client.post(f"/api/groups/{group_id}/messages", headers=reader,
                                        json={"body": "Первый", "reply_to_id": root})
            assert comment.status_code == 201, comment.text
            comment_id = comment.json()["id"]

            # И ответ на комментарий, и ответ напрямую корню попадают в тот же native-тред.
            nested = await client.post(f"/api/groups/{group_id}/messages", headers=owner,
                                       json={"body": "Вложенный ответ", "reply_to_id": comment_id})
            assert nested.status_code == 201, nested.text
            nested_id = nested.json()["id"]
            reply = await client.post(f"/api/groups/{group_id}/messages", headers=owner,
                                      json={"body": "Ответ на корень", "reply_to_id": root})
            assert reply.status_code == 201, reply.text
            reply_id = reply.json()["id"]
            ordinary = await client.post(f"/api/groups/{group_id}/messages", headers=owner,
                                         json={"body": "Обычное сообщение без ответа"})
            assert ordinary.status_code == 201, ordinary.text

            after = (await client.get(f"/api/channels/{channel_id}/messages", headers=owner)).json()["messages"]
            row = next(item for item in after if item["id"] == post_id)
            assert row["comments_count"] == 3 and row["last_comment_id"] == reply_id

            thread = await client.get(f"/api/groups/{group_id}/threads/{root}/replies", headers=owner)
            assert thread.status_code == 200, thread.text
            assert thread.json()["ids"] == [comment_id, nested_id, reply_id]
            assert ordinary.json()["id"] not in thread.json()["ids"]
            window = await client.get(
                f"/api/groups/{group_id}/threads/{root}/replies?offset_id={reply_id}&add_offset=-2&limit=2",
                headers=owner)
            assert window.status_code == 200, window.text
            assert window.json()["ids"] == [comment_id, nested_id]
            root_only = await client.get(
                f"/api/groups/{group_id}/threads/{root}/replies?include_root=true&limit=1", headers=owner)
            assert root_only.status_code == 200, root_only.text
            assert root_only.json()["ids"] == [root]
            root_page = await client.get(f"/api/groups/{group_id}/messages?message_ids={root}", headers=owner)
            assert root_page.status_code == 200, root_page.text
            root_message = root_page.json()["messages"][0]
            assert root_message["discussion_channel_id"] == channel_id
            assert root_message["discussion_post_id"] == post_id

            # Посторонний без членства в группе тред не откроет.
            outsider = {"Authorization": "Bearer thread-outsider"}
            denied = await client.get(f"/api/groups/{group_id}/threads/{root}/replies", headers=outsider)
            assert denied.status_code in (403, 404)

    run(scenario())


def test_channel_polls_reports_owner_and_rank(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89911, "extras_owner")
    add_account(api_env, 89912, "extras_voter")
    add_session(path, 89911, "extras-owner")
    add_session(path, 89912, "extras-voter")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer extras-owner"}
        voter = {"Authorization": "Bearer extras-voter"}
        async with await client_for(app) as client:
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Extras channel", "is_public": False})
            channel_id = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=voter,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            poll_card = {"kind": "poll", "public_voters": True, "title": "Какой вариант?", "multiple_choice": False,
                         "items": [{"id": 1, "text": "Первый"}, {"id": 2, "text": "Второй"}]}
            post = await client.post(f"/api/channels/{channel_id}/messages", headers=owner,
                                     json={"body": "Голосуем", "card": poll_card})
            assert post.status_code == 201, post.text
            message_id = post.json()["id"]
            assert (await client.post(f"/api/message-cards/channel/{channel_id}/{message_id}",
                                      headers=voter, json={"votes": [2]})).status_code == 200

            votes = await client.get(f"/api/channels/{channel_id}/messages/{message_id}/poll-votes",
                                     headers=owner)
            assert votes.status_code == 200, votes.text
            body = votes.json()
            assert body["count"] == 1 and body["votes"][0]["user_id"] == 89912
            assert body["votes"][0]["option"] == 2 and body["next_offset"] == ""
            other_channel = await client.post("/api/channels", headers=owner,
                                              json={"title": "Another channel", "username": "extras_other_channel", "is_public": True})
            assert other_channel.status_code == 201
            assert (await client.get(
                f"/api/channels/{other_channel.json()['id']}/messages/{message_id}/poll-votes",
                headers=voter,
            )).status_code == 404
            filtered = await client.get(
                f"/api/channels/{channel_id}/messages/{message_id}/poll-votes?option=1", headers=owner)
            assert filtered.json()["count"] == 0
            assert (await client.get(f"/api/channels/{channel_id}/messages/{message_id}/poll-votes",
                                     headers={"Authorization": "Bearer missing"})).status_code == 401

            # Жалоба на публикацию: пишется в отдельную таблицу, повтор допустим.
            assert (await client.post("/api/reports", headers=voter, json={
                "scope": "channel", "peer_id": channel_id, "message_ids": [message_id],
                "option": "spam", "message": "реклама"})).status_code == 201
            assert (await client.post("/api/reports", headers=voter, json={
                "scope": "channel", "peer_id": channel_id, "message_ids": []})).status_code == 400

            # Реакция участника снимается администратором, а не только самим автором.
            assert (await client.put(f"/api/channels/{channel_id}/messages/{message_id}/reactions",
                                     headers=voter, json={"reactions": ["👍"]})).status_code == 200
            assert (await client.delete(
                f"/api/channels/{channel_id}/messages/{message_id}/reactions?user=89912",
                headers=voter)).status_code == 403
            removed = await client.delete(
                f"/api/channels/{channel_id}/messages/{message_id}/reactions?user=89912", headers=owner)
            assert removed.status_code == 200 and removed.json()["removed"] == 1

            # Форумный флаг канала хранится в настройках.
            assert (await client.put(f"/api/channels/{channel_id}/settings", headers=owner,
                                     json={"forum_enabled": True})).status_code == 200
            assert (await client.get(f"/api/channels/{channel_id}", headers=owner)).json()["forum_enabled"] == 1

            # Должность администратора и передача канала.
            assert (await client.put(f"/api/channels/{channel_id}/members/89912/rank", headers=owner,
                                     json={"rank": "Редактор"})).status_code == 200
            assert (await client.put(f"/api/channels/{channel_id}/members/89912/rank", headers=voter,
                                     json={"rank": "Самозванец"})).status_code == 403
            assert (await client.put(f"/api/channels/{channel_id}/owner", headers=voter,
                                     json={"telegram_id": 89911})).status_code == 403
            assert (await client.put(f"/api/channels/{channel_id}/owner", headers=owner,
                                     json={"telegram_id": 89912})).status_code == 400
            assert (await client.post(f"/api/channels/{channel_id}/admins", headers=owner,
                                      json={"telegram_id": 89912, "rights": 1})).status_code == 201
            assert (await client.put(f"/api/channels/{channel_id}/owner", headers=owner,
                                     json={"telegram_id": 89912})).status_code == 200
            assert (await client.get(f"/api/channels/{channel_id}", headers=owner)).json()["owner_telegram_id"] == 89912

            # Группа: голоса опроса, должность и передача владения.
            group = await client.post("/api/groups", headers=owner, json={"title": "Extras group"})
            group_id = group.json()["id"]
            assert (await client.post(f"/api/groups/{group_id}/members", headers=owner,
                                      json={"telegram_id": 89912})).status_code == 201
            group_post = await client.post(f"/api/groups/{group_id}/messages", headers=owner,
                                           json={"body": "Опрос в группе", "card": poll_card})
            assert group_post.status_code == 201, group_post.text
            group_message = group_post.json()["id"]
            assert (await client.post(f"/api/message-cards/group/{group_id}/{group_message}",
                                      headers=voter, json={"votes": [1]})).status_code == 200
            group_votes = await client.get(
                f"/api/groups/{group_id}/messages/{group_message}/poll-votes", headers=owner)
            assert group_votes.status_code == 200 and group_votes.json()["count"] == 1
            poll_card["public_voters"] = False
            poll_card["revoting_disabled"] = True
            anonymous = await client.post(f"/api/groups/{group_id}/messages", headers=owner,
                                          json={"body": "", "card": poll_card})
            assert anonymous.status_code == 201, anonymous.text
            anonymous_id = anonymous.json()["id"]
            assert anonymous.json()["card"]["public_voters"] is False
            assert anonymous.json()["card"]["revoting_disabled"] is True
            vote_path = f"/api/message-cards/group/{group_id}/{anonymous_id}"
            assert (await client.post(vote_path, headers=voter, json={"votes": [1]})).status_code == 200
            assert (await client.post(vote_path, headers=voter, json={"votes": [2]})).status_code == 409
            anonymous_votes = await client.get(f"/api/groups/{group_id}/messages/{anonymous_id}/poll-votes", headers=owner)
            assert anonymous_votes.status_code == 403
            assert (await client.put(f"/api/groups/{group_id}/settings", headers=owner,
                                     json={"forum_enabled": True})).status_code == 200
            assert (await client.get(f"/api/groups/{group_id}", headers=owner)).json()["forum_enabled"] is True
            assert (await client.put(f"/api/groups/{group_id}/members/89912/rank", headers=owner,
                                     json={"rank": "Помощник"})).status_code == 200
            assert (await client.put(f"/api/groups/{group_id}/owner", headers=voter,
                                     json={"telegram_id": 89911})).status_code == 403
            assert (await client.put(f"/api/groups/{group_id}/owner", headers=owner,
                                     json={"telegram_id": 89912})).status_code == 200

    run(scenario())


def test_channel_admin_log_lists_recent_admin_actions(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89801, "admin_log_owner")
    add_account(api_env, 89802, "admin_log_member")
    add_session(path, 89801, "admin-log-owner")
    add_session(path, 89802, "admin-log-member")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer admin-log-owner"}
        member = {"Authorization": "Bearer admin-log-member"}
        async with await client_for(app) as client:
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Log channel", "is_public": False})
            chat_id = channel.json()["id"]
            assert (await client.post("/api/channels/join", headers=member,
                                      json={"invite_link": channel.json()["invite_link"]})).status_code == 200
            assert (await client.put(f"/api/channels/{chat_id}", headers=owner,
                                     json={"title": "Renamed channel"})).status_code == 200
            assert (await client.put(f"/api/channels/{chat_id}/settings", headers=owner,
                                     json={"slow_mode_seconds": 30})).status_code == 200
            assert (await client.put(f"/api/channels/{chat_id}/members/89802/ban", headers=owner,
                                     json={"banned": True})).status_code == 200

            assert (await client.get(f"/api/channels/{chat_id}/admin-log", headers=member)).status_code == 403
            log = (await client.get(f"/api/channels/{chat_id}/admin-log", headers=owner)).json()
            actions = [event["action"] for event in log["events"]]
            assert "participant_join" in actions
            assert "change_title" in actions
            assert "toggle_slow_mode" in actions
            assert "participant_ban" in actions
            assert log["count"] >= len(actions)
            assert any(event["actor_id"] == 89801 for event in log["events"])
            assert all(user["id"] for user in log["users"])

    run(scenario())


def test_public_channel_post_search_finds_posts_and_skips_private(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    add_account(api_env, 89901, "posts_search_owner")
    add_account(api_env, 89902, "posts_search_reader")
    add_session(path, 89901, "posts-search-owner")
    add_session(path, 89902, "posts-search-reader")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer posts-search-owner"}
        reader = {"Authorization": "Bearer posts-search-reader"}
        async with await client_for(app) as client:
            public = await client.post("/api/channels", headers=owner,
                                       json={"title": "Public news", "username": "public_news_log"})
            private = await client.post("/api/channels", headers=owner,
                                        json={"title": "Private news", "is_public": False})
            for channel, body in ((public, "unique hashtag story"), (private, "unique hashtag story")):
                mid = channel.json()["id"]
                assert (await client.post(f"/api/channels/{mid}/messages", headers=owner,
                                          json={"body": body})).status_code == 201

            result = (await client.get("/api/channels/posts/search", headers=reader,
                                       params={"q": "unique hashtag"})).json()
            assert result["count"] == 1
            assert result["messages"][0]["body"] == "unique hashtag story"
            empty = (await client.get("/api/channels/posts/search", headers=reader,
                                      params={"q": "nothing-like-this"})).json()
            assert empty["messages"] == []

    run(scenario())


def test_share_links_use_twg_username_or_short_invite_code(api_env) -> None:
    path, _auth_store, _fake_bot, app = api_env
    for user_id, username in [
        (89911, "short_links_owner"),
        (89912, "short_links_guest"),
    ]:
        add_account(api_env, user_id, username)
        add_session(path, user_id, f"short-links-{user_id}")

    async def scenario() -> None:
        owner = {"Authorization": "Bearer short-links-89911"}
        guest = {"Authorization": "Bearer short-links-89912"}
        async with await client_for(app) as client:
            public = await client.post("/api/groups", headers=owner,
                                       json={"title": "Public link room", "username": "public_link_room"})
            assert public.status_code == 201
            invite = await client.post(f"/api/groups/{public.json()['id']}/invites", headers=owner,
                                       json={"expires_in_hours": 24})
            assert invite.status_code == 201
            assert invite.json()["invite_link"] == "https://t.wg/public_link_room"
            preview = await client.get(invite.json()["invite_link"])
            assert preview.status_code == 200 and preview.json()["group_id"] == public.json()["id"]
            joined = await client.post("/api/groups/join", headers=guest,
                                       json={"invite_link": invite.json()["invite_link"]})
            assert joined.status_code == 200 and joined.json()["joined"] is True

            private = await client.post("/api/channels", headers=owner,
                                        json={"title": "Private link room", "is_public": False})
            assert private.status_code == 201
            link = private.json()["invite_link"]
            assert link.startswith("https://t.wg/")
            code = link.rsplit("/", 1)[-1]
            assert code == private.json()["invite_token"]
            assert len(code) == 22 and code.replace("_", "").replace("-", "").isalnum()
            preview = await client.get(link)
            assert preview.status_code == 200 and preview.json()["channel_id"] == private.json()["id"]
            legacy = await client.get(f"/api/channels/invites/{code}")
            assert legacy.status_code == 200 and legacy.json()["channel_id"] == private.json()["id"]

    run(scenario())
