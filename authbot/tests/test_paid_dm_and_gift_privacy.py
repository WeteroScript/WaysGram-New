"""Платные ЛС и приватность подарков должны соблюдаться сервером на всех путях."""

import aiosqlite

from messenger_api import init_messenger_storage
from test_messenger_api import client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401  (env is a pytest fixture)

import bot as bot_module


def test_paid_dm_blocks_scheduled_live_location_and_when_online(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            fee = await client.put("/api/me/message-fee", headers=headers(102), json={"stars": 5, "exempt_users": []})
            assert fee.status_code == 200 and fee.json()["stars"] == 5

            # Текст: нужна оплата.
            text = await client.post("/api/messages", headers=headers(101), json={"recipient_id": 102, "body": "hi"})
            assert text.status_code == 402 and text.json()["detail"]["code"] == "MESSAGE_FEE_REQUIRED"

            # Отложенное сообщение нельзя создать в обход платы.
            scheduled = await client.post(
                "/api/messages/schedule", headers=headers(101),
                json={"recipient_id": 102, "body": "later", "scheduled_at": int(__import__("time").time()) + 3600},
            )
            assert scheduled.status_code == 402 and scheduled.json()["detail"]["code"] == "MESSAGE_FEE_UNSUPPORTED_FOR_SEND_TYPE"
            pending = (await client.get("/api/messages/scheduled", headers=headers(101))).json()
            assert not pending.get("messages")

            # «Когда появится онлайн» — тот же платный диалог.
            online = await client.post(
                "/api/messages/when-online", headers=headers(101),
                json={"recipient_id": 102, "body": "when online"},
            )
            assert online.status_code == 402

            # Живая геолокация тоже не бесплатна.
            live = await client.post(
                "/api/messages/live-location", headers=headers(101),
                json={"recipient_id": 102, "latitude": 52.2, "longitude": 21.0, "period": 3600},
            )
            assert live.status_code == 402

            assert (await client.post("/api/contacts", headers=headers(102), json={"user_id": 101})).status_code in (200, 201)
            assert (await client.post("/api/messages", headers=headers(102), json={"recipient_id": 101, "body": "reply"})).status_code == 201
            still_paid = await client.post("/api/messages", headers=headers(101), json={"recipient_id": 102, "body": "hi"})
            assert still_paid.status_code == 402

    run(scenario())


def test_paid_dm_message_carries_the_amount_for_the_chat_banner(env) -> None:
    """В переписке после оплаты видно, сколько списали: сумма едет вместе с сообщением."""
    path, app = env

    async def scenario() -> None:
        async with aiosqlite.connect(path) as db:
            await db.execute("UPDATE accounts SET stars=50 WHERE telegram_id=101")
            await db.commit()
        async with await client_for(app) as client:
            fee = await client.put("/api/me/message-fee", headers=headers(102),
                                   json={"stars": 5, "exempt_users": []})
            assert fee.status_code == 200

            sent = await client.post(
                "/api/messages",
                headers={**headers(101), "Idempotency-Key": "paid-dm-banner-0001"},
                json={"recipient_id": 102, "body": "С днём рождения", "approved_fee_stars": 5},
            )
            assert sent.status_code == 201
            message = sent.json()
            assert message["paid_message_stars"] == 5

            # Историю видят обе стороны: по этой сумме клиент рисует плашку
            # «Вы оплатили ⭐5» у отправителя и «получено ⭐5» у получателя.
            owner = (await client.get("/api/messages?with=102", headers=headers(101))).json()["messages"]
            peer = (await client.get("/api/messages?with=101", headers=headers(102))).json()["messages"]
            assert [m["paid_message_stars"] for m in owner if m["id"] == message["id"]] == [5]
            assert [m["paid_message_stars"] for m in peer if m["id"] == message["id"]] == [5]

            # Бесплатное сообщение (ответ собеседника) плашки не получает.
            free = await client.post(
                "/api/messages",
                headers={**headers(102), "Idempotency-Key": "paid-dm-banner-0002"},
                json={"recipient_id": 101, "body": "Спасибо"},
            )
            assert free.status_code == 201 and free.json()["paid_message_stars"] == 0

            second_headers = {**headers(101), "Idempotency-Key": "paid-dm-banner-0003"}
            second_body = {"recipient_id": 102, "body": "Ещё одно сообщение", "approved_fee_stars": 5}
            second = await client.post("/api/messages", headers=second_headers, json=second_body)
            assert second.status_code == 201 and second.json()["paid_message_stars"] == 5
            retry = await client.post("/api/messages", headers=second_headers, json=second_body)
            assert retry.json()["id"] == second.json()["id"]
            async with aiosqlite.connect(path) as db:
                cursor = await db.execute("SELECT stars FROM accounts WHERE telegram_id=101")
                assert (await cursor.fetchone())[0] == 40

    run(scenario())


def test_paid_messages_from_before_the_update_get_their_amount_back(env) -> None:
    """Старые платные сообщения: сумма берётся из экономики при миграции базы."""
    path, app = env

    async def scenario() -> None:
        async with aiosqlite.connect(path) as db:
            await db.execute("UPDATE accounts SET stars=50 WHERE telegram_id=101")
            await db.execute(
                "INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at,paid_message_stars)"
                " VALUES(101,102,'Старое платное',1,0)"
            )
            message_id = (await (await db.execute("SELECT MAX(id) FROM messages")).fetchone())[0]
            await db.execute(
                "INSERT INTO economy_transactions(telegram_id,asset,amount,balance_after,reason,created_at)"
                " VALUES(101,'stars',-7,43,?,1)", (f"message_fee:{message_id}",)
            )
            # База «до обновления»: колонки ещё нет.
            await db.execute("ALTER TABLE messages DROP COLUMN paid_message_stars")
            await db.commit()

        # Повторная инициализация проходит миграцию и достаёт сумму из экономики.
        await init_messenger_storage(path)
        async with aiosqlite.connect(path) as db:
            cur = await db.execute("SELECT paid_message_stars FROM messages WHERE id=?", (message_id,))
            assert (await cur.fetchone())[0] == 7

    run(scenario())


def test_gift_privacy_contacts_blocks_strangers(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            await bot_module.set_telegram_gift_values("g1", price=40, supply=10)

            # По умолчанию подарки может присылать кто угодно.
            default = (await client.get("/api/me/privacy/gifts", headers=headers(102))).json()
            assert default == {"mode": "everyone", "allow": [], "deny": []}

            # Экран «Подарки» раньше писал только ключ отображения: миграция при старте переносит
            # уже сделанный выбор в ключ, который действительно запрещает подарки.
            assert (await client.put("/api/me/privacy/gift-autosave", headers=headers(102), json={"mode": "contacts", "allow": [], "deny": []})).status_code == 200
            await init_messenger_storage(path)
            migrated = (await client.get("/api/me/privacy/gifts", headers=headers(102))).json()
            assert migrated["mode"] == "contacts"
            legacy = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={"recipient_id": 102})
            assert legacy.status_code == 403

            # «Только контакты».
            saved = await client.put("/api/me/privacy/gifts", headers=headers(102), json={"mode": "contacts", "allow": [], "deny": []})
            assert saved.status_code == 200 and saved.json()["mode"] == "contacts"
            stranger = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={"recipient_id": 102})
            assert stranger.status_code == 403 and stranger.json()["detail"] == "GIFT_PRIVACY_FORBIDDEN"

            # Свой подарок тоже нельзя перекинуть постороннему.
            own = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={})
            assert own.status_code == 201
            serial = own.json()["gift"]["serial_number"]
            transfer = await client.post("/api/gifts/transfer", headers=headers(101), json={"serial_number": serial, "recipient_id": 102})
            assert transfer.status_code == 403

            # Контакт получателя подарок отправить может.
            assert (await client.post("/api/contacts", headers=headers(102), json={"user_id": 101})).status_code in (200, 201)
            ok = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={"recipient_id": 102})
            assert ok.status_code == 201

            # «Никто» — не пропускает даже контакты.
            assert (await client.put("/api/me/privacy/gifts", headers=headers(102), json={"mode": "nobody", "allow": [], "deny": []})).status_code == 200
            none = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={"recipient_id": 102})
            assert none.status_code == 403

            # Явное исключение в deny перебивает контакт.
            assert (await client.put(
                "/api/me/privacy/gifts", headers=headers(102),
                json={"mode": "contacts", "allow": [102], "deny": [101]},
            )).status_code == 200
            denied = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={"recipient_id": 102})
            assert denied.status_code == 403

            # Подарок самому себе приватностью не блокируется.
            assert (await client.put("/api/me/privacy/gifts", headers=headers(101), json={"mode": "nobody", "allow": [], "deny": []})).status_code == 200
            assert (await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101), json={})).status_code == 201

    run(scenario())


def test_gift_type_controls_round_trip_and_reject_unlimited_gifts(env) -> None:
    path, app = env

    async def scenario() -> None:
        await bot_module.set_telegram_gift_values("g1", price=40, supply=10)
        values = {"disallow_unlimited_stargifts": True, "disallow_stargifts_from_channels": True,
                  "disallow_premium_gifts": True}
        async with await client_for(app) as client:
            saved = await client.put("/api/me/privacy/gifts", headers=headers(102),
                                     json={"mode": "everyone", "gift_types": values, "sync_autosave": True})
            assert saved.status_code == 200
            current = (await client.get("/api/me/privacy/gifts?include_gift_types=true",
                                        headers=headers(102))).json()
            assert all(current["gift_types"][key] is expected for key, expected in values.items())
            denied = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(101),
                                       json={"recipient_id": 102})
            assert denied.status_code == 403 and denied.json()["detail"] == "GIFT_TYPE_FORBIDDEN"
            invalid = await client.put("/api/me/privacy/gifts", headers=headers(102),
                                       json={"mode": "contacts", "gift_types": {"disallow_unique_stargifts": 1}})
            assert invalid.status_code == 400
            assert (await client.get("/api/me/privacy/gifts", headers=headers(102))).json()["mode"] == "everyone"

    run(scenario())
