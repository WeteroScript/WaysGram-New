"""Подарки каналу: подарок за звёзды остаётся у канала и виден в его профиле.

Как в Telegram: отправитель платит звёзды, подарок попадает в список подарков канала,
а профиль канала показывает их количество (`stargifts_count`) и возможность отправки
(`stargifts_available`).
"""

import pytest

import bot as bot_module
from test_messenger_api import client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401  (env is a pytest fixture)


def test_channel_gift_is_paid_and_stored_on_the_channel(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            await bot_module.set_telegram_gift_values("g1", price=40, supply=5)
            created = await client.post(
                "/api/channels", headers=headers(101), json={"username": "giftchannel", "title": "Gifts"}
            )
            assert created.status_code == 201
            channel_id = created.json()["id"]

            sent = await client.post(
                f"/api/channels/{channel_id}/gifts",
                headers=headers(102),
                json={"telegram_gift_id": "g1", "message": "С днём рождения"},
            )
            assert sent.status_code == 201, sent.text
            body = sent.json()
            assert body["price_stars"] == 40
            assert body["stars"] == 5000 - 40
            assert body["gift"]["gift_name"]
            assert body["gift"]["sender_id"] == 102

            card = (await client.get(f"/api/channels/{channel_id}", headers=headers(102))).json()
            assert card["stargifts_count"] == 1
            assert card["stargifts_available"] is True

            listed = (await client.get(f"/api/channels/{channel_id}/gifts", headers=headers(101))).json()
            assert listed["count"] == 1
            gift = listed["gifts"][0]
            assert gift["telegram_gift_id"] == "g1"
            assert gift["sender_id"] == 102
            assert gift["message"] == "С днём рождения"
            assert gift["sender_name"]

            # Подарок канала не попадает в личный инвентарь отправителя.
            mine = (await client.get("/api/me/gifts", headers=headers(102))).json()
            assert mine["gifts"] == []

            anonymous = await client.post(
                f"/api/channels/{channel_id}/gifts",
                headers=headers(102),
                json={"telegram_gift_id": "g1", "hide_name": True},
            )
            assert anonymous.status_code == 201
            hidden = (await client.get(f"/api/channels/{channel_id}/gifts", headers=headers(102))).json()
            assert hidden["count"] == 2
            assert hidden["gifts"][0]["sender_id"] == 0
            assert hidden["gifts"][0]["hide_name"] is True

            # Пустой/битый идентификатор подарка не должен стоить звёзд.
            assert (
                await client.post(
                    f"/api/channels/{channel_id}/gifts", headers=headers(102), json={"telegram_gift_id": ""}
                )
            ).status_code == 400
            assert (
                await client.post(
                    f"/api/channels/{channel_id}/gifts", headers=headers(102), json={"telegram_gift_id": "nope"}
                )
            ).status_code == 409

    run(scenario())


def test_private_channel_gifts_need_access_and_stars(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            await bot_module.set_telegram_gift_values("g1", price=40, supply=5)
            private = await client.post("/api/channels", headers=headers(101), json={"title": "Closed", "is_public": False})
            assert private.status_code == 201
            channel_id = private.json()["id"]
            assert (
                await client.post(
                    f"/api/channels/{channel_id}/gifts", headers=headers(102), json={"telegram_gift_id": "g1"}
                )
            ).status_code == 403
            assert (await client.get(f"/api/channels/{channel_id}/gifts", headers=headers(102))).status_code == 403

            # Без звёзд подарок не уходит и сток не тратится.
            import sqlite3
            import db_split

            conn = db_split.sqlite_connect(path)
            try:
                conn.execute("UPDATE accounts SET stars=10 WHERE telegram_id=101")
                conn.commit()
            finally:
                conn.close()
            poor = await client.post(
                f"/api/channels/{channel_id}/gifts", headers=headers(101), json={"telegram_gift_id": "g1"}
            )
            assert poor.status_code == 409
            assert "Stars" in poor.json()["detail"]
            conn = db_split.sqlite_connect(path)
            try:
                sold = conn.execute("SELECT sold FROM telegram_gift_prices WHERE gift_id='g1'").fetchone()[0]
            finally:
                conn.close()
            assert sold == 0

    run(scenario())


def test_conversations_include_the_worn_gift(env) -> None:
    """Значок подарка в списке чатов не должен ждать открытия профиля."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            await bot_module.set_telegram_gift_values("g1", price=40, supply=5)
            bought = await client.post("/api/telegram/gifts/g1/purchase", headers=headers(102), json={})
            assert bought.status_code == 201
            serial = bought.json()["gift"]["serial_number"]

            await client.post("/api/messages", headers=headers(102), json={"recipient_id": 101, "body": "hi"})
            plain = (await client.get("/api/conversations", headers=headers(101))).json()["conversations"]
            peer = next(item for item in plain if item["id"] == 102)
            assert "worn_gift" not in peer

            # «Носить» можно только коллекционный подарок; для списка чатов важен сам
            # факт profile_worn, поэтому ставим его напрямую в хранилище.
            import db_split

            conn = db_split.sqlite_connect(path)
            try:
                conn.execute("UPDATE user_gifts SET profile_worn=1 WHERE serial_number=?", (serial,))
                conn.commit()
            finally:
                conn.close()
            with_gift = (await client.get("/api/conversations", headers=headers(101))).json()["conversations"]
            peer = next(item for item in with_gift if item["id"] == 102)
            assert peer["worn_gift"]["serial_number"] == serial
            assert peer["worn_gift"]["telegram_gift_id"] == "g1"
            assert isinstance(peer["worn_gift"]["traits"], dict)

    run(scenario())


def test_channel_gift_upgrade_and_collectible_transfer(env) -> None:
    import db_split

    path, app = env

    def set_owner_stars(value):
        with db_split.sqlite_connect(path) as db:
            db.execute("UPDATE accounts SET stars=? WHERE telegram_id=101", (value,))

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, sender = headers(101), headers(102)
            await bot_module.set_telegram_gift_values("g1", price=40, supply=5)
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Collectibles", "username": "collectible_channel"})
            base = f"/api/channels/{channel.json()['id']}/gifts"
            sent = await client.post(base, headers=sender, json={"telegram_gift_id": "g1"})
            assert sent.status_code == 201, sent.text
            gift_id = sent.json()["gift"]["id"]
            upgrade = f"{base}/{gift_id}/upgrade"
            assert (await client.get(upgrade + "-preview", headers=sender)).status_code == 403
            assert (await client.post(upgrade, headers=sender)).status_code == 403
            preview = await client.get(upgrade + "-preview", headers=owner)
            assert preview.status_code == 200, preview.text
            assert preview.json()["price_stars"] == 25
            set_owner_stars(20)
            assert (await client.post(upgrade, headers=owner)).status_code == 402
            set_owner_stars(35)
            key = {**owner, "Idempotency-Key": "channel-gift-upgrade-retry"}
            rolled = await client.post(upgrade, headers=key)
            assert rolled.status_code == 200, rolled.text
            assert rolled.json()["stars_balance"] == 10
            assert (await client.post(upgrade, headers=key)).json() == rolled.json()
            assert (await client.post(upgrade, headers=owner)).status_code == 409

            purchase = await client.post("/api/telegram/gifts/g1/purchase", headers=sender, json={})
            assert purchase.status_code in (200, 201), purchase.text
            inventory = (await client.get("/api/me/gifts", headers=sender)).json()
            personal, = inventory["gifts"]
            serial = personal["serial_number"]
            transfer = {"serial_number": serial}
            assert (await client.post(base + "/transfer", headers=sender, json=transfer)).status_code == 409
            own_upgrade = await client.post(f"/api/gifts/{serial}/upgrade", headers=sender)
            assert own_upgrade.status_code == 200, own_upgrade.text
            assert (await client.post(base + "/transfer", headers=owner, json=transfer)).status_code == 404
            key = {**sender, "Idempotency-Key": "channel-gift-transfer-retry"}
            moved = await client.post(base + "/transfer", headers=key, json=transfer)
            assert moved.status_code == 201, moved.text
            assert (await client.post(base + "/transfer", headers=key, json=transfer)).json() == moved.json()
            assert (await client.get("/api/me/gifts", headers=sender)).json()["gifts"] == []
            channel_gifts = (await client.get(base, headers=sender)).json()["gifts"]
            transferred, upgraded = channel_gifts
            assert transferred["serial_number"] == serial
            assert transferred["unique_num"] == own_upgrade.json()["unique_num"]
            assert transferred["attributes"] == own_upgrade.json()["attributes"]
            assert upgraded["id"] == gift_id
            assert upgraded["attributes"] == rolled.json()["attributes"]

    run(scenario())


def test_legacy_channel_gifts_migrate_to_the_messenger_database(env):
    import db_split
    from messenger_api import init_messenger_storage

    path, app = env

    async def scenario():
        with db_split.sqlite_connect(path) as db:
            db.execute("""CREATE TABLE main.channel_gifts (
                id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, telegram_gift_id TEXT NOT NULL,
                gift_name TEXT NOT NULL, sender_telegram_id INTEGER NOT NULL, hide_name INTEGER NOT NULL,
                message TEXT NOT NULL, price_stars INTEGER NOT NULL, created_at INTEGER NOT NULL
            )""")
            db.execute("INSERT INTO main.channel_gifts VALUES(33,1,'g1','Legacy',102,0,'Existing gift',40,10)")
        await init_messenger_storage(path)
        await init_messenger_storage(path)
        with db_split.sqlite_connect(path) as db:
            assert not db.execute("SELECT 1 FROM main.sqlite_master WHERE name='channel_gifts'").fetchone()
            row = db.execute("""SELECT id, gift_name, message, price_stars, upgrade_level, attributes_json
                                FROM messenger.channel_gifts""").fetchone()
            assert row == (33, "Legacy", "Existing gift", 40, 0, "{}")

    run(scenario())
