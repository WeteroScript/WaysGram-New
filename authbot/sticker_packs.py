"""Authenticated access to public Telegram sticker and custom emoji packs."""

import asyncio
import hashlib
import re
import time

from aiogram.exceptions import TelegramBadRequest
from fastapi import Header, HTTPException, Response

PACK_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
FILE_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
MAX_CACHED_PACKS = 128
CACHE_SECONDS = 300


def sticker_extension(sticker):
    return "webm" if sticker.is_video else "tgs" if sticker.is_animated else "webp"


def register_routes(router, current_user, bot_provider, fetch_sticker, store_document):
    cache = {}
    lock = asyncio.Lock()

    async def pack(name):
        if not PACK_NAME.fullmatch(name):
            raise HTTPException(400, "STICKERSET_INVALID")
        key = name.lower()
        async with lock:
            cached = cache.get(key)
            if cached and cached[0] > time.monotonic():
                return cached[1]
        bot = bot_provider()
        if bot is None:
            raise HTTPException(503, "STICKERSET_UNAVAILABLE")
        try:
            result = await asyncio.wait_for(bot.get_sticker_set(name=name), timeout=12)
        except TelegramBadRequest as exc:
            reason = exc.message.upper()
            if "STICKERSET_INVALID" in reason or "STICKER SET NOT FOUND" in reason:
                raise HTTPException(404, "STICKERSET_INVALID") from None
            raise HTTPException(502, "STICKERSET_UNAVAILABLE") from None
        except Exception:
            raise HTTPException(502, "STICKERSET_UNAVAILABLE") from None
        if result.sticker_type not in ("regular", "custom_emoji"):
            raise HTTPException(400, "STICKERSET_INVALID")
        async with lock:
            if len(cache) >= MAX_CACHED_PACKS:
                cache.pop(next(iter(cache)))
            cache[key] = (time.monotonic() + CACHE_SECONDS, result)
        return result

    @router.get("/api/sticker-packs/{name}")
    async def get_sticker_pack(name: str, authorization: str | None = Header(default=None)):
        await current_user(authorization)
        result = await pack(name)
        return {
            "name": result.name,
            "title": result.title,
            "custom_emoji": result.sticker_type == "custom_emoji",
            "stickers": [{
                "key": sticker.file_unique_id,
                "emoji": sticker.emoji or "",
                "width": sticker.width,
                "height": sticker.height,
                "size": sticker.file_size,
                "format": sticker_extension(sticker),
            } for sticker in result.stickers if FILE_KEY.fullmatch(sticker.file_unique_id)],
        }

    async def download(name, file_key):
        result = await pack(name)
        sticker = next((item for item in result.stickers if item.file_unique_id == file_key), None)
        if sticker is None:
            raise HTTPException(404, "STICKER_INVALID")
        extension = sticker_extension(sticker)
        mime = {"tgs": "application/x-tgsticker", "webm": "video/webm", "webp": "image/webp"}[extension]
        try:
            data, mime = await fetch_sticker(bot_provider(), sticker.file_id, mime)
        except Exception:
            raise HTTPException(502, "STICKERSET_UNAVAILABLE") from None
        return sticker, extension, data, mime

    @router.get("/api/sticker-packs/{name}/{file_key}")
    async def get_sticker(name: str, file_key: str, authorization: str | None = Header(default=None)):
        await current_user(authorization)
        _, _, data, mime = await download(name, file_key)
        return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})

    @router.post("/api/sticker-packs/{name}/{file_key}/media", status_code=201)
    async def prepare_sticker(name: str, file_key: str, authorization: str | None = Header(default=None)):
        uid = int((await current_user(authorization))["telegram_id"])
        sticker, extension, data, mime = await download(name, file_key)
        digest = hashlib.sha256(f"telegram-sticker:{uid}:{file_key}".encode()).hexdigest()[:32]
        return await store_document(uid, data, mime, "." + extension, "sticker." + extension, "sticker", {
            "width": sticker.width, "height": sticker.height, "emoji": sticker.emoji or "",
            "sticker_set": name.lower(),
        }, asset_id=digest)
