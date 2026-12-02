from types import SimpleNamespace

import messenger_api
from test_messenger_api import FakeBot, client_for, run
from test_star_gifts import env, headers  # noqa: F401


def test_addstickers_pack_and_media_are_authenticated_and_scoped(env, monkeypatch):
    _, app = env

    async def get_sticker_set(self, name):
        return SimpleNamespace(
            name=name, title="Example", sticker_type="regular",
            stickers=[SimpleNamespace(file_unique_id="example_key", file_id="private_file", emoji="🧸",
                                      width=64, height=64, file_size=6, is_video=False, is_animated=True)],
        )

    async def fetch(bot, file_id, mime):
        assert file_id == "private_file"
        assert mime == "application/x-tgsticker"
        return b"sticker bytes", mime

    monkeypatch.setattr(FakeBot, "get_sticker_set", get_sticker_set, raising=False)
    monkeypatch.setattr(messenger_api, "fetch_telegram_sticker", fetch)
    path = "/api/sticker-packs/example"

    async def scenario():
        async with await client_for(app) as client:
            assert (await client.get(path)).status_code == 401
            pack = await client.get(path, headers=headers(101))
            assert pack.json()["stickers"][0]["format"] == "tgs"
            assert "private_file" not in pack.text
            assert (await client.get(path + "/other_key", headers=headers(101))).status_code == 404
            response = await client.get(path + "/example_key", headers=headers(101))
            assert response.content == b"sticker bytes"
            first = await client.post(path + "/example_key/media", headers=headers(101))
            again = await client.post(path + "/example_key/media", headers=headers(101))
            assert first.status_code == again.status_code == 201
            assert first.json()["media_kind"] == "sticker" and first.json()["id"] == again.json()["id"]
            receipt = await client.post("/api/messages", headers=headers(101),
                                        json={"recipient_id": 102, "media_id": first.json()["id"]})
            assert receipt.status_code == 201, receipt.text
            assert (await client.get(first.json()["url"], headers=headers(102))).content == b"sticker bytes"

    run(scenario())
