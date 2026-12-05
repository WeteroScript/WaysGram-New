"""Mini app «Fragment»: сервер отдаёт страницу рынка.

Раздел открывается в WebView, поэтому сервер обязан отдать готовую HTML-страницу,
которая сама ходит в наши `/api`-методы. Токен в URL не передаётся: его отдаёт
JavaScript-мост клиента, поэтому страница публичная и не содержит секретов.
"""
import re
from pathlib import Path

from test_messenger_api import client_for, run
from test_star_gifts import env, headers  # noqa: F401

PAGE = Path(__file__).resolve().parents[1] / "static" / "fragment.html"


def test_page_is_served_without_auth(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get("/fragment")
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/html")
            assert "no-store" in response.headers.get("cache-control", "")
            body = response.text
            for marker in ("Юзернеймы", "Подарки", "Инвентарь", "FRAGMENT", "Мои лоты"):
                assert marker in body, marker
            # Fragment UI is a fixed-price marketplace: TON, auctions and serials are absent.
            for removed in ("Подключить TON", "Пополнить за TON", "Минимальная ставка",
                            "Аукцион", "Серийный номер", "/api/me/ton"):
                assert removed not in body, removed
            assert "grid-template-columns: repeat(3, 1fr)" in body
            assert "collectible_traits" in body

    run(scenario())


def test_page_has_no_secrets_and_no_tokens_in_url(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            # Токен приходит мостом, а не из HTML: страница публичная.
            assert "window.WaysGram" in body
            assert "bridge.token()" in body
            assert "?token=" not in body
            assert "?code=" not in body
            assert "localStorage" not in body
            assert not re.search(r"Bearer [A-Za-z0-9_\-]{16,}", body)
            # Никаких сторонних домов.
            assert "http://" not in body and "https://" not in body

    run(scenario())


def test_health_reports_the_page(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get("/fragment/health")
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["ok"] is True
            assert data["bytes"] > 10_000

    run(scenario())


def test_page_calls_only_our_api(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            for route in ("/api/collectibles", "/api/gift-market", "/api/me/fragment/gifts",
                          "/api/telegram/gifts/"):
                assert route in body, route
            assert "/api/gift-market?mine=true&limit=100" in body
            assert "/api/gift-market/catalog" in body
            assert "requestModelArtwork" in body
            assert "requestPatternTexture" in body
            assert "lottie.loadAnimation" in body
            assert "model_document_id" in body
            assert "pattern_document_id" in body
            # Ключ идемпотентности строится по тому же шаблону, что и в клиенте.
            assert '"wg-" + action + "-" + clean' in body
            assert '"Idempotency-Key"' in body

    run(scenario())


def test_pattern_is_rendered_as_a_tinted_repeating_backdrop_texture() -> None:
    body = PAGE.read_text(encoding="utf-8")
    assert "tinted mask" in body and "repeat it behind the gift model" in body
    assert ".pattern-texture" in body
    assert "requestPatternTexture" in body
    assert "patternTextureAsset" in body
    assert "-webkit-mask-repeat: repeat" in body
    assert "mask-repeat: repeat" in body
    # Цвет узора берётся по имени фона (официальная палитра), а не из строки записи.
    assert 'backdropColor(backdrop, "pattern_color")' in body
    assert "node.style.backgroundColor = color" in body
    assert "node.style.maskImage = source" in body
    # The pattern is a tiled texture behind the model, never a foreground sticker.
    assert "pattern-art" not in body
    assert "requestPatternArtwork" not in body
    assert "renderGiftPattern" not in body
    # Keep the pattern's name visible as a trait as well as rendering its artwork.
    assert 'trait(traits, "symbol") || trait(traits, "pattern")' in body


def test_gift_filters_own_listings_and_refresh_interval(env) -> None:
    body = PAGE.read_text(encoding="utf-8")
    for label in ("Collection", "Model", "Backdrop", "Symbol", "Коллекции",
                  "Выбрать все", "Цена по возрастанию", "Цена по убыванию",
                  "Мои лоты", "Снять с продажи", "selected-filters"):
        assert label in body, label
    assert "mine=true" in body
    assert "if (interval > 0 && interval < 10000) { interval = 10000; }" in body
    assert "if (interval >= 10000)" in body
    assert 'kv("Серийный номер"' not in body
    assert "serialOf(" not in body


def test_fragment_inventory_supports_withdrawal_price_and_trait_backdrops() -> None:
    body = PAGE.read_text(encoding="utf-8")
    assert 'class="inventory-withdraw"' not in body
    assert 'id="withdraw-gift"' in body
    assert "/api/me/fragment/gifts/" in body and "/withdraw" in body
    assert "item.price_grams" in body
    assert 'backdropColor(backdrop, "center_color")' in body
    assert 'backdropColor(backdrop, "edge_color")' in body
    assert "fragment_inventory" in body


def test_model_renderer_assets_are_served_locally(env) -> None:
    _path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            for name in ("pako_inflate.min.js", "lottie_light.min.js"):
                response = await client.get("/fragment/assets/" + name)
                assert response.status_code == 200, response.text
                assert response.headers["content-type"].startswith("application/javascript")
                assert len(response.content) > 1_000
            missing = await client.get("/fragment/assets/unknown.js")
            assert missing.status_code == 404

    run(scenario())


def test_page_file_matches_the_repository_copy() -> None:
    assert PAGE.is_file()
    body = PAGE.read_text(encoding="utf-8")
    assert body.startswith("<!doctype html>")
    assert body.count("<section") >= 4


def test_backdrop_palettes_endpoint_feeds_the_card(env) -> None:
    """Страница берёт палитру по имени фона, сервер отдаёт официальную таблицу."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            response = await client.get("/api/gift-backdrops", headers=headers(101))
            assert response.status_code == 200, response.text
            palettes = response.json()["backdrops"]
            assert palettes["black"] == {
                "center_color": 0x363738,
                "edge_color": 0x0E0F0F,
                "pattern_color": 0x6C6868,
                "text_color": 0x8C8F91,
            }
            # Без токена раздел не открывается — страница всегда ходит с ним.
            assert (await client.get("/api/gift-backdrops")).status_code == 401

    run(scenario())


def test_page_paints_a_backdrop_by_its_name_not_by_stored_colours(env) -> None:
    page = PAGE.read_text(encoding="utf-8")
    assert '/api/gift-backdrops' in page
    assert "function paletteFor(backdrop)" in page
    assert "function backdropColor(backdrop, key)" in page
    color_for = page[page.index("function colorFor(item)"):page.index("/* Картинка подарка")]
    assert 'backdropColor(backdrop, "center_color")' in color_for
    assert 'backdropColor(backdrop, "edge_color")' in color_for
    assert "backdrop.center_color" not in color_for
    pattern_for = page[page.index("function patternColorFor(item)"):page.index("function renderPatternTexture(")]
    assert 'backdropColor(backdrop, "pattern_color")' in pattern_for
    # Палитры грузятся до первой отрисовки, иначе карточка успевает покраситься чужими цветами.
    start = page[page.index("function start() {"):page.index('document.addEventListener("DOMContentLoaded", start)')]
    assert 'loadBackdropPalettes().then(' in start


def test_page_carries_the_palette_table_so_the_first_paint_is_correct(env) -> None:
    """Карточка не должна ждать ответа с палитрами: таблица вшита в саму страницу."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            page = (await client.get("/fragment")).text
            assert "window.__WAYSGRAM_BACKDROPS__" in page
            assert '"black"' in page and "3553080" in page  # #363738 центра «Black»
            assert "/*__BACKDROP_PALETTES__*/" not in page
            assert "__PAGE_STAMP__" not in page
            health = (await client.get("/fragment/health")).json()
            assert health["backdrops"] > 40
            assert health["build"]

    run(scenario())


def test_page_seeds_palettes_from_the_embedded_table(env) -> None:
    page = PAGE.read_text(encoding="utf-8")
    assert "window.__WAYSGRAM_BACKDROPS__" in page
    seed = page[page.index("var backdropPalettes"):page.index("var artCache")]
    assert "__WAYSGRAM_BACKDROPS__" in seed


def test_page_drops_invisible_characters_when_matching_a_palette() -> None:
    page = PAGE.read_text(encoding="utf-8")
    body = page[page.index("function backdropKey(value)"):page.index("function paletteFor(")]
    # Всё, кроме букв и цифр, выбрасывается — иначе невидимый символ в имени
    # «Black» промахивается мимо таблицы и карточка красится цветами записи.
    assert "normalize(\"NFKC\")" in body
    assert "replace(/[^0-9a-zа-я\\s]+/gi, \"\")" in body


def test_backdrop_report_is_plain_text_and_shows_codepoints(env, monkeypatch) -> None:
    """Авторизованный отчёт содержит имя посимвольно."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "test-diagnostics-token")
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            assert (await client.get("/fragment/backdrop-report")).status_code == 404
            response = await client.get("/fragment/backdrop-report", headers={"X-Internal-Token": "test-diagnostics-token"})
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/plain")
            body = response.text
            assert body.startswith("Fragment · 28.11.2026")
            assert "backdrops=80" in body
            assert "no collectible rows with a backdrop name" in body

    run(scenario())


def test_gift_report_lists_catalogue_names(env, monkeypatch) -> None:
    """Авторизованный отчёт содержит имена коллекций."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "test-diagnostics-token")
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            assert (await client.get("/fragment/gift-report")).status_code == 404
            response = await client.get("/fragment/gift-report", headers={"X-Internal-Token": "test-diagnostics-token"})
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/plain")
            body = response.text
            assert body.startswith("Fragment · 28.11.2026")
            assert "names=" in body and "with_attributes=" in body

    run(scenario())


def test_discussion_report_lists_roots(env, monkeypatch) -> None:
    """Авторизованный отчёт содержит статистику по обсуждениям."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "test-diagnostics-token")
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            assert (await client.get("/fragment/discussion-report")).status_code == 404
            response = await client.get("/fragment/discussion-report", headers={"X-Internal-Token": "test-diagnostics-token"})
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/plain")
            body = response.text
            assert body.startswith("Fragment · 28.11.2026")
            assert "posts=" in body and "roots_ok=" in body

    run(scenario())


def test_discussion_log_shows_client_requests(env, monkeypatch) -> None:
    """Журнал тредов: по нему видно, какой из трёх запросов вернул пусто."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "test-diagnostics-token")
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            assert (await client.get("/fragment/discussion-log")).status_code == 404
            empty = await client.get("/fragment/discussion-log", headers={"X-Internal-Token": "test-diagnostics-token"})
            assert empty.status_code == 200, empty.text
            assert empty.headers["content-type"].startswith("text/plain")
            assert "events=" in empty.text

    run(scenario())


def test_gift_card_has_no_debug_text(env) -> None:
    """Отладочный блок снимался после проверки: в карточке лота лишнего текста нет."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            assert "debugLines" not in body
            assert 'class="diag"' not in body
            assert "__PAGE_STAMP__" not in body
            assert "page-stamp" not in body

    run(scenario())


def test_prices_use_own_svg_icons_instead_of_emoji(env) -> None:
    """Звезда и Gram — свои SVG, а не ⭐/💎: эмодзи рисует системный шрифт, и на MIUI
    они выглядели по-разному в одной и той же строке цены."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            # Эмодзи в разметке больше нет вовсе.
            assert "\u2b50" not in body
            assert "\U0001f48e" not in body
            # Спрайт с обеими картинками и иконка-хелпер.
            assert '<symbol id="i-star"' in body
            assert '<symbol id="i-gram"' in body
            assert 'href="#i-' in body
            assert "function ico(name)" in body
            assert "function currencyIcon(currency)" in body
            # Цена строится через иконку, а не через esc(текст с эмодзи).
            label = body[body.index("function priceLabel(item, amount)"):]
            label = label[:label.index("function currencyField")]
            assert "currencyIcon(" in label
            assert "esc(" not in label
            # В <option> SVG не вставить, поэтому иконка живёт рядом с полем.
            assert "function currencyField(id, selected)" in body
            assert "function bindCurrencyField(id)" in body
            assert 'bindCurrencyField("list-currency")' in body
            assert 'bindCurrencyField("sell-currency")' in body

    run(scenario())


def test_color_hex_converts_numbers_and_keeps_short_hex() -> None:
    """Число из API — всегда число: 921359 (0x0E0F0F) не должно стать «#921359».

    Именно на этом ломался фон «Black»: тёмно-серый край превращался в маджентовый,
    а центр (3553080, семь цифр) оставался правильным — отсюда маджентовый градиент.
    """
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        import pytest

        pytest.skip("node недоступен: JS-функцию нечем выполнить")
    page = PAGE.read_text(encoding="utf-8")
    start = page.index("function colorHex(value)")
    body = page[start:page.index("function backdropKey(value)")]
    values = [921359, 3553080, 16777215, 0, "#fff", "#0e0f0f", None, "", 0x6C6868]
    script = (
        body
        + "var out = " + json.dumps(values) + ".map(colorHex);"
        + "process.stdout.write(JSON.stringify(out));"
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "#0e0f0f", "#363738", "#ffffff", "#000000", "#fff", "#0e0f0f", "", "", "#6c6868",
    ]


def test_grids_do_not_play_the_model_animation(env) -> None:
    """Модель играет только внутри лота: в сетке рынка и инвентаря карточки статичные."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            grid = body[body.index("function drawGrid"):body.index("function withdrawGift")]
            # Модель в сетке видна, но неподвижна: последний аргумент включает staticOnly.
            assert 'requestModelArtwork(item, tile.querySelector(".model-art"), img, emoji, Number(tile.dataset.index) < 6, true)' in grid
            assert "artwork(item.telegram_gift_id, img, emoji)" in grid
            assert 'requestPatternTexture(item, tile.querySelector(".pattern-texture"), false)' in grid
            # В карточке лота модель по-прежнему запускается и играет.
            detail = body[body.index("function openGift(item, owned)"):]
            assert "requestModelArtwork(item, detailArt" in detail

    run(scenario())


def test_pattern_repeats_with_padding_without_growing_the_symbol(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            assert "var tileSize = eager ? 51 : 36;" in body
            assert "tile.width = tile.height = 144;" in body
            assert "drawImage(image, 24, 24, 96, 96)" in body
            assert 'maskSize = size + " " + size' in body

    run(scenario())


def test_actions_ask_for_confirmation(env) -> None:
    """«Купить», «Вывести» и «Снять с продажи» сначала спрашивают подтверждение."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            assert "function confirmAction(title, detail, options)" in body
            assert 'document.addEventListener("click"' in body
            for title in ("Купить этот подарок?", "Купить этот юзернейм?",
                          "Вывести подарок из Fragment?", "Снять лот с продажи?"):
                assert title in body, title
            # Метка стоит на всех кнопках, которые меняют деньги и владение.
            assert body.count("data-confirm=") >= 5
            for button in ("buy", "buy-gift", "withdraw-gift", "unlist", "unlist-gift"):
                marker = 'id="' + button + '"'
                index = body.index(marker)
                window = body[index:index + 260]
                assert "data-confirm" in window, button

    run(scenario())


def test_views_and_modals_are_animated(env) -> None:
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            for rule in ("@keyframes wg-fade", "@keyframes wg-fade-up", "@keyframes wg-pop",
                         ".view:not([hidden]) { animation:", ".modal {", ".modal-backdrop {",
                         "prefers-reduced-motion"):
                assert rule in body, rule

    run(scenario())


def test_gram_icon_is_a_white_diamond_with_a_blue_sparkle(env) -> None:
    """Gram — как на скриншоте: белый камень и синяя четырёхлучевая искра."""
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            symbol = body[body.index('<symbol id="i-gram"'):]
            symbol = symbol[:symbol.index("</symbol>")]
            assert 'fill="#ffffff"' in symbol
            assert "#3390ec" in symbol
            # Искра — одна фигура с четырьмя лучами (кривые, а не ромб).
            assert symbol.count("C") >= 4

    run(scenario())


def test_static_model_stops_animation_and_keeps_the_first_frame(env) -> None:
    """Неподвижная модель: Lottie без автоплея на первом кадре, видео на паузе.

    Раньше сетка вообще не просила модель и показывала базовый стикер коллекции —
    у лотов с моделью «пропадал» их собственный вид.
    """
    path, app = env

    async def scenario() -> None:
        async with await client_for(app) as client:
            body = (await client.get("/fragment")).text
            assert "function renderGiftModel(item, node, img, emojiNode, staticOnly)" in body
            assert "function requestModelArtwork(item, node, img, emojiNode, eager, staticOnly)" in body
            assert "loop: !staticOnly," in body
            assert "autoplay: !staticOnly," in body
            assert "animation.goToAndStop(0, true)" in body
            assert "video.autoplay = !staticOnly;" in body
            assert "if (!staticOnly) { activeModelPlayers.push" in body

    run(scenario())
