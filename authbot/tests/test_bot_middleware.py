"""Middleware бота не должен ломать ни один HTTP-ответ.

Регресс: блок диагностики обсуждений был вставлен внутрь `except` middleware, из-за чего
каждый запрос падал с UnboundLocalError и весь сервер отвечал ошибкой после обновления.
"""
import asyncio

import httpx


def _bot():
    import bot as bot_module

    return bot_module


def _get(path: str) -> httpx.Response:
    async def scenario() -> httpx.Response:
        app = _bot().app
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bot") as client:
            return await client.get(path)

    return asyncio.run(scenario())


def test_fragment_pages_survive_middleware() -> None:
    health = _get("/fragment/health")
    assert health.status_code == 200, health.text
    assert "Fragment" in health.text

    log_page = _get("/fragment/discussion-log")
    assert log_page.status_code == 200, log_page.text
    assert log_page.headers["content-type"].startswith("text/plain")


def test_unknown_route_returns_404_not_crash() -> None:
    response = _get("/api/definitely-not-a-route")
    assert response.status_code == 404, response.text


def test_discussion_requests_are_recorded() -> None:
    bot_module = _bot()
    bot_module.fragment_webapp.DISCUSSION_EVENTS.clear()
    note = bot_module.fragment_webapp.note_discussion
    note("404 GET /api/groups/4/threads/70/replies 3ms")
    page = _get("/fragment/discussion-log")
    assert "403" not in page.text
    assert "/threads/70/replies" in page.text
