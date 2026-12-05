"""Mini app «Fragment»: страница рынка для встроенного WebView.

Раздел «Настройки → Fragment» в клиенте открывает не нативные списки, а страницу
`/fragment`, свёрстанную как мобильный fragment.com: шапка с логотипом и кнопкой TON,
вкладки «Юзернеймы / Подарки / Инвентарь», таблица аукционов, сетка карточек подарков и
страница лота. Вёрстка лежит в `static/fragment.html` и правится без пересборки APK.

Страница не хранит никаких секретов: токен сессии и тему клиент отдаёт через
JavaScript-мост `WaysGram` (`WaysGram.token()`, `WaysGram.theme()`), поэтому в URL нет ни
токена, ни одноразовых кодов, а сама страница может отдаваться публично.
"""

from __future__ import annotations

import json
import os
import secrets
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

import gift_upgrades

STATIC_DIR = Path(__file__).resolve().parent / "static"
PAGE_PATH = STATIC_DIR / "fragment.html"
#: Подставляются в страницу при отдаче: палитры фонов и штамп сборки страницы.
PALETTES_MARKER = "/*__BACKDROP_PALETTES__*/{}"
PAGE_BUILD = "Fragment · 28.11.2026 · r8"

ASSETS = {
    "lottie_light.min.js": "application/javascript",
    "pako_inflate.min.js": "application/javascript",
}


def render_page() -> str:
    """Страница с уже вшитой таблицей палитр.

    Таблица попадает в HTML, а не только в `/api/gift-backdrops`: иначе карточка лота
    успевает покраситься цветами записи (чужой превью-строки) и остаётся маджентовой,
    пока ответ с палитрами не придёт.
    """
    page = PAGE_PATH.read_text(encoding="utf-8")
    palettes = json.dumps(gift_upgrades.backdrop_palettes(), ensure_ascii=False)
    page = page.replace(PALETTES_MARKER, palettes, 1)
    return page


# Последние обращения клиента к обсуждениям: только метод, путь, id и код ответа.
# Нужны, чтобы увидеть, на каком шаге рвётся открытие комментариев, без логов с телефона.
DISCUSSION_EVENTS: "deque[str]" = deque(maxlen=200)


def note_discussion(line: str) -> None:
    DISCUSSION_EVENTS.append(line)


def require_diagnostics_token(x_internal_token: str | None = Header(default=None)) -> None:
    expected = os.getenv("INTERNAL_API_TOKEN", "").strip()
    if not expected or not x_internal_token or not secrets.compare_digest(
        expected.encode(), x_internal_token.encode()
    ):
        raise HTTPException(status_code=404, detail="Not found")


def register_routes(router: APIRouter, db_path: Any = None) -> None:
    """Отдаёт страницу mini app. Данные берутся обычными /api-методами."""

    @router.get("/fragment", include_in_schema=False)
    async def fragment_page() -> HTMLResponse:
        if not PAGE_PATH.is_file():
            raise HTTPException(status_code=404, detail="Страница Fragment не собрана")
        nonce = secrets.token_urlsafe(24)
        page = render_page().replace("<script>", f'<script nonce="{nonce}">')
        return HTMLResponse(page, headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "worker-src 'self' blob:; frame-src 'none'; frame-ancestors 'none'; "
                "object-src 'none'; base-uri 'none'; form-action 'none'"
            ),
        })

    @router.get("/fragment/assets/{asset_name}", include_in_schema=False)
    async def fragment_asset(asset_name: str) -> FileResponse:
        media_type = ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="Ресурс Fragment не найден")
        path = STATIC_DIR / asset_name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Ресурс Fragment не собран")
        return FileResponse(
            path,
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=604800",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/fragment/backdrop-report", include_in_schema=False,
                dependencies=[Depends(require_diagnostics_token)])
    async def fragment_backdrop_report() -> PlainTextResponse:
        """Текст (а не JSON) — чтобы отчёт читался снаружи без токена.

        Показывает, что реально лежит в сохранённых трейтах фона: имя посимвольно
        (невидимые спутники видны как коды), совпала ли палитра и сколько таких строк.
        Ничего не меняет в базе: только читает.
        """
        palettes = gift_upgrades.backdrop_palettes()
        lines = [PAGE_BUILD, "backdrops=%d rows=%d" % (len(palettes), 0)]
        rows: list[Any] = []
        if db_path is not None:
            import aiosqlite

            try:
                async with aiosqlite.connect(db_path()) as db:
                    cur = await db.execute(
                        """SELECT json_extract(attributes_json,'$.collectible_traits.backdrop.name')
                                  AS name,
                                  json_extract(attributes_json,'$.collectible_traits.backdrop.center_color')
                                  AS center,
                                  COUNT(*)
                           FROM user_gifts
                           WHERE json_valid(attributes_json)
                             AND json_type(attributes_json,
                                           '$.collectible_traits.backdrop.name')='text'
                           GROUP BY name, center ORDER BY name"""
                    )
                    rows = list(await cur.fetchall())
            except Exception as error:  # noqa: BLE001 - отчёт не должен падать
                lines.append("db error: %s" % error)
        lines[1] = lines[1].replace("rows=0", "rows=%d" % sum(int(row[2] or 0) for row in rows))
        for name, center, count in rows:
            name = str(name or "")
            palette = palettes.get(gift_upgrades.palette_key(name)) or {}
            codes = ",".join(str(ord(character)) for character in name)
            lines.append(
                "backdrop=%r codes=[%s] count=%s stored_center=%s palette=%s palette_center=%s"
                % (name, codes, count, center, "yes" if palette else "NO", palette.get("center_color"))
            )
        if not rows:
            lines.append("no collectible rows with a backdrop name")
        return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})

    @router.get("/fragment/gift-report", include_in_schema=False,
                dependencies=[Depends(require_diagnostics_token)])
    async def fragment_gift_report() -> PlainTextResponse:
        """Какие коллекции знает сервер и с какими именами — только чтение.

        Нужен, чтобы админ и разработчик видели одно и то же название: команда
        /givenft ищет коллекцию по имени из этого списка.
        """
        import aiosqlite

        import gift_names

        lines = [PAGE_BUILD, "names=0 with_attributes=0"]
        if db_path is None:
            lines.append("no database path")
            return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})
        names: dict[str, str] = {}
        counts: dict[str, dict[str, int]] = {}
        try:
            async with aiosqlite.connect(db_path()) as db:
                for table in ("telegram_mtproto_gift_catalog", "telegram_gift_catalog"):
                    try:
                        cur = await db.execute(
                            f"SELECT gift_id,title,sticker_emoji,sticker_set_name FROM {table}"
                        )
                        stored = list(await cur.fetchall())
                    except Exception:  # noqa: BLE001 - в урезанной схеме таблицы может не быть
                        continue
                    for gift_id, title, emoji, set_name in stored:
                        key = str(gift_id)
                        display, _quality = gift_names.resolve_gift_name(
                            title, set_name, key, emoji=emoji, disambiguate=True)
                        names.setdefault(key, display)
                try:
                    cur = await db.execute(
                        """SELECT gift_id,kind,COUNT(*) FROM telegram_mtproto_gift_attributes
                           WHERE is_available=1 GROUP BY gift_id,kind"""
                    )
                    for gift_id, kind, count in await cur.fetchall():
                        counts.setdefault(str(gift_id), {})[str(kind)] = int(count)
                except Exception:  # noqa: BLE001 - таблицы атрибутов может не быть
                    pass
        except Exception as error:  # noqa: BLE001 - отчёт не должен падать
            lines.append("db error: %s" % error)
            return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})
        ordered = sorted(names.items(), key=lambda item: (item[1].casefold(), item[0]))
        with_attributes = sum(1 for key, _ in ordered if counts.get(key))
        lines[1] = "names=%d with_attributes=%d" % (len(ordered), with_attributes)
        for key, name in ordered:
            marks = counts.get(key) or {}
            flag = "pool" if gift_upgrades.pool_for_gift(key)[1] else "-"
            lines.append(
                "%s | id=%s | models=%d backdrops=%d patterns=%d | %s"
                % (name, key, marks.get("model", 0), marks.get("backdrop", 0),
                   marks.get("pattern", 0), flag)
            )
        if not ordered:
            lines.append("catalog is empty")
        return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})

    @router.get("/fragment/discussion-report", include_in_schema=False,
                dependencies=[Depends(require_diagnostics_token)])
    async def fragment_discussion_report() -> PlainTextResponse:
        """Состояние корней обсуждений в базе — только чтение.

        Клиент открывает комментарии так: `/api/channels/{cid}/messages/{post}/discussion`
        → `/api/groups/{gid}/threads/{root}/replies` → `/api/groups/{gid}/messages?message_ids=`.
        Если на любом шаге пусто, приложение показывает «Этот пост был удалён из группы для
        обсуждения». Отчёт показывает, есть ли в базе сам корень и что вернёт точная ссылка.
        """
        import aiosqlite

        lines = [PAGE_BUILD, "posts=0 with_root=0 roots_ok=0 linked_groups=0"]
        if db_path is None:
            lines.append("no database path")
            return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})
        rows: list[Any] = []
        linked = 0
        try:
            async with aiosqlite.connect(db_path()) as db:
                try:
                    cur = await db.execute("SELECT COUNT(*) FROM channel_discussion_groups")
                    linked = int((await cur.fetchone())[0])
                except Exception:  # noqa: BLE001 - таблицы может не быть
                    linked = 0
                cur = await db.execute(
                    "SELECT channel_id,post_id,group_id,root_message_id "
                    "FROM channel_post_discussions ORDER BY post_id DESC LIMIT 40"
                )
                rows = list(await cur.fetchall())
        except Exception as error:  # noqa: BLE001 - отчёт не должен падать
            lines.append("db error: %s" % error)
            return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})

        def floor_query(db: Any, group_id: int, uid: int) -> str:
            return (
                "SELECT COALESCE(MAX(m.id),0) FROM group_messages m JOIN group_members gm "
                "ON gm.group_id=m.group_id AND gm.telegram_id=? "
                "WHERE m.group_id=? AND m.created_at<gm.joined_at"
            ), (uid, group_id)

        ok = 0
        details: list[str] = []
        async with aiosqlite.connect(db_path()) as db:
            for channel_id, post_id, group_id, root_id in rows:
                channel_id, post_id = int(channel_id), int(post_id)
                group_id, root_id = int(group_id), int(root_id)
                cur = await db.execute(
                    "SELECT id,topic_id,send_as_id,created_at,group_id FROM group_messages "
                    "WHERE id=? AND group_id=?",
                    (root_id, group_id),
                )
                root_row = await cur.fetchone()
                cur = await db.execute(
                    "SELECT COUNT(*) FROM channel_post_comments WHERE channel_id=? AND post_id=?",
                    (channel_id, post_id),
                )
                comments = int((await cur.fetchone())[0])
                cur = await db.execute(
                    "SELECT author_telegram_id FROM channel_messages WHERE channel_id=? AND id=?",
                    (channel_id, post_id),
                )
                author_row = await cur.fetchone()
                author = int(author_row[0]) if author_row else 0
                cur = await db.execute("SELECT pre_history_hidden FROM chat_groups WHERE id=?",
                                       (group_id,))
                hidden_row = await cur.fetchone()
                hidden = int(hidden_row[0]) if hidden_row else 0
                sql, args = floor_query(db, group_id, author)
                cur = await db.execute(sql, args)
                floor_author = int((await cur.fetchone())[0])
                if root_row is not None:
                    ok += 1
                details.append(
                    "ch=%d post=%d group=%d root=%d row=%s topic=%s send_as=%s comments=%d "
                    "pre_history=%d floor_author=%d"
                    % (channel_id, post_id, group_id, root_id,
                       "yes" if root_row is not None else "NO",
                       "-" if root_row is None else str(root_row[1]),
                       "-" if root_row is None else str(root_row[2]),
                       comments, hidden, floor_author)
                )
                if root_row is not None and int(root_row[4]) != group_id:
                    details[-1] += " root_in_other_group=yes"
        lines[1] = "posts=%d with_root=%d roots_ok=%d linked_groups=%d" % (
            len(rows), len(rows), ok, linked)
        lines.extend(details)
        if not details:
            lines.append("no discussion roots yet")
        return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})

    @router.get("/fragment/discussion-log", include_in_schema=False,
                dependencies=[Depends(require_diagnostics_token)])
    async def fragment_discussion_log() -> PlainTextResponse:
        """Последние запросы клиента по тредам: код ответа и параметры ссылки."""
        lines = [PAGE_BUILD, "events=%d" % len(DISCUSSION_EVENTS)]
        lines.extend(list(reversed(DISCUSSION_EVENTS)))
        if not DISCUSSION_EVENTS:
            lines.append("no discussion requests yet")
        return PlainTextResponse("\n".join(lines), headers={"Cache-Control": "no-store"})

    @router.get("/fragment/health", include_in_schema=False)
    async def fragment_health() -> dict[str, object]:
        return {
            "ok": PAGE_PATH.is_file(),
            "bytes": PAGE_PATH.stat().st_size if PAGE_PATH.is_file() else 0,
            "build": PAGE_BUILD,
            "backdrops": len(gift_upgrades.backdrop_palettes()),
        }
