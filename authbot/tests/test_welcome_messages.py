"""Old clients cannot open or create group and channel welcome templates."""

from test_messenger_api import client_for, run
from test_star_gifts import env, headers  # noqa: F401


def test_welcome_routes_are_removed_for_groups_and_channels(env):
    _, app = env

    async def scenario():
        async with await client_for(app) as client:
            owner = headers(101)
            group = await client.post("/api/groups", headers=owner, json={"title": "Welcome"})
            channel = await client.post("/api/channels", headers=owner,
                                        json={"title": "Welcome", "username": "welcome_channel"})
            for scope, chat in (("group", group), ("channel", channel)):
                assert chat.status_code == 201
                path = f"/api/chats/{scope}/{chat.json()['id']}/welcome"
                assert (await client.get(path, headers=owner)).status_code == 404
                assert (await client.post(path, headers=owner, json={"message": "Привет!"})).status_code == 404
                assert (await client.delete(path, headers=owner)).status_code == 404

    run(scenario())
