import asyncio
import gzip
import json
from types import SimpleNamespace
from uuid import uuid4

import aiosqlite
from fastapi import FastAPI

import bot as bot_module
import gift_crafting
import gift_model_fallbacks
from messenger_api import build_messenger_router
from test_messenger_api import FakeBot, client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401

GIFT_ID = "5832279504491381684"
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


def craft_app(path, provider=CraftProvider):
    app = FastAPI()
    app.include_router(build_messenger_router(
        path, bot_module.Store(path), FakeBot, bot_module.account_is_banned,
        mtproto_gift_provider=provider, admin_id=ADMIN,
    ))
    return app


async def seed(path, gift_id=GIFT_ID):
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
            VALUES(?,'Collection',?,?,1,1,?)""", [(A, gift_id, 101, raw), (B, gift_id, 101, raw),
                                                  (C, gift_id, 102, raw)])
        await db.executemany("""INSERT INTO telegram_mtproto_gift_attributes
            (gift_id,kind,name,document_id,permille,fetched_at) VALUES(?,?,?,?,1000,1)""",
            [(gift_id, "craft_model", "Craft version", 1001), (gift_id, "pattern", "Pattern", 1002),
             (gift_id, "backdrop", "Backdrop", 0)])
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


def test_plush_pepe_uses_only_bundled_craft_models_and_serves_the_result(env):
    path, _ = env
    gift_id = gift_model_fallbacks.PLUSH_PEPE_ID
    config_path = f"/api/admin/telegram-gifts/{gift_id}/crafting"
    models = gift_model_fallbacks.craft_models(gift_id)
    expected_ids = {row["document_id"] for row in models}
    assert len(models) == len(expected_ids) == 31
    assert all(gift_model_fallbacks.model_for_name(gift_id, row["name"]) is None for row in models)

    async def scenario():
        await seed(path, gift_id)
        async with await client_for(craft_app(path, provider=None)) as client:
            owner = headers(101)
            admin = headers(ADMIN)
            assert (await client.get(PATH, headers=owner)).status_code == 409
            data = await client.put(config_path, headers=admin, json={"chance_permille": 1000, "min_age_seconds": 0})
            assert data.status_code == 200, data.text
            report = (await client.get(config_path, headers=admin)).json()
            assert report["source"] == "bundled"
            assert {row["document_id"] for row in report["models"]} == expected_ids
            for row in report["models"]:
                download = await client.get(row["url"], headers=owner)
                assert download.status_code == 200
                assert download.headers["Content-Type"] == "application/x-tgsticker"
                animation = json.loads(gzip.decompress(download.content))
                assert (animation["w"], animation["h"], animation["fr"]) == (512, 512, 60)
                assert animation["op"] > animation["ip"] and animation["layers"]

            choices = (await client.get(PATH, headers=owner)).json()
            assert {row["document_id"] for row in choices["models"]} == expected_ids
            inventory = (await client.get("/api/me/gifts", headers=owner)).json()["gifts"]
            assert all(row["can_craft_at"] == 1 for row in inventory)
            preview = await make_preview(client, [A])
            assert len(preview["models"]) == 31
            result = await client.post(PATH, headers={**owner, "Idempotency-Key": str(uuid4())},
                                       json={"serials": [A], "revision": preview["revision"]})
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "crafted"
            selected = result.json()["traits"]["model"]["document_id"]
            assert selected in expected_ids
            history = (await client.get("/api/me/gifts", headers=owner)).json()["gifts"]
            reward = next(row for row in history if row["serial_number"] == A)
            assert reward["attributes"]["collectible_traits"]["model"]["document_id"] == selected
            assert reward["attributes"]["crafted"] and not reward.get("can_craft_at")

    run(scenario())
