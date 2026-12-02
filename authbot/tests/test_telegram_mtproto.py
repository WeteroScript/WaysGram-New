from __future__ import annotations

import asyncio
import sqlite3
import db_split

import aiosqlite
from pathlib import Path
from types import SimpleNamespace
from io import BytesIO

from PIL import Image

from messenger_api import init_messenger_storage
from telegram_mtproto import TelegramMTProtoGiftCatalog, _gift_display_name


class DocumentAttributeSticker:
    def __init__(self, alt: str, short_name: str):
        self.alt = alt
        self.stickerset = SimpleNamespace(short_name=short_name)


class DocumentAttributeImageSize:
    def __init__(self, w: int, h: int):
        self.w = w
        self.h = h


class FakeMTProtoClient:
    def __init__(self):
        document = SimpleNamespace(
            id=9001,
            dc_id=2,
            size=1024,
            mime_type="image/webp",
            attributes=[
                DocumentAttributeSticker("🎁", "GiftSet"),
                DocumentAttributeImageSize(512, 512),
            ],
        )
        self.gift = SimpleNamespace(
            id=123456789,
            title="WaysGram catalog test gift",
            sticker=document,
            stars=25,
            limited=True,
            sold_out=False,
            birthday=False,
            require_premium=True,
            limited_per_user=True,
            peer_color_available=True,
            auction=True,
            availability_remains=23,
            availability_total=100,
            availability_resale=5,
            convert_stars=5,
            first_sale_date=1700000000,
            last_sale_date=1700000100,
            upgrade_stars=100,
            resell_min_stars=30,
            released_by=None,
            per_user_total=2,
            per_user_remains=1,
            locked_until_date=1700000200,
            auction_slug="gift-auction-slug",
            gifts_per_round=50,
            auction_start_date=1700000300,
            upgrade_variants=8,
            background=SimpleNamespace(
                to_dict=lambda: {
                    "_": "StarGiftBackground",
                    "center_color": 111,
                    "edge_color": 222,
                }
            ),
        )
        self.requests = []
        self.download_calls = []
        self.gifts = [self.gift]
        self.not_modified = False

    async def __call__(self, request):
        self.requests.append(request)
        if self.not_modified and getattr(request, "hash", 0) != -1:
            return type("StarGiftsNotModified", (), {})()
        return SimpleNamespace(gifts=self.gifts)

    async def download_media(self, document, file=bytes):
        self.download_calls.append(document)
        return b"telegram-mtproto-sticker"



def test_plush_pepe_name_resolves_from_gift_id_and_normalized_slug() -> None:
    assert _gift_display_name("Telegram Gift 123", "", "5936013938331222567") == "Plush Pepe"
    assert _gift_display_name("Telegram Gift 123", "plush_pepe") == "Plush Pepe"


def test_mtproto_download_rehydrates_gift_documents_after_process_restart() -> None:
    async def scenario() -> None:
        client = FakeMTProtoClient()
        client.not_modified = True
        provider = TelegramMTProtoGiftCatalog(client)

        sticker, mime_type = await provider.download_sticker("123456789")

        assert sticker == b"telegram-mtproto-sticker"
        assert mime_type == "image/webp"
        assert [request.hash for request in client.requests] == [-1]
        assert "123456789" in provider._gifts

    asyncio.run(scenario())


def test_mtproto_preview_returns_raw_animation_when_still_thumbnails_fail() -> None:
    class Thumb:
        w = 256
        h = 256

    class AnimatedClient:
        def __init__(self):
            self.calls = []

        async def download_media(self, document, file=bytes, thumb=None):
            self.calls.append(thumb)
            if thumb is not None:
                return b"not an image"
            return b"raw-tgs-animation"

    async def scenario() -> None:
        client = AnimatedClient()
        document = SimpleNamespace(
            id=9002,
            dc_id=2,
            size=32,
            mime_type="application/x-tgsticker",
            attributes=[
                DocumentAttributeSticker("🎁", "PlushPepe"),
                type("DocumentAttributeAnimated", (), {})(),
            ],
            thumbs=[Thumb()],
        )
        gift = SimpleNamespace(id=123456790, sticker=document)
        provider = TelegramMTProtoGiftCatalog(client)
        provider._gifts["123456790"] = gift

        content, mime_type = await provider.download_sticker_preview("123456790")
        assert content == b"raw-tgs-animation"
        assert mime_type == "application/x-tgsticker"
        assert client.calls == [document.thumbs[0], None]

    asyncio.run(scenario())


def test_mtproto_preview_falls_back_to_a_smaller_valid_thumbnail() -> None:
    class Thumb:
        def __init__(self, width: int, height: int):
            self.w = width
            self.h = height

    large = Thumb(512, 512)
    small = Thumb(96, 96)
    image_buffer = BytesIO()
    Image.new("RGB", (8, 8), (90, 120, 160)).save(image_buffer, format="PNG")
    png = image_buffer.getvalue()

    class ThumbnailClient:
        def __init__(self):
            self.calls = []

        async def download_media(self, document, file=bytes, thumb=None):
            self.calls.append(thumb)
            return b"not an image" if thumb is large else png

    async def scenario() -> None:
        client = ThumbnailClient()
        document = SimpleNamespace(
            mime_type="video/webm",
            attributes=[DocumentAttributeSticker("🎁", "PlushPepe")],
            thumbs=[large, small],
        )
        gift = SimpleNamespace(id=123456789, sticker=document)
        provider = TelegramMTProtoGiftCatalog(client)
        provider._gifts["123456789"] = gift

        content, mime_type = await provider.download_sticker_preview("123456789")
        assert content == png
        assert mime_type == "image/png"
        assert client.calls == [large, small]

    asyncio.run(scenario())


def test_mtproto_gift_name_uses_human_readable_sticker_pack_name(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        async with aiosqlite.connect(database) as db:
            await db.execute("CREATE TABLE user_gifts (id INTEGER PRIMARY KEY, serial_number TEXT)")
            await db.execute("CREATE TABLE gift_transactions (serial_number TEXT)")
            await db.commit()
        await init_messenger_storage(database)
        client = FakeMTProtoClient()
        client.gift.title = "Telegram Gift 123"
        client.gift.sticker.attributes[0].stickerset.short_name = "PlushPepe"
        provider = TelegramMTProtoGiftCatalog(client)

        await provider.sync(database)
        with db_split.sqlite_connect(database) as db:
            row = db.execute(
                "SELECT title,sticker_set_name FROM telegram_mtproto_gift_catalog WHERE gift_id='123456789'"
            ).fetchone()
        assert row == ("Plush Pepe", "PlushPepe")

    asyncio.run(scenario())


def test_mtproto_gift_catalog_persists_flags_and_downloads_sticker(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        # init_messenger_storage is normally called after Store.init() in bot.py.
        # These two base tables satisfy its legacy gift-serial migration in isolation.
        async with aiosqlite.connect(database) as db:
            await db.execute(
                "CREATE TABLE user_gifts (id INTEGER PRIMARY KEY, serial_number TEXT)"
            )
            await db.execute("CREATE TABLE gift_transactions (serial_number TEXT)")
            await db.commit()
        await init_messenger_storage(database)
        client = FakeMTProtoClient()
        provider = TelegramMTProtoGiftCatalog(client)

        result = await provider.sync(database)
        assert result["source"] == "telegram_mtproto"
        assert result["gift_count"] == 1
        assert client.requests
        assert type(client.requests[0]).__name__ == "GetStarGiftsRequest"
        assert client.requests[0].hash == 0

        with db_split.sqlite_connect(database) as db:
            row = db.execute(
                """SELECT gift_id,title,stars,limited,sold_out,require_premium,
                          limited_per_user,auction,availability_remains,availability_total,
                          upgrade_stars,auction_slug,gifts_per_round,sticker_emoji,
                          sticker_document_id,sticker_mime_type
                   FROM telegram_mtproto_gift_catalog
                   WHERE COALESCE(is_waysgram,0)=0"""
            ).fetchone()
            sync_state = db.execute(
                "SELECT source,gift_count FROM telegram_gift_sync_state WHERE id=1"
            ).fetchone()
            auction_registry = db.execute(
                """SELECT gift_id,title,auction_slug,auction_start_date,gifts_per_round
                   FROM telegram_auction_gift_registry"""
            ).fetchone()

        assert row == (
            "123456789",
            "WaysGram catalog test gift",
            25,
            1,
            0,
            1,
            1,
            1,
            23,
            100,
            100,
            "gift-auction-slug",
            50,
            "🎁",
            9001,
            "image/webp",
        )
        assert sync_state == ("telegram_mtproto", 1)
        assert auction_registry == (
            "123456789", "WaysGram catalog test gift", "gift-auction-slug",
            1700000300, 50,
        )

        sticker, mime_type = await provider.download_sticker("123456789")
        assert sticker == b"telegram-mtproto-sticker"
        assert mime_type == "image/webp"
        assert len(client.download_calls) == 1

        # The process-local sticker cache avoids repeated MTProto downloads.
        second_sticker, second_mime = await provider.download_sticker("123456789")
        assert second_sticker == sticker
        assert second_mime == mime_type
        assert len(client.download_calls) == 1

    asyncio.run(scenario())



def test_mtproto_registry_records_only_started_auctions_and_is_append_only(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        database.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(database) as db:
            await db.execute(
                "CREATE TABLE user_gifts (id INTEGER PRIMARY KEY, serial_number TEXT)"
            )
            await db.execute("CREATE TABLE gift_transactions (serial_number TEXT)")
            await db.commit()
        await init_messenger_storage(database)

        client = FakeMTProtoClient()
        client.gift.auction_start_date = 2_000_000_000
        provider = TelegramMTProtoGiftCatalog(client)

        await provider.sync(database)
        with db_split.sqlite_connect(database) as db:
            assert db.execute(
                "SELECT COUNT(*) FROM telegram_auction_gift_registry"
            ).fetchone() == (0,)

        # An unchanged catalogue must not turn a future auction into
        # historical provenance.
        client.not_modified = True
        await provider.sync(database)
        with db_split.sqlite_connect(database) as db:
            assert db.execute(
                "SELECT COUNT(*) FROM telegram_auction_gift_registry"
            ).fetchone() == (0,)

        # A subsequent full sync reports that the auction has already started.
        client.gift.auction_start_date = 1_700_000_300
        client.not_modified = False
        await provider.sync(database)
        with db_split.sqlite_connect(database) as db:
            registry = db.execute(
                """SELECT gift_id,auction_slug,auction_start_date,gifts_per_round
                   FROM telegram_auction_gift_registry"""
            ).fetchone()
        assert registry == ("123456789", "gift-auction-slug", 1_700_000_300, 50)

        # Telegram can later omit the model from its live catalogue. The
        # availability flag changes, but historical auction provenance remains.
        client.not_modified = False
        client.gifts = []
        await provider.sync(database)
        with db_split.sqlite_connect(database) as db:
            availability = db.execute(
                "SELECT is_available FROM telegram_mtproto_gift_catalog WHERE gift_id='123456789'"
            ).fetchone()
            persisted = db.execute(
                "SELECT COUNT(*) FROM telegram_auction_gift_registry WHERE gift_id='123456789'"
            ).fetchone()
        assert availability == (0,)
        assert persisted == (1,)

    asyncio.run(scenario())


class _AttrRarity:
    def __init__(self, permille: int, kind: str = ""):
        self.permille = permille
        self._kind = kind


class StarGiftAttributeRarity:
    def __init__(self, permille: int = 0):
        self.permille = permille


class StarGiftAttributeRarityRare(StarGiftAttributeRarity):
    pass


class StarGiftAttributeModel:
    def __init__(self, name: str, document, rarity):
        self.name = name
        self.document = document
        self.rarity = rarity
        self.rarity_permille = getattr(rarity, "permille", 0)


class StarGiftAttributePattern(StarGiftAttributeModel):
    pass


class StarGiftAttributeBackdrop:
    def __init__(self, name: str, backdrop_id: int, center_color: int, edge_color: int,
                 pattern_color: int, text_color: int, rarity):
        self.name = name
        self.backdrop_id = backdrop_id
        self.center_color = center_color
        self.edge_color = edge_color
        self.pattern_color = pattern_color
        self.text_color = text_color
        self.rarity = rarity


def _attribute_document(document_id: int, mime_type: str = "application/x-tgsticker"):
    return SimpleNamespace(
        id=document_id,
        dc_id=2,
        size=2048,
        mime_type=mime_type,
        attributes=[DocumentAttributeSticker("🎁", "GiftSet")],
    )


class FakeAttributeClient:
    """MTProto client that knows one gift's official upgrade attributes."""

    def __init__(self, gift_id: int = 123456789):
        self.gift_id = gift_id
        self.requests = []
        self.downloads = []
        self.model_document = _attribute_document(7001)
        self.pattern_document = _attribute_document(7002)
        self.attributes = [
            StarGiftAttributeModel("Gucci Leap", self.model_document, StarGiftAttributeRarity(10)),
            StarGiftAttributeModel("Emerald Plush", _attribute_document(7003),
                                   StarGiftAttributeRarityRare(2)),
            StarGiftAttributePattern("Cheese", self.pattern_document, StarGiftAttributeRarity(5)),
            StarGiftAttributeBackdrop("Purple", 11, 11431086, 8669060, 4656199, 15977459,
                                      StarGiftAttributeRarity(10)),
        ]
        self.fail_attributes = False

    async def __call__(self, request):
        name = type(request).__name__
        self.requests.append(request)
        if name == "GetStarGiftsRequest":
            return SimpleNamespace(gifts=[])
        if name == "GetStarGiftUpgradeAttributesRequest":
            if self.fail_attributes:
                raise RuntimeError("Telegram rejected the attribute request")
            return SimpleNamespace(attributes=list(self.attributes))
        if name == "GetStarGiftUpgradePreviewRequest":
            return SimpleNamespace(sample_attributes=list(self.attributes[:1]))
        raise AssertionError(f"unexpected request {name}")

    async def download_media(self, document, file=bytes):
        self.downloads.append(document)
        return b"\x1f\x8b\x08" + bytes([document.id % 256]) * 32


async def _prepare_database(database: Path) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(database) as db:
        await db.execute("CREATE TABLE user_gifts (id INTEGER PRIMARY KEY, serial_number TEXT)")
        await db.execute("CREATE TABLE gift_transactions (serial_number TEXT)")
        await db.commit()
    await init_messenger_storage(database)


def test_mtproto_upgrade_attributes_are_stored_and_downloaded(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(client, database)

        rows = await provider.attributes(database, "123456789")
        kinds = [row["kind"] for row in rows]
        assert kinds == ["model", "model", "pattern", "backdrop"]
        assert rows[0]["name"] == "Gucci Leap"
        assert rows[0]["document_id"] == 7001
        assert rows[0]["mime_type"] == "application/x-tgsticker"
        assert rows[0]["permille"] == 10
        assert rows[1]["rarity"] == "rare"
        assert rows[3]["center_color"] == 11431086
        assert rows[3]["edge_color"] == 8669060

        content, mime_type = await provider.download_attribute(database, "123456789", 7002)
        assert content.startswith(b"\x1f\x8b\x08")
        assert mime_type == "application/x-tgsticker"
        # The animation is cached on disk, so the next request never touches Telegram.
        downloads = len(client.downloads)
        cached, cached_mime = await provider.download_attribute(database, "123456789", 7002)
        assert cached == content
        assert cached_mime == "image/x-tgsticker" or cached_mime == "application/x-tgsticker"
        assert len(client.downloads) == downloads
        assert (database.parent / "gift_assets" / "7002.bin").is_file()

        # The sync state names the set as complete and counts the animations per kind.
        state = await provider.attribute_sync_state(database, "123456789")
        assert state["source"] == "full"
        assert state["kinds"]["model"]["with_document"] == 2
        assert state["kinds"]["pattern"]["with_document"] == 1

        # A second read is served from the database: Telegram is asked only once.
        attribute_requests = [
            request for request in client.requests
            if type(request).__name__ == "GetStarGiftUpgradeAttributesRequest"
        ]
        await provider.attributes(database, "123456789")
        assert len(attribute_requests) == 1

    asyncio.run(scenario())


def test_mtproto_upgrade_attributes_fall_back_to_the_preview(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        client.fail_attributes = True
        provider = TelegramMTProtoGiftCatalog(client, database)

        rows = await provider.attributes(database, "123456789")

        assert [row["name"] for row in rows] == ["Gucci Leap"]
        assert [type(request).__name__ for request in client.requests] == [
            "GetStarGiftUpgradeAttributesRequest",
            "GetStarGiftUpgradePreviewRequest",
        ]
        # One sample of every kind is reported as such: that is what the client and the admin
        # panel have to see to tell a degraded catalog from a gift with a single model.
        state = await provider.attribute_sync_state(database, "123456789")
        assert state["source"] == "sample"

    asyncio.run(scenario())


def test_mtproto_sold_out_gift_artwork_comes_from_its_model_document(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient(gift_id=5936013938331222567)
        provider = TelegramMTProtoGiftCatalog(client, database)

        # payments.getStarGifts no longer lists Plush Pepe, so the catalog is empty.
        await provider.sync(database)
        assert provider._gifts == {}

        content, mime_type = await provider.download_sticker("5936013938331222567")

        assert content.startswith(b"\x1f\x8b\x08")
        assert mime_type == "application/x-tgsticker"
        assert client.downloads[0] is client.model_document
        # The animation is reused as the gift artwork on the next request.
        assert (database.parent / "gift_assets" / "7001.bin").is_file()

    asyncio.run(scenario())


def test_mtproto_prefetch_downloads_the_catalog_artwork(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(client, database)
        await provider.sync(database)
        async with aiosqlite.connect(database) as db:
            await db.execute(
                """INSERT INTO telegram_mtproto_gift_catalog
                   (gift_id,title,source_payload,synced_at,position,is_available)
                   VALUES('123456789','Plush Pepe','{}',0,0,1)"""
            )
            await db.commit()

        await provider.start_prefetch(database)
        for _ in range(200):
            if not provider.prefetch_state()["running"]:
                break
            await asyncio.sleep(0.02)

        state = provider.prefetch_state()
        assert state["total"] == 1
        assert state["done"] == 1
        assert state["attributes"] >= 2
        assert (database.parent / "gift_assets" / "7001.bin").is_file()
        assert (database.parent / "gift_assets" / "7002.bin").is_file()

    asyncio.run(scenario())


def test_mtproto_prefetch_covers_priced_gifts_outside_the_mtproto_catalog(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(client, database)
        await provider.sync(database)
        # Plush Pepe is not part of payments.getStarGifts any more, but the shop still
        # sells it, so its artwork has to be prepared as well.
        async with aiosqlite.connect(database) as db:
            await db.execute(
                """INSERT INTO telegram_gift_prices
                   (gift_id,price_stars,supply,sold,updated_at)
                   VALUES('5936013938331222567',25,10,0,0)"""
            )
            await db.commit()

        await provider.start_prefetch(database)
        for _ in range(200):
            if not provider.prefetch_state()["running"]:
                break
            await asyncio.sleep(0.02)

        state = provider.prefetch_state()
        assert state["total"] == 1
        assert state["attributes"] >= 2
        assert (database.parent / "gift_assets" / "7001.bin").is_file()

    asyncio.run(scenario())


def test_attribute_refresh_never_replaces_full_set_with_preview_or_empty(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(client, database)
        original = await provider.attributes(database, "123456789")
        assert len(original) == 4
        client.fail_attributes = True
        after_preview = await provider.attributes(database, "123456789", refresh=True)
        assert len(after_preview) == 4
        state = await provider.attribute_sync_state(database, "123456789")
        assert state["source"] == "full"
        client.attributes = []
        after_empty = await provider.attributes(database, "123456789", refresh=True)
        assert len(after_empty) == 4
        assert (await provider.attribute_sync_state(database, "123456789"))["source"] == "full"

    asyncio.run(scenario())


def test_attribute_document_survives_restart_and_expired_reference_refresh(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from telethon.tl import types

    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        original = types.Document(id=7001, access_hash=123, file_reference=b"old",
                                  date=datetime.now(timezone.utc), mime_type="application/x-tgsticker",
                                  size=32, dc_id=2, attributes=[])
        client.attributes[0].document = original
        provider = TelegramMTProtoGiftCatalog(client, database)
        await provider.attributes(database, "123456789")

        # Reconstruct without a new API request after the process loses its memory.
        restarted = TelegramMTProtoGiftCatalog(client, database)
        client.requests.clear()
        restored = await restarted._attribute_document(database, "123456789", 7001)
        assert restored.id == 7001 and restored.file_reference == b"old"
        assert client.requests == []

        # If Telegram rejects the old file reference, fetch the full set and retry.
        fresh = types.Document(id=7001, access_hash=123, file_reference=b"new",
                               date=datetime.now(timezone.utc), mime_type="application/x-tgsticker",
                               size=32, dc_id=2, attributes=[])
        client.attributes[0].document = fresh
        calls = []
        async def download(document, file=bytes):
            calls.append(document.file_reference)
            if document.file_reference == b"old":
                raise RuntimeError("expired reference")
            return b"\x1f\x8b\x08" + b"x" * 32
        client.download_media = download
        content, _ = await restarted.download_attribute(database, "123456789", 7001)
        assert content.startswith(b"\x1f\x8b")
        assert calls == [b"old", b"new"]

    asyncio.run(scenario())


def test_crafted_models_are_not_regular_upgrade_candidates() -> None:
    from telegram_mtproto import _attribute_payloads
    crafted = StarGiftAttributeModel("Craft only", _attribute_document(7009), StarGiftAttributeRarity(1))
    crafted.crafted = True
    normal = StarGiftAttributeModel("Normal", _attribute_document(7001), StarGiftAttributeRarity(1))
    rows = _attribute_payloads([crafted, normal])
    assert [(row["kind"], row["name"], row["position"]) for row in rows] == [
        ("craft_model", "Craft only", 0), ("model", "Normal", 0),
    ]


def test_crafting_metadata_uses_existing_session_and_preserves_craft_artwork(tmp_path: Path) -> None:
    from telethon.tl import types

    class FakeCraftClient(FakeAttributeClient):
        async def __call__(self, request):
            if type(request).__name__ == "GetAppConfigRequest":
                rates = [[100], [150, 300], [200, 400, 600], [250, 500, 750, 1000]]
                groups = [types.JsonArray([types.JsonNumber(value) for value in row]) for row in rates]
                return types.help.AppConfig(0, types.JsonObject([
                    types.JsonObjectValue("stargifts_craft_attribute_permilles", types.JsonArray(groups)),
                ]))
            if type(request).__name__ == "GetResaleStarGiftsRequest":
                assert request.for_craft and request.limit == 20
                return SimpleNamespace(gifts=[
                    SimpleNamespace(gift_id=123456789, craft_chance_permille=123),
                    SimpleNamespace(gift_id=123456789, craft_chance_permille=None),
                    SimpleNamespace(gift_id=1, craft_chance_permille=900),
                ])
            return await super().__call__(request)

    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeCraftClient()
        crafted = StarGiftAttributeModel("Craft only", _attribute_document(7009), StarGiftAttributeRarity(1))
        crafted.crafted = True
        client.attributes.append(crafted)
        provider = TelegramMTProtoGiftCatalog(FakeMTProtoClient(), database, attribute_client=client)
        data = await provider.crafting_metadata(database, "123456789")
        assert data["source"] == "full"
        assert [row["document_id"] for row in data["models"]] == [7009]
        assert data["attribute_permilles"][2] == [200, 400, 600]
        assert data["market_sample_count"] == 2
        assert data["market_sample_with_chance"] == 1
        async with aiosqlite.connect(database) as db:
            from messenger_api import _gift_attribute_rows
            ordinary = await _gift_attribute_rows(db, "123456789")
            assert 7009 not in {row["document_id"] for row in ordinary["model"]}
        restarted = TelegramMTProtoGiftCatalog(FakeMTProtoClient(), database, attribute_client=client)
        content, _ = await restarted.download_attribute(database, "123456789", 7009)
        assert content.startswith(b"\x1f\x8b")
        assert client.downloads[-1].id == 7009

    asyncio.run(scenario())


def test_sold_out_artwork_works_when_catalog_request_fails(tmp_path: Path) -> None:
    class CatalogUnavailable(FakeAttributeClient):
        async def __call__(self, request):
            if type(request).__name__ == "GetStarGiftsRequest":
                raise ConnectionError("catalog temporarily unavailable")
            return await super().__call__(request)

    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = CatalogUnavailable(gift_id=5936013938331222567)
        provider = TelegramMTProtoGiftCatalog(client, database)
        content, mime = await provider.download_sticker("5936013938331222567")
        assert content.startswith(b"\x1f\x8b")
        assert mime == "application/x-tgsticker"
        assert client.downloads[0].id == 7001

    asyncio.run(scenario())


def test_preview_set_is_retried_before_full_set_ttl(tmp_path: Path) -> None:
    from telegram_mtproto import GIFT_ATTRIBUTE_SAMPLE_TTL_SECONDS
    import time

    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        client.fail_attributes = True
        provider = TelegramMTProtoGiftCatalog(client, database)
        assert GIFT_ATTRIBUTE_SAMPLE_TTL_SECONDS == 60
        assert len(await provider.attributes(database, "123456789")) == 1
        client.fail_attributes = False
        assert len(await provider.attributes(database, "123456789")) == 1  # still fresh
        async with aiosqlite.connect(database) as db:
            await db.execute("UPDATE telegram_mtproto_gift_attribute_sync SET fetched_at=? WHERE gift_id=?",
                             (int(time.time()) - GIFT_ATTRIBUTE_SAMPLE_TTL_SECONDS - 1, "123456789"))
            await db.commit()
        client.fail_attributes = False
        assert len(await provider.attributes(database, "123456789")) == 4
        assert (await provider.attribute_sync_state(database, "123456789"))["source"] == "full"

    asyncio.run(scenario())


def test_upgrade_attributes_and_files_use_user_not_bot_session(tmp_path: Path) -> None:
    """Telegram rejects both upgrade methods for bots, even when its catalog works."""
    class BotCatalog(FakeMTProtoClient):
        async def __call__(self, request):
            assert type(request).__name__ == "GetStarGiftsRequest", "attribute request sent to bot"
            return await super().__call__(request)

    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        bot = BotCatalog()
        user = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(bot, database, attribute_client=user)

        await provider.sync(database)
        assert len(bot.requests) == 1
        rows = await provider.attributes(database, "123456789")
        assert len(rows) == 4
        assert [type(request).__name__ for request in user.requests] == [
            "GetStarGiftUpgradeAttributesRequest"
        ]
        content, _ = await provider.download_attribute(database, "123456789", 7001)
        assert content.startswith(b"\x1f\x8b")
        assert [doc.id for doc in user.downloads] == [7001]
        assert not bot.download_calls

        # Ordinary gift artwork is still fetched by the bot, not the user session.
        await provider.download_sticker("123456789", database)
        assert len(bot.download_calls) == 1
        assert [doc.id for doc in user.downloads] == [7001]

    asyncio.run(scenario())


def test_sold_out_artwork_used_when_existing_catalog_sticker_download_fails(tmp_path: Path) -> None:
    class BrokenClient(FakeMTProtoClient):
        async def download_media(self, document, file=bytes):
            raise RuntimeError("expired sticker reference")

    async def scenario() -> None:
        provider = TelegramMTProtoGiftCatalog(BrokenClient(), tmp_path / "gifts.db")
        provider._gifts["123456789"] = provider.client.gift
        async def fallback(db_path, gift_id):
            assert gift_id == "123456789"
            return b"official model artwork", "application/x-tgsticker"
        provider.sold_out_artwork = fallback
        assert await provider.download_sticker("123456789") == (b"official model artwork", "application/x-tgsticker")
        assert await provider.download_sticker_preview("123456789") == (b"official model artwork", "application/x-tgsticker")

    asyncio.run(scenario())


def test_concurrent_attribute_requests_share_one_telegram_download(tmp_path: Path) -> None:
    async def scenario() -> None:
        database = tmp_path / "waysgram.sqlite3"
        await _prepare_database(database)
        client = FakeAttributeClient()
        provider = TelegramMTProtoGiftCatalog(client, database)
        await provider.attributes(database, "123456789")
        started = asyncio.Event()
        release = asyncio.Event()
        original = client.download_media

        async def delayed(document, file=bytes):
            started.set()
            await release.wait()
            return await original(document, file=file)

        client.download_media = delayed
        tasks = [asyncio.create_task(provider.download_attribute(database, "123456789", 7001)) for _ in range(8)]
        await asyncio.wait_for(started.wait(), 2)
        release.set()
        results = await asyncio.gather(*tasks)
        assert len(client.downloads) == 1
        assert len({result[0] for result in results}) == 1
    asyncio.run(scenario())


def test_generic_set_name_never_becomes_a_fake_one_letter_title():
    assert _gift_display_name("", "TelegramGifts", "123") == "Подарок Telegram"
    assert _gift_display_name("s", "TelegramGifts", "5167939598143193218") == "Sakura Flower"
    assert _gift_display_name("Custom Name", "", "5167939598143193218") == "Custom Name"


def test_known_heart_model_can_resolve_by_id_when_attribute_set_is_missing(tmp_path):
    from telethon.tl import types, functions
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    document_id = 5226650538359158786
    gift_id = '5868455043362980631'
    document = types.Document(id=document_id, access_hash=1, file_reference=b'ref',
                              date=datetime.now(timezone.utc), mime_type='application/x-tgsticker',
                              size=32, dc_id=2, attributes=[])
    class Client:
        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetCustomEmojiDocumentsRequest)
            assert request.document_id == [document_id]
            return [document]
        async def download_media(self, doc, file=bytes):
            assert doc is document
            return b'\x1f\x8b' + b'a' * 30
    async def scenario():
        path = tmp_path / 'gifts.sqlite'
        await _prepare_database(path)
        provider = TelegramMTProtoGiftCatalog(Client(), path)
        provider.attributes = AsyncMock(return_value=[])
        content, mime = await provider.download_attribute(path, gift_id, document_id)
        assert content == b'\x1f\x8b' + b'a' * 30 and mime == 'application/x-tgsticker'
        assert provider._attribute_documents[gift_id][document_id] is document
        provider.attributes.assert_not_awaited()  # exact document does not wait for a collection refresh
        # The known identifier is scoped to Heart Locket only, not an arbitrary gift.
        assert await provider._known_remote_model('1', document_id) is None
        assert await provider._known_remote_model(gift_id, document_id + 1) is None
    asyncio.run(scenario())


def test_known_document_failure_falls_back_to_full_set_without_wrong_match(tmp_path):
    from telethon.tl import types
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    gift_id = '5868455043362980631'
    document_id = 5226650538359158786
    document = types.Document(id=document_id, access_hash=1, file_reference=b'ref',
                              date=datetime.now(timezone.utc), mime_type='application/x-tgsticker',
                              size=32, dc_id=2, attributes=[])

    async def scenario():
        path = tmp_path / 'gifts.sqlite'
        await _prepare_database(path)
        provider = TelegramMTProtoGiftCatalog(object(), path)
        provider._known_remote_model = AsyncMock(return_value=None)
        async def refresh(database, key, refresh=False):
            assert key == gift_id and refresh is True
            provider._attribute_documents[key] = {document_id: document}
            return []
        provider.attributes = AsyncMock(side_effect=refresh)
        assert await provider._attribute_document(path, gift_id, document_id) is document
        provider.attributes.assert_awaited_once()
        provider._attribute_documents.clear()
        provider.attributes = AsyncMock(return_value=[])
        assert await provider._attribute_document(path, gift_id, document_id + 1) is None
    asyncio.run(scenario())
