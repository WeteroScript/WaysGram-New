import asyncio
from uuid import uuid4

import aiosqlite

from test_messenger_api import client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401

PATH = "/api/minigames/tic-tac-toe/"
FIRST = "WG-000000000001"
SECOND = "WG-000000000002"


async def seed(path):
    async with aiosqlite.connect(path) as db:
        await db.executemany("""INSERT INTO user_gifts
            (serial_number,gift_name,owner_telegram_id,acquired_at,upgrade_level,profile_hidden)
            VALUES(?, 'Game NFT', ?, 1, 1, 0)""", ((FIRST, 101), (SECOND, 102)))
        await db.commit()


async def invite(client, wagers=True):
    body = {"id": str(uuid4())}
    if wagers:
        body.update(my_gift=FIRST, opponent_gift=SECOND)
    response = await client.post(PATH + "102", headers=headers(101), json=body)
    assert response.status_code == 200, response.text
    return response.json()["game"]


async def act(client, game, player, action, cell=None):
    opponent = 102 if player == 101 else 101
    return await client.post(f"{PATH}{opponent}/{game['id']}", headers=headers(player),
                             json={"action": action, "cell": cell, "version": game["version"]})


async def owners(path):
    async with aiosqlite.connect(path) as db:
        cur = await db.execute("SELECT serial_number,owner_telegram_id FROM user_gifts ORDER BY serial_number")
        return dict(await cur.fetchall())


def test_win_is_atomic_and_locks_nfts_against_transfer_sale_and_duplicate_payout(env):
    path, app = env

    async def scenario():
        await seed(path)
        async with await client_for(app) as client:
            stakes = await client.get(PATH + "102/stakes", headers=headers(101))
            assert [gift["serial_number"] for gift in stakes.json()["opponent"]] == [SECOND]
            assert stakes.json()["mine"][0]["owner_id"] == 101
            assert stakes.json()["opponent"][0]["gift_name"] == "Game NFT"
            pending = await invite(client)
            assert pending["status"] == "pending"
            competing = await client.post(PATH + "102", headers=headers(ADMIN), json={"id": str(uuid4())})
            assert competing.status_code == 200
            assert (await act(client, pending, 101, "accept")).status_code == 409
            game = (await act(client, pending, 102, "accept")).json()["game"]
            assert game["turn"] == 101
            other = competing.json()["game"]
            assert (await client.post(PATH + f"{ADMIN}/{other['id']}", headers=headers(102),
                                      json={"action": "accept", "version": other["version"]})).status_code == 409
            assert game["inviter_gift_card"]["serial_number"] == FIRST
            assert game["invitee_gift_card"]["serial_number"] == SECOND
            assert (await act(client, game, 102, "move", 0)).status_code == 409
            assert (await act(client, game, 101, "cancel")).status_code == 409
            transfer = await client.post("/api/gifts/transfer", headers=headers(101),
                                         json={"serial_number": FIRST, "recipient_id": ADMIN})
            assert transfer.status_code == 409 and "мини-игре" in transfer.text, transfer.text
            listing = await client.post(f"/api/gifts/{FIRST}/list", headers=headers(101),
                                        json={"price": 100})
            assert listing.status_code == 409 and "мини-игре" in listing.text, listing.text
            for player, cell in ((101, 0), (102, 3), (101, 1), (102, 4)):
                response = await act(client, game, player, "move", cell)
                assert response.status_code == 200, response.text
                game = response.json()["game"]
            responses = await asyncio.gather(*(act(client, game, 101, "move", 2) for _ in range(2)))
            assert all(response.json()["game"]["winner"] == 101 for response in responses)
            assert await owners(path) == {FIRST: 101, SECOND: 101}
            async with aiosqlite.connect(path) as db:
                cur = await db.execute("SELECT COUNT(*) FROM gift_transactions WHERE event_type='mini_game'")
                assert (await cur.fetchone())[0] == 1
                cur = await db.execute("SELECT COUNT(*) FROM mini_game_stakes")
                assert (await cur.fetchone())[0] == 0

    run(scenario())


def test_draw_and_timeout_keep_original_owners(env):
    path, app = env

    async def scenario():
        await seed(path)
        async with await client_for(app) as client:
            pending = await invite(client)
            game = (await act(client, pending, 102, "accept")).json()["game"]
            for turn, cell in enumerate((0, 1, 2, 4, 3, 5, 7, 6, 8)):
                response = await act(client, game, 101 + turn % 2, "move", cell)
                assert response.status_code == 200, response.text
                game = response.json()["game"]
            assert game["status"] == "draw"
            assert await owners(path) == {FIRST: 101, SECOND: 102}

            pending = await invite(client)
            game = (await act(client, pending, 102, "accept")).json()["game"]
            async with aiosqlite.connect(path) as db:
                await db.execute("UPDATE mini_games SET deadline=1 WHERE id=?", (game["id"],))
                await db.commit()
            expired = (await act(client, game, 101, "move", 0)).json()["game"]
            assert expired["status"] == "draw" and expired["winner"] is None
            assert await owners(path) == {FIRST: 101, SECOND: 102}
            fresh = await invite(client, wagers=False)
            assert fresh["status"] == "pending" and fresh["message_id"] != game["message_id"]
            for player, peer in ((101, 102), (102, 101)):
                history = await client.get(f"/api/messages?with={peer}", headers=headers(player))
                cards = {row["id"]: row["mini_game_id"] for row in history.json()["messages"] if row.get("mini_game_id")}
                assert cards[game["message_id"]] == game["id"]
                assert cards[fresh["message_id"]] == fresh["id"]
                finished = await client.get(f"{PATH}{peer}/{game['id']}", headers=headers(player))
                assert finished.json()["game"]["status"] == "draw"
                assert finished.json()["game"]["invitee_gift_card"]["serial_number"] == SECOND
            private = await client.get(f"{PATH}102/{game['id']}", headers=headers(ADMIN))
            assert private.status_code == 404

    run(scenario())


def test_wagers_revalidated_before_accepting_and_cancellation_releases_players(env):
    path, app = env

    async def scenario():
        await seed(path)
        async with await client_for(app) as client:
            pending = await invite(client)
            async with aiosqlite.connect(path) as db:
                await db.execute("UPDATE user_gifts SET profile_hidden=1 WHERE serial_number=?", (SECOND,))
                await db.commit()
            assert (await act(client, pending, 102, "accept")).status_code == 409
            assert (await act(client, pending, 102, "cancel")).json()["game"]["status"] == "cancelled"
            assert (await invite(client, wagers=False))["status"] == "pending"
            invalid = await client.post(PATH + "-55", headers=headers(101), json={"id": str(uuid4())})
            assert invalid.status_code == 404

    run(scenario())
