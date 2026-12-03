import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import aiosqlite
from fastapi import FastAPI

import bot as bot_module
import gift_crafting
from messenger_api import build_messenger_router
from test_messenger_api import FakeBot, client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401

GIFT_ID = "5936013938331222567"
A = "WG-000000000001"
B = "WG-000000000002"
C = "WG-000000000003"
PATH = f"/api/gifts/craft/{A}"
CONFIG = f"/api/admin/telegram-gifts/{GIFT_ID}/crafting"


class CraftProvider:
    async def crafting_metadata(self, path, gift_id):
        return {
            "source": "full", "models": [{"document_id": 1001}],
            "attribute_permilles": [[100], [150, 300], [200, 400, 600], [250, 500, 750, 1000]],
        }


def craft_app(path):
    app = FastAPI()
    app.include_router(build_messenger_router(
        path, bot_module.Store(path), FakeBot, bot_module.account_is_banned,
        mtproto_gift_provider=CraftProvider, admin_id=ADMIN,
    ))
    return app


async def seed(path):
    traits = {
        "version": 3, "rolled_at": 1,
        "model": {"name": "Original"},
        "pattern": {"name": "Pattern", "document_id": 1002},
        "backdrop": {"name": "Backdrop"},
    }
    raw = json.dumps({"collectible_traits": traits})
    async with aiosqlite.connect(path) as db:
        await db.executemany("""INSERT INTO user_gifts(serial_number,gift_name,telegram_gift_id,
            owner_telegram_id,acquired_at,upgrade_level,attributes_json)
            VALUES(?,'Collection',?,?,1,1,?)""", [(A, GIFT_ID, 101, raw), (B, GIFT_ID, 101, raw),
                                                  (C, GIFT_ID, 102, raw)])
        await db.executemany("""INSERT INTO telegram_mtproto_gift_attributes
            (gift_id,kind,name,document_id,permille,fetched_at) VALUES(?,?,?,?,1000,1)""",
            [(GIFT_ID, "craft_model", "Craft version", 1001), (GIFT_ID, "pattern", "Pattern", 1002),
             (GIFT_ID, "backdrop", "Backdrop", 0)])
        await db.commit()


async def setup_configuration(client, chance=150):
    body = {"chance_permille": chance, "min_age_seconds": 0}
    assert (await client.put(CONFIG, headers=headers(101), json=body)).status_code == 403
    response = await client.put(CONFIG, headers=headers(ADMIN), json=body)
    assert response.status_code == 200, response.text


async def make_preview(client, serials):
    response = await client.post(PATH + "/preview", headers=headers(101), json={"serials": serials})
    assert response.status_code == 200, response.text
    return response.json()


async def craft_state(path):
    async with aiosqlite.connect(path) as db:
        cur = await db.execute("SELECT serial_number, attributes_json FROM user_gifts")
        return {key: json.loads(raw) for key, raw in await cur.fetchall()}



def test_authbot_admin_can_check_and_enable_crafting_by_collection_name(env, monkeypatch):
    path, _ = env

    async def catalog():
        return [{"id": GIFT_ID, "title": "Resistance Dog", "catalog_source": "telegram_mtproto"}]

    monkeypatch.setattr(bot_module, "telegram_gift_rows", catalog)
    monkeypatch.setattr(bot_module, "mtproto_gift_catalog", CraftProvider())
    monkeypatch.setattr(bot_module, "ADMIN_ID", ADMIN)

    async def command(text, user_id=ADMIN):
        replies = []

        async def answer(text):
            replies.append(text)

        await bot_module.craft_admin_handler(SimpleNamespace(
            text=text, from_user=SimpleNamespace(id=user_id), chat=SimpleNamespace(type="private"), answer=answer,
        ))
        return replies[-1]

    async def scenario():
        await seed(path)
        assert "Доступ запрещён" in await command("/craft Resistance Dog | 650 | 0", user_id=101)
        assert "не включён" in await command("/craft Resistance Dog")
        assert "Крафт включён" in await command("/craft Resistance Dog | 650 | 0")
        assert "650‰" in await command("/craft Resistance Dog")
        async with await client_for(craft_app(path)) as client:
            response = await client.get("/api/me/gifts", headers=headers(101))
            assert response.status_code == 200
            assert all(row["can_craft_at"] == 1 for row in response.json()["gifts"])

    run(scenario())


def test_craft_success_keeps_anchor_consumes_other_inputs_and_is_idempotent(env):
    path, _ = env

    async def scenario():
        await seed(path)
        async with await client_for(craft_app(path)) as client:
            assert (await client.get(PATH, headers=headers(101))).status_code == 409
            await setup_configuration(client, 650)
            choices = await client.get(PATH, headers=headers(101))
            assert {row["serial_number"] for row in choices.json()["gifts"]} == {A, B}
            native = choices.json()
            assert native["attribute_permilles"][1] == [150, 300]
            assert native["models"][0]["document_id"] == 1001
            assert all(row["craft_chance_permille"] == 650 for row in native["gifts"])
            assert all(row["attributes"]["collectible_traits"]["backdrop"]["backdrop_id"] == 1
                       for row in native["gifts"])
            inventory = (await client.get("/api/me/gifts", headers=headers(101))).json()["gifts"]
            assert all(row["can_craft_at"] == 1 for row in inventory)
            preview = await make_preview(client, [A, B])
            assert preview["chance_permille"] == 1000
            assert preview["inheritance"]["pattern"][0]["chance_permille"] == 300
            assert set(await craft_state(path)) == {A, B, C}
            auth = {**headers(101), "Idempotency-Key": str(uuid4())}
            body = {"serials": [A, B], "revision": preview["revision"]}
            responses = await asyncio.gather(*(client.post(PATH, headers=auth, json=body) for _ in range(2)))
            assert all(response.status_code == 200 for response in responses)
            result = responses[0].json()
            assert result == responses[1].json()
            assert result["status"] == "crafted" and result["serial_number"] == A
            assert result["traits"]["model"]["document_id"] == 1001
            state = await craft_state(path)
            assert set(state) == {A, C} and state[A]["crafted"]
            async with aiosqlite.connect(path) as db:
                cursor = await db.execute("SELECT serial_number,upgrade_level FROM message_gifts")
                assert await cursor.fetchall() == [(A, 1)]
            assert (await client.get(PATH, headers=headers(101))).status_code == 409

    run(scenario())


def test_craft_validates_preview_ownership_and_mini_game_lock_before_consuming(env, monkeypatch):
    path, _ = env
    monkeypatch.setattr(gift_crafting, "secrets", SimpleNamespace(randbelow=lambda limit: limit - 1))

    async def scenario():
        await seed(path)
        async with await client_for(craft_app(path)) as client:
            await setup_configuration(client)
            for serials in ([A, A], [A, C], [B], [A, B, C]):
                assert (await client.post(PATH + "/preview", headers=headers(101),
                                          json={"serials": serials})).status_code in (400, 409)
            preview = await make_preview(client, [A, B])
            auth = {**headers(101), "Idempotency-Key": str(uuid4())}
            stale = await client.post(PATH, headers=auth, json={"serials": [A, B], "revision": "0"*64})
            assert stale.status_code == 409
            async with aiosqlite.connect(path) as db:
                await db.execute("""INSERT INTO mini_games(id,inviter,invitee,status,deadline)
                    VALUES('game',101,102,'active',9999999999)""")
                await db.execute("INSERT INTO mini_game_stakes VALUES(?,'game')", (B,))
                await db.commit()
            body = {"serials": [A, B], "revision": preview["revision"]}
            assert (await client.post(PATH, headers=auth, json=body)).status_code == 409
            assert set(await craft_state(path)) == {A, B, C}
            async with aiosqlite.connect(path) as db:
                await db.execute("DELETE FROM mini_game_stakes")
                await db.commit()
            loss = await client.post(PATH, headers=auth, json=body)
            assert loss.status_code == 200, loss.text
            assert loss.json()["status"] == "failed"
            assert set(await craft_state(path)) == {C}
            assert (await client.post(PATH, headers=auth, json=body)).json() == loss.json()
            async with aiosqlite.connect(path) as db:
                cursor = await db.execute("SELECT id FROM messages WHERE sender_telegram_id=101 AND recipient_telegram_id=101")
                assert await cursor.fetchall() == [(loss.json()["message_id"],)]

    run(scenario())
