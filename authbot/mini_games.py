"""Transactional tic-tac-toe games and collectible wagers for private chats."""

from __future__ import annotations

import json
import time
from uuid import UUID

import aiosqlite
from fastapi import Header, HTTPException

TURN_SECONDS = 300
WINNING_LINES = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)
PATH = "/api/minigames/tic-tac-toe/{peer_id}"

GIFT_FIELDS = """
    SELECT g.id, g.serial_number, g.gift_name, g.attributes_json, g.upgrade_level,
           g.telegram_gift_id, g.gift_emoji, g.owner_telegram_id AS owner_id, g.acquired_at,
           (SELECT unique_num FROM gift_unique_numbers WHERE serial_number=g.serial_number) AS unique_num
    FROM user_gifts g
"""

AVAILABLE_GIFTS = GIFT_FIELDS + """
    WHERE g.owner_telegram_id=?
      AND NOT EXISTS (SELECT 1 FROM gift_market_listings l WHERE
                     l.serial_number=g.serial_number AND l.status='active')
      AND NOT EXISTS (SELECT 1 FROM gift_collectible_auctions a WHERE
                     a.serial_number=g.serial_number AND a.status='active')
"""

LOCKED = """
    SELECT 1 FROM mini_game_stakes s JOIN mini_games g ON g.id=s.game_id
    WHERE s.serial_number=%s AND g.status='active'
      AND g.deadline>CAST(strftime('%%s','now') AS INTEGER)
"""


async def init_storage(db, schema: str) -> None:
    await db.execute(f"""CREATE TABLE IF NOT EXISTS {schema}.mini_games (
        id TEXT PRIMARY KEY, inviter INTEGER NOT NULL, invitee INTEGER NOT NULL,
        inviter_gift TEXT, invitee_gift TEXT, board TEXT NOT NULL DEFAULT '.........',
        status TEXT NOT NULL DEFAULT 'pending', turn INTEGER, winner INTEGER,
        deadline INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 0,
        message_id INTEGER, stake_cards_json TEXT,
        CHECK(inviter<>invitee), CHECK((inviter_gift IS NULL)=(invitee_gift IS NULL))
    )""")
    async with db.execute(f"PRAGMA {schema}.table_info(mini_games)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    for column, kind in (("message_id", "INTEGER"), ("stake_cards_json", "TEXT")):
        if column not in columns:
            await db.execute(f"ALTER TABLE {schema}.mini_games ADD COLUMN {column} {kind}")
    await db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {schema}.idx_mini_games_message ON mini_games(message_id)")
    for role in ("inviter", "invitee"):
        await db.execute(f"""CREATE INDEX IF NOT EXISTS {schema}.idx_mini_games_{role}
            ON mini_games({role}, status, deadline)""")
    await db.execute(f"""CREATE INDEX IF NOT EXISTS {schema}.idx_mini_games_deadline
        ON mini_games(deadline) WHERE status IN ('pending','active')""")
    await db.execute(f"""CREATE TABLE IF NOT EXISTS {schema}.mini_game_stakes (
        serial_number TEXT PRIMARY KEY, game_id TEXT NOT NULL
    )""")
    await db.execute(f"""CREATE INDEX IF NOT EXISTS {schema}.idx_mini_game_stakes_game
        ON mini_game_stakes(game_id)""")
    cur = await db.execute(f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name='user_gifts'")
    if await cur.fetchone() is None:
        return
    guards = (
        ("gift_owner", "UPDATE OF owner_telegram_id, serial_number ON user_gifts", "OLD.serial_number", ""),
        ("gift_delete", "DELETE ON user_gifts", "OLD.serial_number", ""),
        ("listing_insert", "INSERT ON gift_market_listings", "NEW.serial_number", "NEW.status='active' AND "),
        ("listing_update", "UPDATE ON gift_market_listings", "NEW.serial_number", "NEW.status='active' AND "),
        ("auction_insert", "INSERT ON gift_collectible_auctions", "NEW.serial_number", "NEW.status='active' AND "),
        ("auction_update", "UPDATE ON gift_collectible_auctions", "NEW.serial_number", "NEW.status='active' AND "),
    )
    for name, operation, serial, condition in guards:
        await db.execute(f"""CREATE TRIGGER IF NOT EXISTS {schema}.mini_game_guard_{name}
            BEFORE {operation} WHEN {condition} EXISTS ({LOCKED % serial})
            BEGIN SELECT RAISE(ABORT,'GIFT_IN_ACTIVE_GAME'); END""")


async def require_unlocked(db, serial: str) -> None:
    cur = await db.execute(LOCKED % "?", (serial,))
    if await cur.fetchone():
        raise HTTPException(409, "Подарок участвует в мини-игре")


async def expire(db, now: int) -> None:
    await db.execute("""UPDATE mini_games
        SET status=CASE status WHEN 'pending' THEN 'expired' ELSE 'draw' END,
            turn=NULL,version=version+1
        WHERE status IN ('pending','active') AND deadline<=?""", (now,))
    await db.execute("""DELETE FROM mini_game_stakes
        WHERE game_id IN (SELECT id FROM mini_games WHERE status='draw' AND deadline<=?)""", (now,))


def gift_card(row):
    card = dict(row)
    try:
        attributes = json.loads(card.pop("attributes_json") or "{}")
    except (TypeError, ValueError):
        attributes = {}
    traits = attributes.get("collectible_traits") if isinstance(attributes, dict) else None
    if isinstance(traits, dict):
        card["attributes"] = {"collectible_traits": {
            key: traits[key] for key in ("model", "pattern", "symbol", "backdrop", "rarity") if key in traits
        }}
    card["title"] = (f"{row['gift_name']} #{row['unique_num']}" if row["unique_num"] else
                     f"{row['gift_name']} ({row['serial_number']})")
    return card


async def create_game_message(db, record_event, game_id: str, inviter: int, invitee: int, now: int) -> None:
    cursor = await db.execute(
        "INSERT INTO messages(sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)",
        (inviter, invitee, "Крестики-нолики", now),
    )
    message_id = int(cursor.lastrowid)
    await db.execute("UPDATE mini_games SET message_id=? WHERE id=?", (message_id, game_id))
    await record_event(db, "dm", message_id, "new_message", inviter, user_a=inviter, user_b=invitee)


async def public(db, row):
    if row is None:
        return None
    game = {key: row[key] for key in (
        "id", "message_id", "inviter", "invitee", "inviter_gift", "invitee_gift",
        "inviter_gift_title", "invitee_gift_title", "board", "status", "turn", "winner", "deadline", "version",
    )}
    if row["stake_cards_json"]:
        game.update(json.loads(row["stake_cards_json"]))
    elif row["inviter_gift"] is not None and row["status"] in ("pending", "active", "won", "draw"):
        async with db.execute(GIFT_FIELDS + " WHERE g.serial_number IN (?,?)",
                              (row["inviter_gift"], row["invitee_gift"])) as cursor:
            cards = {gift["serial_number"]: gift_card(gift) for gift in await cursor.fetchall()}
        for side in ("inviter", "invitee"):
            game[f"{side}_gift_card"] = cards.get(row[f"{side}_gift"])
    return game


async def lookup(db, uid: int, peer: int, game_id: str | None = None):
    pair = "(inviter=? AND invitee=? OR inviter=? AND invitee=?)"
    args = (uid, peer, peer, uid)
    fields = """*, (SELECT gift_name FROM user_gifts WHERE serial_number=mini_games.inviter_gift) AS inviter_gift_title,
        (SELECT gift_name FROM user_gifts WHERE serial_number=mini_games.invitee_gift) AS invitee_gift_title"""
    if game_id is not None:
        cur = await db.execute(f"SELECT {fields} FROM mini_games WHERE {pair} AND id=?", (*args, game_id))
    else:
        cur = await db.execute(f"""SELECT {fields} FROM mini_games WHERE {pair}
            ORDER BY status IN ('pending','active') DESC, rowid DESC LIMIT 1""", args)
    return await cur.fetchone()


async def available_gift(db, owner: int, serial: str, visible: bool, is_collectible):
    cur = await db.execute(
        AVAILABLE_GIFTS + " AND g.serial_number=?" + (" AND g.profile_hidden=0" if visible else ""),
        (owner, serial),
    )
    row = await cur.fetchone()
    if row is None or not is_collectible(row["upgrade_level"], row["attributes_json"]):
        raise HTTPException(409, "Ставка недоступна")
    await require_unlocked(db, serial)
    return row


def require_peer_id(uid: int, peer: int) -> None:
    if uid == peer or not 0 < peer < 2**63:
        raise HTTPException(404, "Мини-игра доступна только в личном чате с пользователем")


async def check_peer(db, uid: int, peer: int, is_service_account) -> None:
    require_peer_id(uid, peer)
    cur = await db.execute("SELECT 1 FROM accounts WHERE telegram_id=? AND is_banned=0", (peer,))
    if await cur.fetchone() is None:
        raise HTTPException(404, "Пользователь не найден")
    if await is_service_account(db, peer) or await is_service_account(db, uid):
        raise HTTPException(404, "Мини-игра доступна только в личном чате с пользователем")
    cur = await db.execute("""SELECT 1 FROM blocked_users WHERE
        (owner_telegram_id=? AND blocked_telegram_id=?) OR (owner_telegram_id=? AND blocked_telegram_id=?)""",
        (uid, peer, peer, uid),
    )
    if await cur.fetchone():
        raise HTTPException(403, "Этот пользователь недоступен для игры")


def register_routes(router, db_path, current_user, is_collectible, is_service_account, apply_gift_autosave, record_event):
    async def read_game(peer_id, authorization, game_id=None):
        uid = int((await current_user(authorization))["telegram_id"])
        require_peer_id(uid, peer_id)
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            row = await lookup(db, uid, peer_id, game_id)
            if row is not None and row["status"] in ("pending", "active"):
                now = int(time.time())
                if row["deadline"] <= now or row["message_id"] is None:
                    await db.execute("BEGIN IMMEDIATE")
                    await expire(db, now)
                    row = await lookup(db, uid, peer_id, row["id"])
                    if row["status"] in ("pending", "active") and row["message_id"] is None:
                        await create_game_message(db, record_event, row["id"], row["inviter"], row["invitee"], now)
                        row = await lookup(db, uid, peer_id, row["id"])
                    await db.commit()
            if row is None and game_id is not None:
                raise HTTPException(404, "Игра не найдена")
            return {"game": await public(db, row)}

    @router.get(PATH)
    async def get_game(peer_id: int, authorization: str | None = Header(default=None)):
        return await read_game(peer_id, authorization)

    @router.get(PATH + "/stakes")
    async def get_stakes(peer_id: int, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            await check_peer(db, uid, peer_id, is_service_account)
            result = {}
            for side, owner in (("mine", uid), ("opponent", peer_id)):
                visible = " AND g.profile_hidden=0" if side == "opponent" else ""
                cur = await db.execute(
                    AVAILABLE_GIFTS + visible + f" AND NOT EXISTS ({LOCKED % 'g.serial_number'}) ORDER BY g.id DESC",
                    (owner,),
                )
                result[side] = [
                    gift_card(row)
                    for row in await cur.fetchall()
                    if is_collectible(row["upgrade_level"], row["attributes_json"])
                ]
            return result

    @router.get(PATH + "/{game_id}")
    async def get_game_by_id(peer_id: int, game_id: str, authorization: str | None = Header(default=None)):
        return await read_game(peer_id, authorization, game_id)

    @router.post(PATH)
    async def invite(peer_id: int, payload: dict, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        mine, theirs = payload.get("my_gift"), payload.get("opponent_gift")
        if (mine is None) != (theirs is None) or (
            mine is not None and (not isinstance(mine, str) or not isinstance(theirs, str)
                                  or not 1 <= len(mine) <= 64 or not 1 <= len(theirs) <= 64 or mine == theirs)
        ):
            raise HTTPException(400, "Выберите по одному NFT или игру без ставки")
        try:
            game_id = str(UUID(str(payload["id"])))
        except (ValueError, KeyError):
            raise HTTPException(400, "Некорректный идентификатор приглашения")
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            await expire(db, now)
            await check_peer(db, uid, peer_id, is_service_account)
            previous = await lookup(db, uid, peer_id, game_id)
            if previous is not None and (previous["inviter"], previous["inviter_gift"], previous["invitee_gift"]) == (uid, mine, theirs):
                await db.commit()
                return {"game": await public(db, previous)}
            cur = await db.execute("SELECT 1 FROM mini_games WHERE id=?", (game_id,))
            if await cur.fetchone():
                raise HTTPException(409, "Приглашение уже существует")
            cur = await db.execute("""SELECT 1 FROM mini_games
                WHERE (status='active' AND (inviter IN (?,?) OR invitee IN (?,?)))
                   OR (status='pending' AND (inviter=? OR (inviter=? AND invitee=?)))""",
                (uid, peer_id, uid, peer_id, uid, peer_id, uid))
            if await cur.fetchone():
                raise HTTPException(409, "У одного из игроков уже есть приглашение или активная игра")
            stake_cards = None
            if mine is not None:
                my_card = await available_gift(db, uid, mine, False, is_collectible)
                their_card = await available_gift(db, peer_id, theirs, True, is_collectible)
                stake_cards = json.dumps({
                    "inviter_gift_card": gift_card(my_card),
                    "invitee_gift_card": gift_card(their_card),
                })
            await db.execute("""INSERT INTO mini_games(id,inviter,invitee,inviter_gift,invitee_gift,deadline,stake_cards_json)
                VALUES(?,?,?,?,?,?,?)""", (game_id, uid, peer_id, mine, theirs, now + TURN_SECONDS, stake_cards))
            await create_game_message(db, record_event, game_id, uid, peer_id, now)
            row = await lookup(db, uid, peer_id, game_id)
            await db.commit()
            return {"game": await public(db, row)}

    @router.post(PATH + "/{game_id}")
    async def play(peer_id: int, game_id: str, payload: dict, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        require_peer_id(uid, peer_id)
        action = payload.get("action")
        if action not in ("accept", "cancel", "move") or type(payload.get("version")) is not int:
            raise HTTPException(400, "Некорректное действие")
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            await expire(db, now)
            row = await lookup(db, uid, peer_id, game_id)
            if row is None:
                raise HTTPException(404, "Игра не найдена")
            status = row["status"]
            if status not in ("pending", "active") or row["version"] != payload["version"]:
                await db.commit()
                return {"game": await public(db, row)}
            if action == "cancel" and status == "pending":
                await db.execute("UPDATE mini_games SET status='cancelled',version=version+1 WHERE id=?", (game_id,))
            elif action == "accept" and status == "pending" and uid == row["invitee"]:
                await check_peer(db, uid, peer_id, is_service_account)
                cur = await db.execute("""SELECT 1 FROM mini_games WHERE status='active'
                    AND (inviter IN (?,?) OR invitee IN (?,?))""", (uid, peer_id, uid, peer_id))
                if await cur.fetchone():
                    raise HTTPException(409, "У одного из игроков уже есть активная игра")
                if row["inviter_gift"] is not None:
                    await available_gift(db, row["inviter"], row["inviter_gift"], False, is_collectible)
                    await available_gift(db, uid, row["invitee_gift"], True, is_collectible)
                    await db.executemany("INSERT INTO mini_game_stakes VALUES(?,?)", (
                        (row["inviter_gift"], game_id), (row["invitee_gift"], game_id),
                    ))
                await db.execute("""UPDATE mini_games SET status='active',turn=inviter,
                    deadline=?,version=version+1 WHERE id=?""", (now + TURN_SECONDS, game_id))
            elif action == "move" and status == "active" and uid == row["turn"]:
                await move(db, row, uid, peer_id, payload.get("cell"), now, apply_gift_autosave)
            else:
                raise HTTPException(409, "Действие недоступно")
            updated = await lookup(db, uid, peer_id, game_id)
            await db.commit()
            return {"game": await public(db, updated)}


async def move(db, row, uid: int, peer: int, cell, now: int, apply_gift_autosave) -> None:
    board = row["board"]
    if type(cell) is not int or not 0 <= cell < 9 or board[cell] != ".":
        raise HTTPException(409, "Клетка недоступна")
    mine = uid == row["inviter"]
    mark = "X" if mine else "O"
    board = board[:cell] + mark + board[cell + 1:]
    won = any(all(board[pos] == mark for pos in line) for line in WINNING_LINES)
    status = "won" if won else "active" if "." in board else "draw"
    game_id = row["id"]
    if status != "active":
        await db.execute("DELETE FROM mini_game_stakes WHERE game_id=?", (game_id,))
    if won and row["inviter_gift"] is not None:
        losing_gift = row["invitee_gift"] if mine else row["inviter_gift"]
        cur = await db.execute("""UPDATE user_gifts
            SET owner_telegram_id=?
            WHERE serial_number=? AND owner_telegram_id=? RETURNING gift_name""", (uid, losing_gift, peer))
        gift = await cur.fetchone()
        if gift is None:
            raise HTTPException(409, "Подарок больше не принадлежит сопернику")
        await apply_gift_autosave(db, losing_gift, uid, peer)
        await db.execute("""INSERT INTO gift_transactions
            (event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at)
            VALUES('mini_game',?,?,?,?,?)""", (losing_gift, gift[0], peer, uid, now))
    await db.execute("""UPDATE mini_games SET board=?,status=?,turn=?,winner=?,deadline=?,
        version=version+1 WHERE id=?""",
        (board, status, peer if status == "active" else None, uid if won else None,
         now + TURN_SECONDS if status == "active" else now, game_id),
    )
