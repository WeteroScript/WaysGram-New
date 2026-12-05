"""Обсуждение канала открывается подписчику, а не только администратору.

С устройства приходило: у обычного аккаунта кнопка «Discuss» не открывает группу,
а комментарии под постом не грузятся. Причина — сервер требовал членства в
связанной группе обсуждений, хотя в неё никто никого не добавлял.
"""
import time

import aiosqlite

from test_messenger_api import client_for, run
from test_star_gifts import ADMIN, env, headers  # noqa: F401


def test_channel_subscriber_can_open_discussion(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = headers(101)
            subscriber = headers(102)

            channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Discussed", "username": "discussed_channel", "is_public": True},
            )
            assert channel.status_code == 201, channel.text
            cid = channel.json()["id"]
            post = await client.post(f"/api/channels/{cid}/messages", headers=owner, json={"body": "post"})
            assert post.status_code == 201, post.text
            pid = post.json()["id"]

            group = await client.post("/api/groups", headers=owner, json={"title": "Discuss chat"})
            assert group.status_code == 201, group.text
            gid = group.json()["id"]
            linked = await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                      json={"group_id": gid})
            assert linked.status_code == 200, linked.text
            group_profile = await client.get(f"/api/groups/{gid}", headers=owner)
            assert group_profile.status_code == 200, group_profile.text
            assert group_profile.json()["linked_channel_id"] == cid
            assert group_profile.json()["linked_channel"]["title"] == "Discussed"

            # Подписчик канала ещё не состоит в группе обсуждений.
            before = await client.get(f"/api/groups/{gid}/messages", headers=subscriber)
            assert before.status_code in (403, 404), before.text

            discussion = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=subscriber)
            assert discussion.status_code == 200, discussion.text
            body = discussion.json()
            assert body["group_id"] == gid
            assert body["root_message_id"] > 0

            # После открытия обсуждения группа доступна: сервер сам добавил подписчика.
            after = await client.get(f"/api/groups/{gid}/messages", headers=subscriber)
            assert after.status_code == 200, after.text

            # Посторонний, у которого нет доступа к каналу, по-прежнему не проходит.
            private = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Private", "username": "private_discussed", "is_public": False},
            )
            assert private.status_code == 201, private.text
            private_id = private.json()["id"]
            outsider = await client.get(
                f"/api/channels/{private_id}/discussion-group", headers=subscriber
            )
            assert outsider.status_code == 404, outsider.text

    run(scenario())


def test_linked_peer_default_restriction_applies_to_group_members(env) -> None:
    """A channel-owning member can manage a group link only when its policy allows it."""
    _path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            channel_owner, group_owner = headers(101), headers(102)
            channel = await client.post(
                "/api/channels", headers=channel_owner,
                json={"title": "Member channel", "username": "member_link_channel", "is_public": True},
            )
            group = await client.post("/api/groups", headers=group_owner,
                                      json={"title": "Member-managed links"})
            assert channel.status_code == 201, channel.text
            assert group.status_code == 201, group.text
            channel_id, group_id = channel.json()["id"], group.json()["id"]
            added = await client.post(f"/api/groups/{group_id}/members", headers=group_owner,
                                      json={"telegram_id": 101})
            assert added.status_code == 201, added.text

            linked = await client.put(f"/api/channels/{channel_id}/discussion-group", headers=channel_owner,
                                      json={"group_id": group_id})
            assert linked.status_code == 200, linked.text
            restricted = await client.put(f"/api/groups/{group_id}/send-permissions", headers=group_owner,
                                          json={"default_send_restrictions": 32768})
            assert restricted.status_code == 200, restricted.text
            denied = await client.put(f"/api/channels/{channel_id}/discussion-group", headers=channel_owner,
                                      json={"group_id": None})
            assert denied.status_code == 403, denied.text
            owner_unlink = await client.put(f"/api/channels/{channel_id}/discussion-group", headers=group_owner,
                                            json={"group_id": None})
            assert owner_unlink.status_code == 200, owner_unlink.text

            # The group's owner bypasses the member-level ban, as for the other rights.
            owned_channel = await client.post(
                "/api/channels", headers=group_owner,
                json={"title": "Owner channel", "username": "owner_link_channel", "is_public": True},
            )
            owned_group = await client.post("/api/groups", headers=group_owner,
                                            json={"title": "Owner-managed links"})
            assert owned_channel.status_code == 201, owned_channel.text
            assert owned_group.status_code == 201, owned_group.text
            owned_channel_id, owned_group_id = owned_channel.json()["id"], owned_group.json()["id"]
            assert (await client.put(f"/api/groups/{owned_group_id}/send-permissions", headers=group_owner,
                                     json={"default_send_restrictions": 32768})).status_code == 200
            owner_link = await client.put(f"/api/channels/{owned_channel_id}/discussion-group",
                                          headers=group_owner, json={"group_id": owned_group_id})
            assert owner_link.status_code == 200, owner_link.text
            owner_unlink = await client.put(f"/api/channels/{owned_channel_id}/discussion-group",
                                            headers=group_owner, json={"group_id": None})
            assert owner_unlink.status_code == 200, owner_unlink.text

    run(scenario())


def test_discussion_root_survives_pre_history_floor_for_explicit_ids(env) -> None:
    """Ссылочный запрос по id возвращает корень обсуждения даже при скрытой предистории.

    Клиент загружает корень через `/messages?message_ids=`, а комментарии — через
    `/threads/{root}/replies`. Пока floor отсекал корень, первый запрос отвечал пусто,
    и пост выглядел удалённым из группы обсуждения.
    """
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, subscriber = headers(101), headers(102)
            channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Pre-history", "username": "pre_history_channel", "is_public": True},
            )
            assert channel.status_code == 201, channel.text
            cid = channel.json()["id"]
            group = await client.post("/api/groups", headers=owner, json={"title": "Pre-history chat"})
            assert group.status_code == 201, group.text
            gid = group.json()["id"]
            assert (await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                     json={"group_id": gid})).status_code == 200

            post = await client.post(f"/api/channels/{cid}/messages", headers=owner, json={"body": "old post"})
            assert post.status_code == 201, post.text
            pid = post.json()["id"]
            # Обычное сообщение до вступления подписчика в группу: тоже ниже floor.
            note = await client.post(f"/api/groups/{gid}/messages", headers=owner, json={"body": "old note"})
            assert note.status_code == 201, note.text
            note_id = note.json()["id"]
            assert (await client.put(f"/api/groups/{gid}/settings", headers=owner,
                                     json={"pre_history_hidden": True})).status_code == 200

            # Подписчик вступает в группу обсуждений уже после публикации поста.
            discussion = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=subscriber)
            assert discussion.status_code == 200, discussion.text
            root = discussion.json()["root_message_id"]
            assert root > 0
            # Вступление и публикация укладываются в одну секунду, а floor сравнивает
            # created_at < joined_at: сдвигаем вступление, иначе предистория не скрыта
            # и тест проходит, ничего не проверяя.
            async with aiosqlite.connect(path) as db:
                await db.execute(
                    "UPDATE group_members SET joined_at=? WHERE group_id=? AND telegram_id=?",
                    (int(time.time()) + 60, gid, 102),
                )
                await db.commit()

            replies = await client.get(f"/api/groups/{gid}/threads/{root}/replies?include_root=true",
                                       headers=subscriber)
            assert replies.status_code == 200, replies.text
            assert replies.json()["ids"] == [root]

            messages = await client.get(f"/api/groups/{gid}/messages?message_ids={root}", headers=subscriber)
            assert messages.status_code == 200, messages.text
            assert [item["id"] for item in messages.json()["messages"]] == [root]

            referenced = await client.get(f"/api/groups/{gid}/messages?message_ids={note_id}",
                                          headers=subscriber)
            assert referenced.status_code == 200, referenced.text
            assert referenced.json()["messages"] == []
            search = await client.get(f"/api/groups/{gid}/messages/search?q=old+note", headers=subscriber)
            assert search.status_code == 200 and search.json()["messages"] == []


            # Обычная история по-прежнему скрывает старые сообщения от новичка.
            history = await client.get(f"/api/groups/{gid}/messages", headers=subscriber)
            assert history.status_code == 200, history.text
            assert history.json()["messages"] == []

    run(scenario())


def test_discussion_root_in_a_topic_is_still_a_reference(env) -> None:
    """Корень треда может оказаться в теме группы: точная ссылка по id обязана его отдать.

    Если корень лежит в теме (группа-форум), фильтр `topic_id IS NULL` отбрасывал его
    при загрузке по `message_ids=`, и клиент снова писал «пост удалён из группы».
    """
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, subscriber = headers(101), headers(102)
            channel = await client.post("/api/channels", headers=owner,
                json={"title": "Topic", "username": "topic_channel", "is_public": True})
            cid = channel.json()["id"]
            group = await client.post("/api/groups", headers=owner, json={"title": "Topic chat"})
            gid = group.json()["id"]
            assert (await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                     json={"group_id": gid})).status_code == 200
            post = await client.post(f"/api/channels/{cid}/messages", headers=owner, json={"body": "post"})
            pid = post.json()["id"]
            discussion = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion",
                                          headers=subscriber)
            assert discussion.status_code == 200, discussion.text
            root = discussion.json()["root_message_id"]

            async with aiosqlite.connect(path) as db:
                await db.execute("UPDATE group_messages SET topic_id=7 WHERE id=? AND group_id=?",
                                 (root, gid))
                await db.commit()

            referenced = await client.get(f"/api/groups/{gid}/messages?message_ids={root}",
                                          headers=subscriber)
            assert referenced.status_code == 200, referenced.text
            assert [item["id"] for item in referenced.json()["messages"]] == [root]

            # Обычный список по-прежнему показывает только сообщения вне тем.
            history = await client.get(f"/api/groups/{gid}/messages", headers=subscriber)
            assert history.status_code == 200, history.text
            assert [item["id"] for item in history.json()["messages"]] == []

    run(scenario())


def test_lost_discussion_root_is_recreated(env) -> None:
    """Ссылка на корень треда есть, а сообщения в группе нет — заводим корень заново.

    Живой отчёт `/fragment/discussion-report` показал пост, у которого
    `channel_post_discussions.root_message_id` указывает на удалённую строку
    `group_messages`: `/threads/…` id отдаёт, `/messages?message_ids=` — пусто, и клиент
    показывает «Этот пост был удалён из группы для обсуждения».
    """
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, subscriber = headers(101), headers(102)
            channel = await client.post("/api/channels", headers=owner,
                json={"title": "Heal", "username": "heal_channel", "is_public": True})
            cid = channel.json()["id"]
            group = await client.post("/api/groups", headers=owner, json={"title": "Heal chat"})
            gid = group.json()["id"]
            assert (await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                     json={"group_id": gid})).status_code == 200
            post = await client.post(f"/api/channels/{cid}/messages", headers=owner,
                                     json={"body": "живой пост"})
            pid = post.json()["id"]
            first = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=owner)
            assert first.status_code == 200, first.text
            lost_root = first.json()["root_message_id"]

            # Корень удалили в группе, а публикация осталась.
            async with aiosqlite.connect(path) as db:
                await db.execute("DELETE FROM group_messages WHERE id=? AND group_id=?",
                                 (lost_root, gid))
                await db.commit()

            again = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=owner)
            assert again.status_code == 200, again.text
            healed_root = again.json()["root_message_id"]
            assert healed_root != lost_root and healed_root > 0

            replies = await client.get(f"/api/groups/{gid}/threads/{healed_root}/replies?include_root=true",
                                       headers=owner)
            assert replies.status_code == 200, replies.text
            assert replies.json()["ids"] == [healed_root]
            messages = await client.get(f"/api/groups/{gid}/messages?message_ids={healed_root}",
                                        headers=owner)
            assert messages.status_code == 200, messages.text
            assert [item["id"] for item in messages.json()["messages"]] == [healed_root]
            assert messages.json()["messages"][0]["body"] == "живой пост"
            # Ссылка в базе переписана на новый корень, повторный вход стабилен.
            async with aiosqlite.connect(path) as db:
                cur = await db.execute(
                    "SELECT root_message_id FROM channel_post_discussions WHERE channel_id=? AND post_id=?",
                    (cid, pid))
                assert (await cur.fetchone())[0] == healed_root

    run(scenario())


def test_startup_restores_missing_discussion_roots(env) -> None:
    """Старт сервера сам лечит ссылки на удалённые корни — без похода в комментарии."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, subscriber = headers(101), headers(102)
            channel = await client.post("/api/channels", headers=owner,
                json={"title": "Startup", "username": "startup_channel", "is_public": True})
            cid = channel.json()["id"]
            group = await client.post("/api/groups", headers=owner, json={"title": "Startup chat"})
            gid = group.json()["id"]
            assert (await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                     json={"group_id": gid})).status_code == 200
            post = await client.post(f"/api/channels/{cid}/messages", headers=owner,
                                     json={"body": "стартовый пост"})
            pid = post.json()["id"]
            first = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=owner)
            lost_root = first.json()["root_message_id"]
            async with aiosqlite.connect(path) as db:
                await db.execute("DELETE FROM group_messages WHERE id=? AND group_id=?",
                                 (lost_root, gid))
                await db.commit()

        handler = next((hook for hook in app.router.on_startup
                        if getattr(hook, "__name__", "") == "heal_missing_discussion_roots"), None)
        assert handler is not None, "стартовый хилер не зарегистрирован"
        await handler()

        async with await client_for(app) as client:
            healed = await client.get(f"/api/channels/{cid}/messages/{pid}/discussion", headers=subscriber)
            assert healed.status_code == 200, healed.text
            root = healed.json()["root_message_id"]
            assert root != lost_root
            messages = await client.get(f"/api/groups/{gid}/messages?message_ids={root}",
                                        headers=subscriber)
            assert [item["id"] for item in messages.json()["messages"]] == [root]

    run(scenario())


def test_channel_list_exposes_discussion_group(env) -> None:
    """Список каналов отдаёт discussion_group_id.

    Клиент строит объект канала из /api/channels и включает «Комментарии» только когда
    у канала есть связанная группа. Без этого поля кнопка «прокомментировать» пропадала
    после перезахода в канал, хотя профиль канала (/api/channels/{id}) её отдавал.
    """
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner = headers(101)
            channel = await client.post(
                "/api/channels", headers=owner,
                json={"title": "Listed discussion", "username": "listed_discussion", "is_public": True},
            )
            assert channel.status_code == 201, channel.text
            cid = channel.json()["id"]

            listing = await client.get("/api/channels", headers=owner)
            assert listing.status_code == 200, listing.text
            row = next(item for item in listing.json()["channels"] if item["id"] == cid)
            profile = await client.get(f"/api/channels/{cid}", headers=owner)
            expected = profile.json().get("discussion_group_id") or 0
            assert row.get("discussion_group_id", 0) == expected

            group = await client.post("/api/groups", headers=owner, json={"title": "Listed chat"})
            assert group.status_code == 201, group.text
            gid = group.json()["id"]
            linked = await client.put(f"/api/channels/{cid}/discussion-group", headers=owner,
                                      json={"group_id": gid})
            assert linked.status_code == 200, linked.text

            listing = await client.get("/api/channels", headers=owner)
            row = next(item for item in listing.json()["channels"] if item["id"] == cid)
            assert row["discussion_group_id"] == gid
            assert gid > 0

    run(scenario())


def test_channel_publication_appears_in_discussion_and_pushes_once(env, monkeypatch) -> None:
    from test_push_notifications import capture_push, push_device

    path, app = env
    sent = capture_push(monkeypatch)
    push_device(path, 102, "s102-session-token", "discussion-group-device")

    async def scenario() -> None:
        async with await client_for(app) as client:
            owner, member = headers(101), headers(102)
            group = await client.post("/api/groups", headers=owner,
                                      json={"title": "Discussion", "member_ids": [102]})
            group_id = group.json()["id"]
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "News", "username": "discussion_news", "comments": False})
            channel_id = channel.json()["id"]
            base = f"/api/channels/{channel_id}"
            linked = await client.put(base + "/discussion-group", headers=owner, json={"group_id": group_id})
            assert linked.status_code == 200, linked.text
            card = (await client.get(base, headers=member)).json()
            assert card["discussion_group_id"] == group_id
            assert not card["inbox_enabled"]
            assert (await client.put(base + "/inbox/settings", headers=owner,
                                     json={"enabled": True, "fee_stars": 0})).status_code == 200
            channels = (await client.get("/api/channels", headers=member)).json()["channels"]
            assert next(c for c in channels if c["id"] == channel_id)["inbox_enabled"]

            group_messages = f"/api/groups/{group_id}/messages"
            seed = await client.post(group_messages, headers=owner, json={"body": "Earlier"})
            assert seed.status_code == 201, seed.text
            sent.clear()
            request_headers = {**owner, "Idempotency-Key": "discussion-publication-retry"}
            post = await client.post(base + "/messages", headers=request_headers, json={"body": "Publication"})
            assert post.status_code == 201, post.text
            publication = post.json()
            assert publication["discussion_group_id"] == group_id
            assert publication["comments_count"] == 0
            retry = await client.post(base + "/messages", headers=request_headers, json={"body": "Publication"})
            assert retry.json() == publication
            messages = (await client.get(group_messages, params={"after_id": seed.json()["id"]}, headers=member)).json()
            root, = messages["messages"]
            history = (await client.get(group_messages, headers=member)).json()
            assert sum(item["id"] == root["id"] for item in history["messages"]) == 1
            assert root["body"] == "Publication"
            assert root["discussion_post_id"] == publication["id"]
            assert root["discussion_channel_id"] == channel_id
            group_push, = [item for item in sent if item["data"]["scope"] == "group"]
            assert "notification" not in group_push
            assert group_push["data"]["discussion_post"] == "1"
            assert group_push["data"]["chat_id"] == str(group_id)
            assert group_push["data"]["message_id"] == str(root["id"])

    run(scenario())
