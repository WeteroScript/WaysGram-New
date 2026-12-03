"""WaysGram collectible crafting with explicitly configured ingredient chances."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
import time
from collections import Counter

import aiosqlite
from fastapi import Header, HTTPException

import gift_model_fallbacks
import gift_upgrades
import mini_games

SERIAL = re.compile(r"WG-[A-F0-9]{12}")
RULE_PATH = "/api/admin/telegram-gifts/{gift_id}/crafting"
CRAFT_PATH = "/api/gifts/craft/{serial}"
# Matches the default attribute inheritance matrix in Android's MessagesController.
DEFAULT_INHERITANCE = ((90,), (80, 200), (70, 190, 460), (60, 180, 450, 1000))
AVAILABLE = """
    SELECT g.*, n.unique_num
    FROM user_gifts g LEFT JOIN gift_unique_numbers n ON n.serial_number=g.serial_number
    WHERE g.owner_telegram_id=? AND g.telegram_gift_id=? AND g.upgrade_level>0
      AND NOT EXISTS (SELECT 1 FROM gift_market_listings l WHERE
                      l.serial_number=g.serial_number AND l.status='active')
      AND NOT EXISTS (SELECT 1 FROM gift_collectible_auctions a WHERE
                      a.serial_number=g.serial_number AND a.status='active')
      AND NOT EXISTS (""" + mini_games.LOCKED % "g.serial_number" + ")"


async def init_storage(db, schema: str) -> None:
    await db.execute(f"""CREATE TABLE IF NOT EXISTS {schema}.gift_crafting_rules(
        gift_id TEXT PRIMARY KEY, chance_permille INTEGER NOT NULL CHECK(chance_permille BETWEEN 1 AND 1000),
        min_age_seconds INTEGER NOT NULL CHECK(min_age_seconds>=0), inheritance_json TEXT NOT NULL
    )""")


def unpack(raw):
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def eligible_at(attributes, acquired_at: int, min_age: int) -> int:
    traits = gift_upgrades.traits_of(attributes)
    if not gift_upgrades.is_current_traits(traits) or attributes.get("crafted") or attributes.get("refunded"):
        return 0
    rolled = traits.get("rolled_at")
    return max(1, (rolled if type(rolled) is int and rolled > 0 else acquired_at) + min_age)


def validate_serial(value: str) -> None:
    if not SERIAL.fullmatch(value):
        raise HTTPException(400, "Некорректный номер подарка")


async def collection_rule(db, serial: str, uid: int):
    cur = await db.execute("""SELECT g.telegram_gift_id,r.chance_permille,r.min_age_seconds,r.inheritance_json
        FROM user_gifts g LEFT JOIN gift_crafting_rules r ON r.gift_id=g.telegram_gift_id
        WHERE g.serial_number=? AND g.owner_telegram_id=?""", (serial, uid))
    rule = await cur.fetchone()
    if rule is None:
        raise HTTPException(404, "Подарок не найден")
    if rule["chance_permille"] is None:
        raise HTTPException(409, "Для этой коллекции крафт пока недоступен")
    return rule


def attribute_identity(row, kind):
    if kind == "pattern" and row.get("document_id"):
        return str(row["document_id"])
    return str(row.get("name") or "").strip().casefold()


async def collection_models(db, gift_id: str):
    bundled_models = gift_model_fallbacks.craft_models(gift_id)
    if bundled_models:
        return bundled_models
    cur = await db.execute("""SELECT kind,position,name,document_id,rarity,permille,
        center_color,edge_color,pattern_color,text_color
        FROM telegram_mtproto_gift_attributes WHERE gift_id=? AND is_available=1
        AND kind='craft_model' AND document_id<>0 AND name<>'' ORDER BY position""", (gift_id,))
    return [dict(row) for row in await cur.fetchall()]


async def collect_pool(db, gift_id: str):
    cur = await db.execute("""SELECT kind,position,name,document_id,rarity,permille,
        center_color,edge_color,pattern_color,text_color
        FROM telegram_mtproto_gift_attributes WHERE gift_id=? AND is_available=1
        AND kind IN ('pattern','backdrop') ORDER BY kind,position""", (gift_id,))
    pool = {"craft_model": await collection_models(db, gift_id), "pattern": [], "backdrop": []}
    for record in await cur.fetchall():
        row = dict(record)
        if row["name"] and (row["kind"] == "backdrop" or row["document_id"]):
            pool[row["kind"]].append(row)
    if not all(pool.values()):
        raise HTTPException(409, "Атрибуты для крафта ещё не загружены")
    return pool


def inheritance(pool, ingredients, rates):
    results = {}
    for kind in ("pattern", "backdrop"):
        candidates = {attribute_identity(row, kind): row for row in pool[kind]}
        names = {row["name"].strip().casefold(): key for key, row in candidates.items()}
        counts = Counter()
        for ingredient in ingredients:
            trait = gift_upgrades.traits_of(unpack(ingredient["attributes_json"]))[kind]
            identity = attribute_identity(trait, kind)
            if identity not in candidates and not trait.get("document_id"):
                identity = names.get(str(trait.get("name") or "").strip().casefold())
            if identity in candidates:
                counts[identity] += 1
        results[kind] = [(candidates[key], rates[count - 1]) for key, count in counts.items()]
        if sum(chance for _, chance in results[kind]) > 1000:
            raise HTTPException(409, "Некорректные вероятности наследования")
    return results


def draw_slot(candidates, inherited):
    if inherited:
        roll = secrets.randbelow(1000)
        for row, chance in inherited:
            if roll < chance:
                return row
            roll -= chance
    remaining = [row for row in candidates if all(row is not option for option, _ in inherited)]
    return gift_upgrades._pick_row(remaining or candidates)


async def select_ingredients(db, uid, serial, body, now):
    serials = body.get("serials")
    if (not isinstance(serials, list) or not 1 <= len(serials) <= 4 or serials[0] != serial
            or any(not isinstance(item, str) or not SERIAL.fullmatch(item) for item in serials)
            or len(set(serials)) != len(serials)):
        raise HTTPException(400, "Выберите от одного до четырёх разных подарков одной коллекции")
    rule = await collection_rule(db, serial, uid)
    gift_id = rule["telegram_gift_id"]
    placeholders = ",".join("?" for _ in serials)
    cur = await db.execute(AVAILABLE + f" AND g.serial_number IN ({placeholders})", (uid, gift_id, *serials))
    by_serial = {row["serial_number"]: row for row in await cur.fetchall()}
    if len(by_serial) != len(serials):
        raise HTTPException(409, "Один из подарков недоступен для крафта")
    ingredients = [by_serial[item] for item in serials]
    for row in ingredients:
        ready = eligible_at(unpack(row["attributes_json"]), row["acquired_at"], rule["min_age_seconds"])
        if not ready or ready > now:
            raise HTTPException(409, "Один из подарков пока нельзя использовать для крафта")
    pool = await collect_pool(db, gift_id)
    matrix = json.loads(rule["inheritance_json"])
    inherited = inheritance(pool, ingredients, matrix[len(ingredients)-1])
    preview = {
        "chance_permille": min(1000, len(ingredients) * rule["chance_permille"]),
        "inheritance": {kind: [{"name": row["name"], "chance_permille": chance} for row, chance in options]
                        for kind, options in inherited.items()},
        "models": [row["name"] for row in pool["craft_model"]],
    }
    preview["revision"] = hashlib.sha256(json.dumps(
        [preview, pool, list(rule), [[row["id"], row["serial_number"], row["attributes_json"]]
                                     for row in ingredients]],
        ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()
    return ingredients, pool, inherited, preview


async def update_attachments(db, serial, changes):
    cur = await db.execute("SELECT message_id,attributes_json FROM message_gifts WHERE serial_number=?", (serial,))
    values = [(json.dumps({**unpack(raw), **changes}, ensure_ascii=False), message_id)
              for message_id, raw in await cur.fetchall()]
    await db.executemany("UPDATE message_gifts SET attributes_json=? WHERE message_id=?", values)


async def complete_craft(db, uid, ingredients, pool, inherited, won, now, assign_unique_number, record_event):
    first = ingredients[0]
    serial = first["serial_number"]
    result = {"status": "failed", "serial_number": serial}
    if won:
        selected = {
            "model": gift_upgrades._pick_row(pool["craft_model"]),
            "pattern": draw_slot(pool["pattern"], inherited["pattern"]),
            "backdrop": draw_slot(pool["backdrop"], inherited["backdrop"]),
        }
        traits = {
            "version": gift_upgrades.TRAITS_VERSION, "rolled_at": now,
            "roll_source": "craft", "strict_artwork": True,
            **{kind: gift_upgrades._live_traits(row, kind, len(pool["craft_model" if kind == "model" else kind]))
               for kind, row in selected.items()},
        }
        traits["rarity"] = gift_upgrades._rarest(traits[kind]["rarity"] for kind in selected)
        attrs = {"crafted": True, "upgrade_level": 1, "collectible_traits": traits}
        # Telegram reuses the first collectible identifier for a successful craft.
        await db.execute("""UPDATE user_gifts SET attributes_json=?,acquired_at=?,profile_worn=0,
            profile_pinned=0,profile_order=NULL WHERE id=?""",
            (json.dumps(attrs, ensure_ascii=False), now, first["id"]))
        await update_attachments(db, serial, attrs)
        gift_key, _ = gift_upgrades.pool_for_gift(first["telegram_gift_id"], first["gift_name"])
        number = await assign_unique_number(db, serial, gift_key or first["telegram_gift_id"], now)
        result = {"status": "crafted", "serial_number": serial, "unique_num": number, "traits": traits}
    for row in ingredients[1:] if won else ingredients:
        consumed_serial = row["serial_number"]
        await update_attachments(db, consumed_serial, {"craft_consumed_at": now})
        await db.execute("DELETE FROM user_gifts WHERE id=?", (row["id"],))
        await db.execute("""INSERT INTO gift_transactions
            (event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at)
            VALUES('craft_consumed',?,?,?,0,?)""", (consumed_serial, row["gift_name"], uid, now))
    cursor = await db.execute("""INSERT INTO messages
        (sender_telegram_id,recipient_telegram_id,body,created_at) VALUES(?,?,?,?)""",
        (uid, uid, "Подарок создан крафтом" if won else "Крафт не удался. Ингредиенты израсходованы.", now))
    message_id = int(cursor.lastrowid)
    if won:
        await db.execute("""INSERT INTO message_gifts
            (message_id,serial_number,gift_name,telegram_gift_id,upgrade_level,attributes_json)
            VALUES(?,?,?,?,1,?)""",
            (message_id, serial, first["gift_name"], first["telegram_gift_id"], json.dumps(attrs, ensure_ascii=False)))
        await db.execute("""INSERT INTO gift_transactions
            (event_type,serial_number,gift_name,from_telegram_id,to_telegram_id,created_at,message_id)
            VALUES('crafted',?,?,?,?,?,?)""", (serial, first["gift_name"], uid, uid, now, message_id))
    await record_event(db, "dm", message_id, "new_message", uid, user_a=uid, user_b=uid)
    return {**result, "message_id": message_id}


async def collection_metadata(database_path, provider, gift_id: str):
    models = gift_model_fallbacks.craft_models(gift_id)
    if models:
        if provider is not None:
            async with aiosqlite.connect(database_path) as db:
                db.row_factory = aiosqlite.Row
                try:
                    await collect_pool(db, gift_id)
                except HTTPException:
                    await asyncio.wait_for(provider.attributes(database_path, gift_id, refresh=True), timeout=20)
        return {"source": "bundled", "models": models, "attribute_permilles": DEFAULT_INHERITANCE,
                "market_sample_count": 0, "market_sample_with_chance": 0}
    if provider is None:
        raise HTTPException(503, "Каталог Telegram недоступен")
    return await asyncio.wait_for(provider.crafting_metadata(database_path, gift_id), timeout=25)


async def configure_collection(database_path, provider, gift_id: str, chance, min_age):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", gift_id) or int(gift_id) >= 2**63:
        raise HTTPException(400, "Некорректный идентификатор коллекции")
    if type(chance) is not int or not 1 <= chance <= 1000 or type(min_age) is not int or not 0 <= min_age <= 2**31 - 1:
        raise HTTPException(400, "Укажите шанс в промилле и минимальный возраст подарка в секундах")
    try:
        metadata = await collection_metadata(database_path, provider, gift_id)
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(502, "Не удалось получить данные крафта Telegram") from error
    if metadata["source"] not in ("full", "bundled") or not metadata["models"] or not metadata["attribute_permilles"]:
        raise HTTPException(409, "Telegram ещё не предоставил полный набор данных для этой коллекции")
    async with aiosqlite.connect(database_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        await collect_pool(db, gift_id)
        await db.execute("""INSERT INTO gift_crafting_rules VALUES(?,?,?,?)
            ON CONFLICT(gift_id) DO UPDATE SET chance_permille=excluded.chance_permille,
            min_age_seconds=excluded.min_age_seconds,inheritance_json=excluded.inheritance_json""",
            (gift_id, chance, min_age, json.dumps(metadata["attribute_permilles"])))
        await db.commit()
    return {"gift_id": gift_id, "chance_permille": chance, "min_age_seconds": min_age}


def register_routes(router, db_path, current_user, is_admin, gift_provider, assign_unique_number,
                    idempotency_descriptor, idempotency_lookup, idempotency_store, record_event):
    @router.put(RULE_PATH)
    async def configure(gift_id: str, payload: dict, authorization: str | None = Header(default=None)):
        if not is_admin(await current_user(authorization)):
            raise HTTPException(403, "Требуются права администратора")
        return await configure_collection(db_path(), gift_provider(), gift_id,
                                          payload.get("chance_permille"), payload.get("min_age_seconds"))

    @router.delete(RULE_PATH)
    async def disable(gift_id: str, authorization: str | None = Header(default=None)):
        if not is_admin(await current_user(authorization)):
            raise HTTPException(403, "Требуются права администратора")
        async with aiosqlite.connect(db_path()) as db:
            await db.execute("DELETE FROM gift_crafting_rules WHERE gift_id=?", (gift_id,))
            await db.commit()
        return {"enabled": False}

    @router.get(CRAFT_PATH)
    async def choices(serial: str, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        validate_serial(serial)
        now = int(time.time())
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            rule = await collection_rule(db, serial, uid)
            gift_id = rule["telegram_gift_id"]
            pool = await collect_pool(db, gift_id)
            cur = await db.execute(AVAILABLE + " ORDER BY g.id DESC", (uid, gift_id))
            gifts = []
            for row in await cur.fetchall():
                attributes = unpack(row["attributes_json"])
                ready = eligible_at(attributes, row["acquired_at"], rule["min_age_seconds"])
                if ready and ready <= now:
                    traits = gift_upgrades.traits_of(attributes)
                    backdrop = traits["backdrop"]
                    for candidate in pool["backdrop"]:
                        if attribute_identity(candidate, "backdrop") == attribute_identity(backdrop, "backdrop"):
                            backdrop["backdrop_id"] = candidate["position"] + 1
                            break
                    pattern = traits["pattern"]
                    if not pattern.get("document_id"):
                        for candidate in pool["pattern"]:
                            if candidate["name"].strip().casefold() == pattern["name"].strip().casefold():
                                pattern["document_id"] = candidate["document_id"]
                                break
                    gifts.append({"serial_number": row["serial_number"], "title": row["gift_name"],
                                  "unique_num": row["unique_num"], "chance_permille": rule["chance_permille"],
                                  "model": gift_upgrades.traits_of(attributes)["model"]["name"],
                                  "id": row["id"], "gift_name": row["gift_name"], "telegram_gift_id": gift_id,
                                  "owner_id": uid, "acquired_at": row["acquired_at"], "upgrade_level": row["upgrade_level"],
                                  "purchase_price": row["purchase_price"], "attributes": attributes,
                                  "can_craft_at": ready, "craft_chance_permille": rule["chance_permille"]})
            if not any(item["serial_number"] == serial for item in gifts):
                raise HTTPException(409, "Этот подарок пока нельзя использовать для крафта")
            return {"gifts": gifts, "attribute_permilles": json.loads(rule["inheritance_json"]),
                    "models": [{"name": row["name"], "document_id": row["document_id"], "permille": row["permille"],
                                "rarity": row["rarity"]}
                               for row in pool["craft_model"]]}

    @router.post(CRAFT_PATH + "/preview")
    async def preview(serial: str, payload: dict, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        validate_serial(serial)
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN")
            _, _, _, result = await select_ingredients(db, uid, serial, payload, int(time.time()))
            return result

    @router.post(CRAFT_PATH)
    async def craft(serial: str, payload: dict, authorization: str | None = Header(default=None),
                    key: str | None = Header(default=None, alias="Idempotency-Key")):
        uid = int((await current_user(authorization))["telegram_id"])
        validate_serial(serial)
        scope = "/api/gifts/craft/" + serial
        descriptor = idempotency_descriptor(scope, payload, key)
        revision = payload.get("revision")
        if descriptor is None or not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise HTTPException(400, "Подтвердите показанный предпросмотр крафта")
        async with aiosqlite.connect(db_path()) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            prior = await idempotency_lookup(db, uid, scope, descriptor, now)
            if prior is not None:
                return prior
            ingredients, pool, inherited, preview = await select_ingredients(db, uid, serial, payload, now)
            if not hmac.compare_digest(preview["revision"], revision):
                raise HTTPException(409, "Данные крафта изменились. Откройте предпросмотр снова")
            won = secrets.randbelow(1000) < preview["chance_permille"]
            result = await complete_craft(db, uid, ingredients, pool, inherited, won, now,
                                          assign_unique_number, record_event)
            await idempotency_store(db, uid, scope, descriptor, result, now)
            await db.commit()
            return result
