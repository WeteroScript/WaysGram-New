"""Sticker lookup distinguishes a missing pack from Telegram/API errors."""

from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetStickerSet
from fastapi import FastAPI
import httpx

import sticker_packs


class StickerLookupErrorsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = FastAPI()
        self.bot = SimpleNamespace(get_sticker_set=AsyncMock())
        sticker_packs.register_routes(
            app, AsyncMock(return_value={"telegram_id": 1}),
            lambda: self.bot, AsyncMock(), AsyncMock(),
        )
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))

    async def test_real_link_slug_uses_telegram_lookup(self):
        self.bot.get_sticker_set.return_value = SimpleNamespace(
            name="abezyano", title="манке брадки 2 @usebanana", sticker_type="regular",
            stickers=[SimpleNamespace(
                file_unique_id="example_key", file_id="private_file", emoji="🐵",
                width=512, height=512, file_size=2048, is_video=False, is_animated=True,
            )],
        )
        response = await self.client.get("/api/sticker-packs/abezyano")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stickers"][0]["format"], "tgs")
        self.assertNotIn("private_file", response.text)
        self.bot.get_sticker_set.assert_awaited_once_with(name="abezyano")

    async def test_only_confirmed_missing_pack_gets_not_found(self):
        for reason, expected in (
            ("Bad Request: STICKERSET_INVALID", (404, "STICKERSET_INVALID")),
            ("Bad Request: sticker set not found", (404, "STICKERSET_INVALID")),
            ("Bad Request: upstream rejected this request", (502, "STICKERSET_UNAVAILABLE")),
        ):
            with self.subTest(reason=reason):
                self.bot.get_sticker_set.side_effect = TelegramBadRequest(
                    method=GetStickerSet(name="abezyano"), message=reason,
                )
                response = await self.client.get("/api/sticker-packs/abezyano")
                self.assertEqual((response.status_code, response.json()["detail"]), expected)

    async def test_network_failure_does_not_claim_pack_missing(self):
        self.bot.get_sticker_set.side_effect = TimeoutError()
        response = await self.client.get("/api/sticker-packs/abezyano")
        self.assertEqual((response.status_code, response.json()["detail"]), (502, "STICKERSET_UNAVAILABLE"))
