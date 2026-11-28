# Разбор шести дефектов WaysGram: причины и точки в коде

Диагностическая часть ниже написана до правок; исправления и их проверка — в разделе
«Что исправлено» (коммит `3bf95d4`).
Все ссылки — `файл:строка` по состоянию ветки `arena/14d0f8a0-waysgram-new` (база `3398397`).
Android-код читался в мирроре `android-source/`; источником правды для сборки остаются
`WaysGram-Android.zip.part1…part5` (см. `docs/android-source-mirror.md`), поэтому правки придётся
вносить через `scripts/repack_android_source.py`.

## Что дало снятие обфускации

Сборка **46139239966** (`diagnostics_only`, коммит `3398397`) завершилась успешно; шаг 13
«Share obfuscated crash class mappings» выложил в комментарий к коммиту строки из
`TMessagesProj_App/build/outputs/mapping/afatRelease/mapping.txt`:

```text
org.telegram.ui.Components.UniversalAdapter -> org.telegram.ui.Components.g71:
org.telegram.ui.Components.BottomSheetWithRecyclerListView -> org.telegram.ui.Components.za:
```

То есть в трейсе из отчёта:

* `za.<init>(:89/:21)` — конструктор `BottomSheetWithRecyclerListView`;
* `vg.s1.x(:22)` — переопределённый `createAdapter()` конкретной шторки подарков;
* `org.telegram.ui.Components.g71.O/N/<init>` — внутренние (анонимные/вложенные) классы
  `UniversalAdapter`, переименованные R8 (в дампе шага 13 попали только два внешних класса,
  поэтому точные имена `$O`/`$N` не восстанавливаются — для механизма это не важно);
* `gh.a.run(:1748)` — вызов `Utilities.Callback2.run(...)`, то есть лямбда `fillItems`.

Этого хватило, чтобы найти конкретную строку, падающую в `NullPointerException`
(`ArrayList.isEmpty()` на `null`), — см. дефект 1.

## Сводка

| № | Симптом | Слой | Виновник | Уверенность |
|---|---|---|---|---|
| 1 | NPE в шторке подарков (R8-трейс) | клиент | `Gifts/GiftSheet.java:1166` + `:188` (поле ещё `null` при вызове из `super(...)`) | высокая, точная строка |
| 2 | Платная реакция исчезает через ~5 с | клиент (+сервер как триггер) | `StarsController.java:1769/1932/1987-1995/2018-2105`, откат `:1984/:2008/:2080`, `MessageObject.java:3952-3980`, `WaysGramMapper.java:645-660` | высокая по механизму, средняя по тому, какая из ветвей срабатывает у пользователя |
| 3 | «Разрешения» не сохраняются | клиент | `WaysGramChats.java:1229-1289`, `ChatUsersActivity.java:286/869/307-311`, `TLRPC.java:255-334` | высокая |
| 4 | «Этот пост был удалён из группы для обсуждения» | сервер | `messenger_api.py:20965-20966` (+ `:5843-5862`, `:21045-21072`) | воспроизведено тестом |
| 5 | Premium-эффект emoji повторяется/дёргается | клиент | `EmojiAnimationsOverlay.java:280-419` (`:413-419`), `:431-450`, `ChatActivity.java:33886-33901` | высокая по механизму |
| 6 | Карточка Fragment: backdrop «Black» рисуется маджентой | фронтенд (`static/fragment.html`) + слабая валидация на сервере | `fragment.html:536-559`, `:726-736`, `:1292-1298`, `:517-531`; `gift_upgrades.py:316-345/236-245` | средняя (нужен JSON конкретного подарка) |

---

## 1. NPE в шторке подарков (R8: `vg.s1.Y(:298)`)

**Симптом.** Падение `NullPointerException: Attempt to invoke virtual method 'boolean
java.util.ArrayList.isEmpty()' on a null object reference` при открытии шторки подарков.

**Цепочка вызовов (снизу вверх по трейсу, сверху вниз по исполнению).**

1. `GiftSheet.<init>` (`android-source/.../ui/Gifts/GiftSheet.java:211-213`) первым делом вызывает
   `super(context, null, false, false, false, null)` — вариант с `hasFixedSize == false`.
2. `BottomSheetWithRecyclerListView.<init>` в ветке `else` вызывает `resetAdapter(context)`
   (`Components/BottomSheetWithRecyclerListView.java:463`), а `resetAdapter` — абстрактный
   `createAdapter(recyclerListView)` (`:588-589`). То есть **переопределённый метод вызывается из
   конструктора суперкласса** — это и есть `za.<init>` → `vg.s1.x(:22)` в трейсе.
3. `GiftSheet.createAdapter` (`GiftSheet.java:1106-1110`) создаёт
   `new UniversalAdapter(..., this::fillItems, ...)`.
4. Конструктор `UniversalAdapter` заканчивается вызовом `update(false)`
   (`Components/UniversalAdapter.java:164`) → `updateInternal(false)` (`:303-318`), где сразу
   выполняется `fillItems.run(items, this)` — это кадр `gh.a.run(:1748)`.
5. Вызывается `GiftSheet.fillItems` (`GiftSheet.java:1112`), и на строке **1166**:

   ```java
   final boolean hasWaysGramMyGifts = waysGramMyGiftsLoading || !waysGramMyGifts.isEmpty();
   ```

   Поле объявлено как

   ```java
   private final ArrayList<TL_stars.SavedStarGift> waysGramMyGifts = new ArrayList<>(); // :188
   ```

**Почему `null`.** Инициализаторы полей подкласса выполняются **после** возврата из
`super(...)`. В момент, когда суперкласс через `createAdapter()` вызывает `fillItems`, поля
`waysGramMyGifts`, `premiumTiers`, `tabs`, `myGifts`, `topView`, `starsHeaderView` и т.д. ещё не
присвоены. Остальные обращения в `fillItems` защищены (`premiumTiers != null` — `:1121`,
`myGifts != null` — `:1155`, `tabs` — локальная переменная), а строка 1166 — единственная
без проверки, и как раз она добавлена фичей WaysGram («мои подарки» в шторке подарков).
Это ровно `java.util.ArrayList.isEmpty()` на `null`: тип поля — `ArrayList`.

**Почему это регрессия.** Поле и его использование — WaysGram-код (`waysGramMyGifts`,
`waysGramMyGiftsLoading`, `waysGramMyGiftsRequestStarted`), добавленный поверх штатного
`GiftSheet`. Падение детерминированное: `fillItems` доходит до 1166 при каждом открытии шторки.

**Затронутые/незатронутые шторки.** Тот же hazard (работа с состоянием до инициализации
подкласса) есть у всех наследников `BottomSheetWithRecyclerListView`:
`SendGiftSheet.java:944-945`, `AcquiredGiftsSheet.java:87-88` (там `fillItems` начинается с
`if (gifts == null) return;` — поэтому не падает), `StarGiftSheet.java:910-912` (собственный
`Adapter`, `UniversalAdapter` не используется). Фактически падает именно `GiftSheet`.

**Направление правки (без изменений в этой ветке).**
* минимально — `(waysGramMyGifts != null && !waysGramMyGifts.isEmpty())` в `:1166`;
* системно — не строить адаптер из конструктора суперкласса: `BottomSheetWithRecyclerListView`
  должен вызывать `createAdapter()`/`createDefaultAdapter()` после конструктора (например, из
  `onViewCreated`/`show`), либо наследники должны переживать вызов `fillItems` до собственной
  инициализации (guard-ы на все поля, читаемые в `fillItems`).

---

### 1а. Вторая ступень того же падения: `subtitleStarsView.animate()` на null

Первый NPE (`waysGramMyGifts.isEmpty()`) закрыл дорогу дальше, и после правки трейс сместился на
следующую строку того же конструкторского вызова:
`NullPointerException: Attempt to invoke virtual method 'android.view.ViewPropertyAnimator
android.view.View.animate()' on a null object reference` в кадре `vg.s1.Y`.

Источник — `fillItems` вызывает `setShowCollectiblesInfo(...)` (`GiftSheet.java:1229`), а тот анимирует
`subtitleStarsView`/`subtitleCollectiblesStarsView`, создаваемые в **теле** конструктора
(`:356`, `:368`), то есть позже `super(...)`. Худший случай совпадает: при вызове из конструктора
`self == false`, `dialogId == 0`, `selectedTab` уже равен индексу вкладки «Коллекционные», поэтому
`show == true`, ранний выход `if (show == shownCollectiblesInfo)` не срабатывает и выполняется
`subtitleStarsView.animate()` на `null`.

Правка: `setShowCollectiblesInfo` выходит, пока вьюхи не созданы, и **не** запоминает значение —
конец конструктора вызывает `adapter.update(false)`, и метод отрабатывает второй раз уже с вьюхами:

```java
if (subtitleStarsView == null || subtitleCollectiblesStarsView == null) {
    return;
}
```

Заодно список `waysGramMyGifts` в `fillItems` заменён на локальный `waysGramGifts`
(`waysGramMyGifts != null ? waysGramMyGifts : new ArrayList<>()`), поэтому цикл по нему тоже
не может упасть до инициализации поля.

---

## 2. Платная реакция исчезает примерно через 5 секунд

**Симптом.** После отправки платной реакции чип со звёздами виден, затем пропадает примерно
через 5 секунд.

**Ключевая константа.** `StarsController.REACTIONS_TIMEOUT = 5_000` (`ui/Stars/StarsController.java:1769`)
— это ровно наблюдаемая задержка. Схема жизненного цикла:

1. Тап по ⭐ в шторке → `StarsReactionsSheet:551-559` →
   `sendPaidReaction(msg, act, total, false, true, peer)`; `PendingPaidReactions.add(..., affect=false)`
   только накапливает `not_added`, оптимистичного добавления нет.
2. `animate3dIcon` (`StarsReactionsSheet:832-1010`) вызывает `pending.apply()` при `t > 0.95`
   (≈800 мс) и повторно в `onAnimationEnd` (под флагом `applied`). `apply()`
   (`StarsController.java:1953-1976`) делает `messageObject.addPaidReactions(+not_added, true, peer)`
   и рассылает `didUpdateReactions` — «мои звёзды» рисуются локально.
3. `apply()` также запускает таймер: `AndroidUtilities.runOnUIThread(closeRunnable, REACTIONS_TIMEOUT)`
   (`:1932`, повторно `:1967`).
4. Через 5 с `close()` (`:1987-2000`) вызывает `commit()` (`:2018-2105`), который отправляет
   `TL_messages_sendPaidReaction`. **Важно:** `currentPendingReactions = null` выставляется в
   `close()` (`:1993-1995`) до ответа сервера.
5. `WaysGramMessages.sendPaidReaction` (`tgnet/WaysGramMessages.java:246-300`) переводит это в
   `POST /api/channels/{id}/messages/{mid}/paid-reactions`, затем делает
   `GET .../messages?message_ids={mid}` и собирает `TL_updateMessageReactions` из **этого**
   ответа (`WaysGramMapper.readReactions`).

**Почему чип пропадает.** Есть две ветви, обе приводят к откату ровно на 5-й секунде:

* **Ошибка коммита.** Любая ошибка (`PAID_REACTIONS_UNAVAILABLE` при
  `!(req.peer instanceof TL_inputPeerChannel) || isGroupChannel(peer.channel_id)`,
  `PAID_REACTION_INVALID`, 403 от сервера при `owner == sender` или выключенных платных
  реакциях, `BALANCE_TOO_LOW`) попадает в `commit()`-обработчик и выполняет
  `messageObject.addPaidReactions(-amount, wasChosen, ...)` (`StarsController.java:2080-2086`,
  для баланса — `:2026-2032`). Оптимистичные `+N` отменяются, чип обнуляется/исчезает.
* **Пустой/неполный ответ GET.** Если `messages` в ответе пуст, `WaysGramMessages:283-296`
  оставляет `new TLRPC.TL_messageReactions()` — то есть «успешный» апдейт с **нулевым** набором
  реакций. `MessagesController:20729-20736` подмешивает pending только если
  `getPendingPaidReactions(...) != 0`, а он уже `0` (`:1993-1995`, `:2150-2154`), после чего
  `ChatActivity:23559` → `MessageObject.updateReactions` **заменяет `message.reactions` целиком**
  (`messenger/MessageObject.java:3952-3980`) на пустой набор.

**Дополнительный дефект (даже при успешном ответе).** `WaysGramMapper.addPaidReaction`
(`tgnet/WaysGramMapper.java:645-660`) кладёт в `results` только `TL_reactionCount` с
`reaction = TL_reactionPaid` и `count = paid_stars`, `chosen = my_paid_stars > 0`. Он **не
создаёт `MessageReactor`** в `top_reactors`. В результате:

* `MessageObject.getMyPaidReactionPeer()` (`:12313+`) после апдейта возвращает `null` — состояние
  «я платил» в интерфейсе теряется (чип остаётся, но «мой» статус и аватар реактора — нет);
* `ReactionsLayoutInBubble.equalsTLReaction` (`Components/Reactions/ReactionsLayoutInBubble.java:155-163`)
  знает только `TL_reactionEmoji`/`TL_reactionCustomEmoji` и для `TL_reactionPaid` всегда
  возвращает `false`, поэтому `updateReactions` не переносит `chosen`/`lastDrawnPosition` со
  старого объекта — чип пересоздаётся и «прыгает».

**Проверка сервера.** Скриптом `docs/diagnostics/2026-11-28/probe_bug2.py` (создание канала, включение платных
реакций, `POST .../paid-reactions` с `Idempotency-Key`) получено: `POST 200
{stars:5, balance_after:995, total_stars:5}`, а `GET ...?message_ids=` и список истории содержат
`paid_stars`/`my_paid_stars`. 403 `PAID_REACTIONS_UNAVAILABLE` — когда платит владелец канала или
`paid_reactions_enabled = 0`. То есть данные сервера в порядке: пропажа — клиентская реакция на
ошибку или на пустой ответ.

**Дополнение.** `ChatActivity:24960` на `starBalanceUpdated` обновляет только верхнюю панель,
оверлей и «закреплённый» блок, но не инвалидирует ячейку сообщения, поэтому после отката
перерисовка может приходить с задержкой/не приходить вовсе.

**Направление правки.**
1. Не обнулять pending до подтверждения: `currentPendingReactions` должен жить до ответа сервера
   (или до `MessageObject.updateReactions` с непустым `paid_stars`).
2. В `WaysGramMessages.sendPaidReaction` пустой `messages`/отсутствие нужного id считать ошибкой
   (`502 REACTION_RESPONSE_INVALID`), а не отдавать пустые реакции.
3. В `WaysGramMapper.addPaidReaction` дополнительно заполнять `top_reactors` (`MessageReactor`
   c `my = true`, `peer_id`, `count`/`stars`), чтобы `getMyPaidReactionPeer()` продолжал работать.
4. Научить `equalsTLReaction` сравнивать `TL_reactionPaid` (`reaction1 instanceof TL_reactionPaid`).
5. По `starBalanceUpdated` инвалидировать видимые ячейки с платными реакциями.

**Что осталось неподтверждённым.** Какая именно ветвь (ошибка коммита или пустой GET) сработала
у пользователя — зависит от состояния канала (владелец ли он, включены ли платные реакции,
не попадает ли сообщение под фильтр видимости в `messages?message_ids=`). Различить можно по
логу `WaysGramTransport`/`WaysGramApi` на устройстве: `403/400` — ветвь ошибки, `200` с пустым
`messages` — ветвь пустого набора.

---

## 3. Экран «Разрешения» не сохраняет часть настроек

**Симптом.** В «Права участников»/«Разрешения» группы часть переключателей после сохранения и
повторного открытия экрана возвращается в прежнее состояние.

**Механизм.** Маска сервера (`chat_groups.default_send_restrictions`) ↔ флаги `TL_chatBannedRights`
переводятся в обе стороны, но бит 2 (фото) имеет **два имени** на клиенте: `send_media` и
`send_photos`.

* Чтение: `WaysGramChats.bannedRightsFor` (`tgnet/WaysGramChats.java:1229-1262`)
  `rights.send_media = (mask & 2) != 0;` **и** `rights.send_photos = (mask & 2) != 0;`.
  После `normalized()` (`:230-232` → `TLRPC.TL_chatBannedRights.clone`, `tgnet/TLRPC.java:242-248`,
  это serialize→deserialize) восстанавливаются только биты 0 и 1 (`:1259-1261`).
* Запись: `WaysGramChats.sendRestrictionMask` (`:1265-1289`)
  `if (rights.send_media || rights.send_photos) mask |= 2;` — то есть бит 2 включается от
  **любого** из двух флагов.
* UI: `ChatUsersActivity` копирует все флаги из `currentChat.default_banned_rights`
  (`:281-306`), чекбокс «Фото» меняет **только** `send_photos` (`:869`); `send_media` меняет
  лишь мастер-переключатель «Медиа» `setSendMediaEnabled` (`:3882-3900`).

Итог: если в маске был бит 2, то после чтения `send_media == true`. Администратор снимает запрет
«Фото» → `send_photos = false`, но `send_media` остаётся `true` → `sendRestrictionMask` снова
ставит бит 2 → на сервер уходит та же маска. После перезапуска/переоткрытия запрет «Фото» снова
включён. Обратный эффект у мастера «Медиа»: он выключает заодно `embed_links`, `send_polls`,
`send_reactions` (`:3883-3898`), которые в «медиа» не входят.

**Второй источник расхождений — проводная нормализация TL.** `TL_chatBannedRights.readParams`
(`tgnet/TLRPC.java:255-283`) при `send_media == true` разворачивает его в шесть флагов
(`send_photos`, `send_videos`, `send_roundvideos`, `send_audios`, `send_voices`, `send_docs`), а
`serializeToStream` (`:285-334`) сворачивает обратно:
`send_media = все шесть медиа-флагов`, `send_messages = send_plain && send_media && send_stickers`.
Любой кругооборот через `clone()` (а `normalized()` используется и в `bannedRightsFor`) теряет
частичные наборы: «запрещены только фото» после сериализации выглядит как «медиа разрешены,
текст запрещён». Отсюда и обходной костыль в `ChatUsersActivity:307-311`, который обнуляет все
шесть медиа-флагов, если агрегат `send_media == false`, а все шесть включены.

**Сервер.** `PUT /api/groups/{id}/send-permissions` (`authbot/messenger_api.py:19949-19975`)
проверяет только диапазон (`0 <= mask <= MAX_SEND_RESTRICTIONS`) и пишет маску **как есть**;
`send_restrictions` (`:5696-5709`) лишь дополняет маски версии 0. Значит сохранение маски на
сервере корректно, дефект целиком на клиенте.

**Направление правки.** Сделать `send_media`/`send_messages` строго производными и не
участвующими в обратном преобразовании: в `bannedRightsFor` не выставлять `send_media`, в
`sendRestrictionMask` не учитывать `send_media`, в `ChatUsersActivity` не копировать агрегат в
рабочее состояние (или явно пересчитывать его после каждого изменения). Мастер «Медиа» должен
менять только шесть медиа-флагов.

---

## 4. «Этот пост был удалён из группы для обсуждения» (воспроизведено)

**Воспроизведение** (`docs/diagnostics/2026-11-28/probe_bug4b.py`): группа + `PUT /api/groups/{gid}/settings
{"pre_history_hidden": true}` → `GET /api/channels/{cid}/discussion?...` возвращает
`root_message_id = 1` → `GET /api/groups/{gid}/messages?message_ids=1` → `{"messages": [],
"next_after_id": 0}`, при этом `GET /api/groups/{gid}/threads/1/replies?include_root=true`
возвращает `ids: [1]`.

**Механизм.**

1. Авто-членство в группе обсуждений ставит `joined_at = now`:
   `join_discussion_group_for_channel` (`authbot/messenger_api.py:21045-21072`, `INSERT ...
   VALUES(?,?,'member',int(time.time()))`, `:21066-21070`).
2. `group_history_floor` (`:5843-5862`) для `role = 'member'` при `pre_history_hidden = 1`
   возвращает `MAX(id)` сообщений с `created_at < joined_at` — то есть все сообщения, созданные
   до входа в группу (включая корневой пост обсуждения, который создан раньше).
3. `list_group_messages` (`:20890-20976`) применяет floor **даже в ветке явных id**:
   `... AND id>?` с `history_floor` в параметрах (`:20965-20966`), хотя фильтр, скрывающий
   корневые посты, для явных id уже отключён (`:20941-20944`). Поэтому запрос по `message_ids=1`
   возвращает пусто, а `/threads/{root}/replies` (другой запрос) — возвращает.
4. Клиент: `processLoadedDiscussionMessage` (`ui/ChatActivity.java:36513` и далее) при пустой
   истории сбрасывает `history`/`discussionMessage`, и на `:36622` показывает
   `R.string.ChannelPostDeleted` — «Этот пост был удалён из группы для обсуждения».

**Почему только у части пользователей.** Нужны одновременно `pre_history_hidden = 1`, роль
`member` и корневой пост, созданный до `joined_at` — то есть обычный подписчик, впервые
открывающий комментарии к старому посту.

**Направление правки (предпочтительное).** В explicit-ids ветке не применять floor к строкам,
у которых есть запись в `channel_post_discussions` (корень обсуждения — это «ссылка», а не
история группы): добавить в условие `AND (id > ? OR EXISTS (... d.root_message_id =
group_messages.id))` либо вычислять floor как `min(history_floor, root_id − 1)` для таких id.
Альтернатива — не стампить `joined_at = now` при авто-джойне в группу обсуждений (брать
`created_at` группы/канала), но это меняет семантику «до вступления» для всей группы, поэтому
точечное исключение корней предпочтительнее.

---

## 5. Premium-эффект emoji повторяется и «дёргается»

**Симптом.** Анимация премиум-эффекта emoji проигрывается повторно/с рывками (в том числе после
завершения), вместо одного проигрывания.

**Механизм — самоперезапуск в `draw()`.** `EmojiAnimationsOverlay.draw(Canvas)`
(`ui/EmojiAnimationsOverlay.java:280`) для каждого объекта в `drawingObjects`:

```java
} else if (drawingObject.imageReceiver.getLottieAnimation() != null && !....isRunning()) {
    drawingObject.imageReceiver.getLottieAnimation().setCurrentFrame(0, true);   // :416
    drawingObject.imageReceiver.getLottieAnimation().start();                    // :417
}
```

(`drawingObject.wasPlayed = true` — `:414`.) То есть как только lottie доиграл и остановился, но
объект ещё не удалён из списка, кадр сбрасывается в 0 и анимация стартует снова. Удаление
происходит только когда объект помечен `removing` (`:333-347`), а `removing` ставится по условиям
позиции/скролла и по `isPremiumSticker`-границам — то есть не по факту завершения. В результате
`setAutoRepeat(0)` (`:541`, `:785`) обходится ручным перезапуском, и эффект крутится по кругу,
а на границах списка даёт рывки (объект то помечается `removing`, то нет).

**Второй источник — несколько объектов на одно сообщение.** `createDrawingObject`
(`:628-...`) считает совпадения по `messageId` (`:634-643`), но прерывает создание только когда
у существующего объекта нет lottie либо он ещё генерирует кэш; для premium-стикера при
`sendTap = false` второй объект допускается. Плюс отдельный путь `showAnimationForCell`
(`:495-515`) возвращает `false` лишь при тех же условиях. Поэтому повторный триггер (тап по
сообщению, повторный показ ячейки) может дать два наложенных эффекта — визуально «джиттер».

**Третий источник — рассинхрон с флагом «уже проигран».** Гейт в `ChatActivity.java:16373`:
`... && !messageObject.messageOwner.premiumEffectWasPlayed && emojiAnimationsOverlay.isIdle() ...`,
где `isIdle()` — это `drawingObjects.isEmpty()` (`EmojiAnimationsOverlay.java:944-945`). Флаг
`premiumEffectWasPlayed = true` ставится в `onTapItem` (`:447-450`), но `ChatActivity.restartSticker`
(`ui/ChatActivity.java:33886-33901`) перезапускает **только** lottie стикера
(`drawable.restart()`), не трогая ни флаг, ни оверлей: стикер начинает заново, оверлей считает
эффект проигранным (или наоборот), отсюда рассинхрон и повторный проигрыш.

**Направление правки.** Удалять объект из `drawingObjects` по завершении анимации (по
`onAnimationEnd`/`framesCount - 2`, как это сделано для других типов), убрать ветку
`setCurrentFrame(0)/start()` из `draw()`, дедуплицировать объекты строго по `messageId` для всех
типов (включая premium-стикеры и реакции), а в `restartSticker` согласованно сбрасывать
`premiumEffectWasPlayed`/скрывать оверлей для этого сообщения.

---

## 6. Карточка подарка в Fragment: backdrop «Black» рисуется маджентой

**Симптом.** У Plush Pepe #317 указан backdrop «Black», модель Gucci Leap, символ Diamonds, а
карточка залита маджентой.

**Что проверено на сервере.**

* Трейты роллятся из живых строк Telegram: `gift_upgrades.roll_traits` (`:348-404`) →
  `_live_slot` (`:336-345`) → `_live_traits` (`:316-334`), где для backdrop копируются
  `center_color`, `edge_color`, `pattern_color`, `text_color` как `int(row.get(key) or 0)`
  **без проверки, что четыре цвета действительно принадлежат записи с этим именем**, и без
  защиты от нулей; `_backdrop_traits` (`:236-245`) при отсутствии полей подставляет `0`.
* При чтении API пытается это исправить: `messenger_api._enrich_collectible_backdrop_colors`
  (`:572-621`) находит backdrop по имени в официальном пуле подарка (`pool_for_gift`) и
  перезаписывает цвета; вызывается из `gift_inventory` (`:7061`) и из листингов маркета (`:9890`).
  Проба (`docs/diagnostics/2026-11-28/probe_bug6.py`, seed `user_gifts.attributes_json` с «Black» и цветами
  маженты) подтвердила: `GET /api/me/gifts` вернул именно палитру Black
  (`0x363738 / 0x0E0F0F / 0x6C6868 / 0x8C8F91`), то есть на этом пути сервер цвета исправляет.
  Значит «маджента» попадает на экран, если `pool_for_gift` не нашёл пул/имя (старый
  `telegram_gift_id`, отсутствующий пул) — тогда в ответ уходят чужие или нулевые цвета.

**Что происходит во фронтенде (главная причина того, что видно на скриншоте).** Детальная
карточка собирается в `authbot/static/fragment.html:1292-1298`: `.big-art` с CSS-фоном
`colorFor(item)` и **двумя** независимыми слоями картинки внутри:

* `colorFor` (`:517-531`) строит `radial-gradient(circle at 50% 40%, center_color 0%, edge_color 100%)`;
  при `.big-art { height: 200px }` (`:196-201`) и ширине ~350 px весь видимый прямоугольник
  попадает внутрь «центрального» стопа — карточка почти однотонная, направление градиента
  произвольное (не как в Fragment);
* поверх градиента — `<img>` (`:201`, `z-index: 1`) из `artwork()` (`:536-559`), который тянет
  `/api/telegram/gifts/{id}/sticker` и **безусловно** ставит `img.hidden = false` (`:542`, `:555`);
  параллельно `requestModelArtwork` → `renderGiftModel` (`:726-736`) по завершении загрузки модели
  делает `img.hidden = true`. Кто ответил позже, тот и определяет вид: если «стикер» пришёл
  после модели, поверх градиента остаётся непрозрачная каталожная картинка подарка с запечённым
  в неё цветом (у Plush Pepe — маджентовым), а `.model-art` с `z-index: 2` (`:166-173`) рисуется
  всего лишь «поверх» неё. Backdrop «Black» при этом не виден вообще;
* `.pattern-texture` (`:159-167`, `:815-836`) тинтуется `pattern_color` того же (возможно,
  неверного) backdrop — узор тоже уезжает по цвету.

Пиксельная выборка из присланного скриншота (1080×2400): углы `#311a2c` / `#802a59`,
середина слева `#792153`, узор `#711e4c` — насыщенная маджента, тогда как палитра Black —
`#363738`/`#0e0f0f`. Ни один из цветов `COLORS` (`:407`) на это не похож, то есть это не
fallback-палитра `colorFor`, а именно непрозрачная картинка поверх градиента.

**Направление правки.**
1. Для коллекционных подарков (есть `collectible_traits`) не показывать каталожный `sticker`:
   либо не вызывать `artwork()`, либо в `artwork()` уважать уже показанную модель
   (`if (!img.hidden) return;` и не включать `img`, если `model-art` активен) — сейчас это гонка
   двух `fetch`.
2. Валидировать цвета на сервере: `_live_traits` должен отбрасывать/чинить набор, не совпадающий
   с палитрой записи с тем же именем, и не отдавать нули (`_backdrop_traits`).
3. Сделать градиент пропорциональным (например `radial-gradient(ellipse at 50% 30%, ...)` или
   линейный сверху вниз), чтобы центр-стоп не занимал всю карточку.
4. Добавить регрессионный тест на трейты/палитру: сейчас `grep collectible_traits
   authbot/tests/test_messenger_api.py` не находит ничего, покрытие есть только в
   `test_star_gifts.py:690-711` (enrich) — нужен тест «roll_traits → GET карточки → цвета
   совпадают с пулом, а фронтенд получает непрозрачную подложку только при отсутствии модели».

**Что осталось неподтверждённым.** Точный JSON `attributes.collectible_traits` конкретного
подарка (#317) и первый кадр ассета
`/api/telegram/gifts/{telegram_gift_id}/attributes/{document_id}`: если в JSON цвета уже
палитры Black, а на экране маджента — виновата гонка слоёв (пункт 1); если цвета в JSON чужие —
виноват `_enrich_collectible_backdrop_colors`, не нашедший пул (пункт 2).

---

## Что исправлено (коммит `3bf95d4`)

| № | Правка | Точки |
|---|---|---|
| 1 | `fillItems` не трогает `waysGramMyGifts`, пока список не загружен (адаптер создаётся внутри `BottomSheetWithRecyclerListView.<init>`) | `GiftSheet.java:1164-1172` |
| 2 | владельцу канала разрешена платная реакция на свой пост; клиент больше не откатывает оптимистичную звезду на пустом ответе | `messenger_api.py:12285-12290`, `WaysGramMessages.java` (`sendPaidReaction`: `REACTION_RESPONSE_INVALID` вместо NPE), `ReactionsLayoutInBubble.equalsTLReaction` (paid == paid) |
| 3 | маска прав: `1=текст`, `2=фото`, `4=видео`, `8=аудио`, `16=стикеры/gif/игры/inline`, `32=документы`, `64=голосовые`, `128=кружки`; `send_media` — производное «все шесть медиа запрещены», а не алиас одного бита | `WaysGramChats.java` (`bannedRightsFor`/`sendRestrictionMask`), `ChatUsersActivity.java` (`updateSendMediaAggregate`, синхронизация `send_messages`/`send_plain`), `ChatObject.java` (`ACTION_SEND_MEDIA`) |
| 4 | явно запрошенный `message_ids` больше не режется `group_history_floor` вообще: floor фильтрует списки, а не точные ссылки (корень треда, цитата, ответ). Тест теперь реально включает предисторию — сдвигает `joined_at`, иначе всё укладывается в одну секунду и `created_at < joined_at` никогда не истинно | `messenger_api.py:20961-20990`, `tests/test_channel_discussions.py`. **Проверено обратным прогоном:** со старым `id>?` тот же тест падает (`[]` вместо `[2]`) |
| 5 | однократный emoji-эффект не перезапускается сам: вместо `setCurrentFrame(0,true)+start()` объект уходит в `removing`; второй эффект не запускается поверх играющего (`isIdle()` + `checkPosition()` перед `consumeEmojiEffect`, иначе каждый проход отрисовки добавлял новый объект) | `EmojiAnimationsOverlay.java:412-430`, `ChatActivity.java:16376-16389` |
| 6 | палитра backdrop выравнивается по пулу при ролле, а каталог-стикер не закрашивает уже показанную 3D-модель; градиент карточки — эллипс, а не круг; **карточка Fragment красит фон и узор по имени трейта** из `/api/gift-backdrops` (таблица официальных палитр), поэтому цвета из чужой превью-строки больше не перекрашивают весь лот | `gift_upgrades.py:346-420` (`backdrop_palettes`), `messenger_api.py` (`GET /api/gift-backdrops`), `fragment.html` (`paletteFor`/`backdropColor`, `colorFor`, `patternColorFor`, `loadBackdropPalettes`) |

Тесты, закрепляющие правки (все зелёные):

* `tests/test_star_gifts.py::test_rolled_backdrop_colours_follow_the_pool_palette`
* `tests/test_message_changes.py` — расширенный набор «Разрешений»
* `tests/test_channel_discussions.py` — корень обсуждения в `message_ids`
* `tests/test_fragment_webapp.py`, `tests/test_fragment_deposit.py`
* `scripts/test_android_waysgram_client_regressions.py` — читает **собранные** `WaysGram-Android.zip.part*`,
  проверяет NPE-гард, таблицу битов и round-trip 15 масок, синхронизацию `send_media`,
  пустую страницу платной реакции, идентичность paid-чипа и отсутствие `setCurrentFrame(0,true)` в `draw()`.
  Запускается в CI шагом «Run Android client regression checks» (`authbot.yml`).

Android-правки лежат и в мирроре `android-source/`, и в архиве: после каждой правки нужен
`python3 scripts/repack_android_source.py <пути…>`, иначе сборка возьмёт старое.

---

### 6в. Почему «Black» остался маджентовым, когда «Ivory White» стал правильным

По скриншотам двух лотов: «Ivory White» (лот #619) отрисовался официальными цветами
(`#bab6b1`/`#a19d97`), а «Black» (лот #316) — нет. Значит палитра применяется, но **имя из записи
не совпадает с ключом таблицы**: в живых строках встречаются невидимые спутники
(нулевой ширины, variation selector) и типографские кавычки, а сравнение было точным.
Сервер при этом тоже не выравнивал запись — пул для этого подарка не находился, значит
и `_enrich_collectible_backdrop_colors` выходил раньше времени.

Правка (обе стороны):

* `gift_upgrades.palette_key` и `fragment.html:backdropKey` выбрасывают всё, кроме букв и цифр
  («`Black\u200b`» → «black», «`Eve’s Apple`» → «eves apple»);
* `gift_upgrades.align_backdrop_to_palette` перекрашивает трейт по одному имени, без пула и без
  `telegram_gift_id`; вызывается из `_enrich_collectible_backdrop_colors`, поэтому **ответ API уже
  содержит официальные цвета** — карточка будет правильной даже со старой страницей.

Проверка: старая страница на сервере содержала штамп `Fragment · 28.11.2026`, то есть деплой
был свежим, и причина была именно в данных, а не в кэше.

### 6и. Неподвижная модель в сетке и шаг узора

Первая попытка «не играть модель в сетках» выкинула модель целиком: карточки показывали
базовый стикер коллекции, и у лотов с моделью «пропадал» их собственный вид (на устройстве
это выглядело как «модель подарка пропала»). Правильный вариант — рисовать модель, но
**неподвижно**: `requestModelArtwork(..., false, true)` передаёт `staticOnly`, дальше

* Lottie: `autoplay: false`, `loop: false`, после `DOMLoaded` — `animation.goToAndStop(0, true)`;
* видео: `autoplay = false`, `preload = auto`, на `loadeddata` — `pause()` и `currentTime = 0.001`,
  чтобы WebView декодировал первый кадр;
* плеер не попадает в `activeModelPlayers`, поэтому `stopGiftModelPlayers()` его не ищет.

Шаг узора: 24 px в сетке и 34 px на карточке лота (было 42/18 — сначала слишком крупно, потом
слишком плотно). Оптимум между «крупно» и «близко друг к другу», меняется одной строкой
`var tileSize = eager ? 34 : 24;`.

### 6з. Косметика карточки лота и сеток

После закрытия фона (#316 стал тёмно-серым) по устройству прошёл список правок:

* **узор мельче**: `mask-size` в JS стал параметром — 26 px на большой карточке и 18 px в
  сетке вместо 42 px (то есть вместо ~8 ромбов в ряд теперь ~14, как у Fragment); в CSS
  дефолт тоже 26 px, чтобы не было вспышки крупного узора до первого кадра;
* **модель не играет в сетках**: `drawGrid` больше не вызывает `requestModelArtwork` —
  карточки рынка и инвентаря статичные (стикер + узор), анимация только внутри лота. Это и
  про нагрев: десяток Lottie-плееров в списке грел телефон;
* **Gram как на скриншоте**: белый камень с закруглёнными гранями и синяя четырёхлучевая
  искра (`#3390ec`) — вместо прежнего голубого камня с фасетами;
* **подтверждение действий**: `confirmAction()` и перехват `[data-confirm]` в фазе
  всплытия/перехвата — кнопки «Купить», «Вывести», «Снять с продажи» (в карточке и в сетке)
  сначала показывают окно, а клик повторяется только после согласия, поэтому сами
  обработчики остались нетронутыми;
* **анимации**: `wg-fade-up` для вкладок, карточек, тоста и всплывающих окон, `wg-pop` для
  модалки и меню выбора, плюс уважение `prefers-reduced-motion`;
* **диагностика снята** с карточки, штамп страницы теперь `Fragment · 28.11.2026 · r2`.

### 6ж. Настоящая причина маджентового фона: `colorHex` принимал число за HEX

Диагностика на устройстве (штамп `diag1`) дала ответ в одну строку:

```
name="Black" codes=66,108,97,99,107
трейт: c=#363738 e=#921359 p=#6c6868
палитра: есть c=#363738 e=#921359 p=#6c6868
```

Цвета в базе и палитре **правильные**, но `edge_color` печатался как `#921359`. Это и есть
баг: `921359` — десятичная запись `0x0E0F0F`, тёмно-серого. Старый `colorHex` делал
`String(value)` и проверял `/^[0-9a-f]{6}$/i` — строка «921359» состоит только из цифр,
поэтому проходила проверку и подставлялась как готовый HEX, то есть в маджентовый.

Почему «Ivory White» выглядел правильно: 12236465 и 10591639 — восемь цифр, правило не
срабатывало. Ломались ровно те цвета, чья десятичная запись занимает шесть знаков — таких
в палитре 17 из 320 (например `black.edge_color`, `sapphire.pattern_color`).

Правка: если значение — число, оно всегда переводится в HEX; строкой считается только
`#rgb`/`#rrggbb`. Проверка — тест `test_color_hex_converts_numbers_and_keeps_short_hex`,
он гоняет настоящую функцию из страницы через node.

### 6е. Свои SVG-иконки звезды и Gram вместо эмодзи

В ценах стояли системные `⭐` и `💎`: их рисует шрифт MIUI, поэтому одна и та же строка
выглядела по-разному (звезда то жёлтая, то контурная). Теперь в странице лежит спрайт с
двумя собственными символами — `#i-star` (пятиконечная звезда с золотым градиентом и
бликом) и `#i-gram` (гранёный камень с голубым градиентом и фасетами), а `ico(name)`
вставляет `<use href="#i-…">`.

Правила, которые важны при правках:

* цена строится как **HTML**, не текст: `esc(priceLabel(...))` больше нигде не применяется,
  иначе иконка печатается как разметка (в подписи «На продаже · …» префикс экранируется
  отдельно);
* в `<option>` SVG не вставить, поэтому `currencyField()` рисует иконку рядом с полем, а
  `bindCurrencyField()` меняет её по выбору валюты;
* `xlink:href` не используется: страница проверяется тестом на отсутствиевнешних URL, а
  `href` на `<use>` поддерживают все актуальные WebView.

### 6д. Что показал отчёт с живого сервера

`/fragment/backdrop-report` (783 строки, 80 палитр) дал по «Black»:
`codes=[66,108,97,99,107] stored_center=3553080 palette=yes palette_center=3553080` — то есть
**имя чистое, цвета уже официальные** (181 строка). Значит маджента берётся не из трейта фона
в базе: либо WebView держит старый ответ `/api/me/fragment/gifts` в кэше (у `/api` нет
`no-store`), либо на устройстве живёт старая копия страницы.

Что сделано под это:

* `api()` в странице теперь ходит с `cache: "no-store"` — инвентарь не может приехать из кэша;
* на карточке лота печатается диагностика `class="diag"`: штамп страницы, `name` с кодами,
  цвета трейта/палитры, `colorFor`, `pattern`, наличие модели и размер таблицы палитр;
* штамп стал `Fragment · 28.11.2026 · diag1` — видно, свежая ли страница на устройстве.

### 6г. Отчёт `/fragment/backdrop-report`: что именно лежит в строке

Две правки подряд не помогли на устройстве, поэтому спор «деплой или данные» решает факт.
Страница `/fragment/backdrop-report` отдаётся как **text/plain** (её читают снаружи без
токена) и показывает по каждой сохранённой строке: имя фона посимвольно (`codes=[...]`,
невидимые спутники видны кодами), `stored_center`, статус палитры и `palette_center`.

* `palette=NO` — имя не похоже на «black»: правится сравнение, а не цвет.
* `palette=yes`, а `stored_center` ≠ `palette_center` — в строке чужие цвета; их перекрывает
  и палитра в странице, и обогащение ответа на чтении (`f646ba5`), то есть карточка обязана
  быть правильной после перезапуска бота.
* отчёт только читает базу (тест это фиксирует): старт по-прежнему не переписывает трейты.

### 6б. Таблица палитр вшита в страницу, и у страницы есть штамп сборки

Первая версия правки брала палитры только из `/api/gift-backdrops`, поэтому карточка
могла покраситься цветами записи до прихода ответа (и оставалась маджентовой, если запрос
не проходил). Теперь `fragment_webapp.render_page()` подставляет JSON таблицы прямо в HTML
(`window.__WAYSGRAM_BACKDROPS__`), а эндпоинт остаётся для обновления без перезапуска.
Внизу вкладки «Инвентарь» печатается штамп `Fragment · 28.11.2026`, `/fragment/health`
отдаёт `build` и число фонов — по ним видно, какая версия страницы реально живёт на сервере
(старая страница штампа не содержит).

### 6а. Почему «Black» рисовался маджентой (по скриншоту лота «Plush Pepe» #317)

Карточка лота берёт фон из `colorFor(item)`, то есть из `backdrop.center_color`/`edge_color` записи.
В присланном скриншоте пиксели поля — `#7c2a58`, `#771d50`, `#652548`, узор — `#711e4c`,
а в трейте при этом написано «Black». Официальная палитра «Black» — `#363738`/`#0e0f0f`/`#6c6868`/`#8c8f91`,
и **ни один** из 60 фонов в `gift_upgrade_pools.json` не содержит маджентовых значений, то есть
цвета пришли не из каталога, а из чужой строки (живая превью-таблица Telegram / остаток старого ролла).

Серверные выравнивания (`_align_backdrop_colors` при ролле и `_enrich_collectible_backdrop_colors`
при чтении) спасают только те записи, где пул удалось найти по `telegram_gift_id`/названию.
Поэтому источником правды для карточки стало **имя трейта**: `GET /api/gift-backdrops` отдаёт
таблицу «нормализованное имя → официальные 4 цвета» (собранную из всех пулов, спорные имена
отбрасываются), а страница грузит её до первой отрисовки и красит фон и узор через
`paletteFor(backdrop)` / `backdropColor(backdrop, key)`. Запись без имени или с незнакомым именем
по-прежнему рисуется своими цветами, так что регрессии для неизвестных фонов нет.

---

## Приложение: чем проверялось

| Проверка | Результат |
|---|---|
| `gh api .../actions/runs/46139239966` | `completed / success`, шаг 13 выложил mapping (см. выше) |
| `docs/diagnostics/2026-11-28/probe_bug4b.py` | дефект 4 воспроизведён: `messages?message_ids=1` пусто, `threads/1/replies` содержит `1` |
| `docs/diagnostics/2026-11-28/probe_bug2.py` | сервер платных реакций исправен: POST 200, `paid_stars`/`my_paid_stars` в GET; 403 при `owner == sender` |
| `docs/diagnostics/2026-11-28/probe_bug6.py` | API перезаписывает чужие цвета палитрой именованного backdrop |
| `pytest` (paid_reaction/discussion/permission наборы) | 5 тестов проходят — существующее покрытие дефекты 2–4 не ловит |
| PIL по скриншоту карточки | углы `#311a2c`/`#802a59`, узор `#711e4c` — не палитра Black |
| `python -m pytest docs/diagnostics/2026-11-28/probe_*.py -q` | три пробы проходят (они печатают ответы API, а не проверяют ожидания); см. `docs/diagnostics/2026-11-28/README.md` |

| `pytest` после правок | `test_star_gifts.py`, `test_message_changes.py`, `test_channel_discussions.py`, `test_fragment_webapp.py`, `test_fragment_deposit.py`, `test_channel_multi_session_rights.py` — зелёные |
| `pytest -q -k backdrop` | 2 passed (палитра backdrop) |
| `python -m pytest scripts/test_android_waysgram_client_regressions.py -q` | 7 passed |
| `gh workflow run build-apk.yml -f diagnostics_only=true` | сборка APK из ветки — проверка компиляции Java-правок |

### Известные красные тесты (были красными до правок)

В базе красные три теста, все — один корень: в репозитории сознательно принято, что участник группы
**может** менять информацию, пока владелец не включит «Изменять информацию» в «Разрешениях»
(`chat_groups.default_change_info_restricted` по умолчанию `0`; это прямо закреплено
`tests/test_message_changes.py::test_group_default_change_info_is_persisted_and_applied`).
Старые тесты ждут обратного — телеграмного дефолта «участникам запрещено»:

| Тест | Что ждёт | Что получает |
|---|---|---|
| `test_chat_rights_masking.py::test_member_without_appointment_has_no_group_rights` | `PUT /api/groups/{id}` → 403 | 200 (`group_can_change_info` пускает участника при флаге `0`) |
| `test_chat_location.py::test_group_location_requires_change_info_right` | `PUT /api/groups/{id}/location` → 403 | 200 (то же) |
| `test_messenger_api.py::test_channel_and_group_avatar_can_be_set_only_by_managers` | `PUT /api/groups/{id}/avatar` → 403 | 404 `Изображение не найдено` — участник прошёл проверку прав и упал на владельце картинки |

Проверено прогоном базового коммита `7a26f0d` без наших изменений: те же три падения.

Четвёртое падение того же прогона — `test_messenger_api.py::test_scheduled_direct_messages_send_once_and_can_be_cancelled` с `AttributeError: 'APIRouter' object has no attribute '_startup'`: это несовместимость
тестового окружения со starlette 0.41, а не дефект репозитория (в CI на пине проекта зелёный). Дефекты 1–6
их не касаются. Развязка — либо перевести тесты на новый контракт (владелец запрещает флагом), либо
сделать `default_change_info_restricted` по умолчанию `1`, как в Telegram, и переписать
`test_group_default_change_info_is_persisted_and_applied`. Это продуктовое решение, поэтому код не тронут.

## 7. Админ-панель `/admin` (28.11.2026)

Задача пришла как шесть пунктов про панель администратора в `authbot/bot.py`. Ниже — что именно
было не так и как это проверено.

### 7.1. Меню: осталась одна ветка подарков, добавлена команда

Из главного меню убраны «Аукционы подарков», «Подарки», «Админы» и «Подарки WaysGram».
Кнопка «🎁 Подарки Telegram (цены и остатки)» осталась и теперь ведёт ко **всем** подаркам:
в конце списка появился блок «Наши подарки WaysGram» (Mellstroy) с теми же карточками цены,
остатка, продано и видимости, что и у Telegram-подарков. Отдельная страница собственных подарков
(`wgadm:wggifts`) осталась в коде, но из меню больше не вызывается.

### 7.2. Mellstroy (собственный подарок) — везде, где есть выдача

`admin_grant_catalog()` дополняется записями `source: "waysgram"`, поэтому Mellstroy есть и в
«🎁 Выдать подарок», и в NFT-выдаче (`wgadm:nftgrant`). Раньше NFT-список фильтровался по
`source == "telegram"` и свои подарки туда не попадали.

При выдаче собственного подарка `admin_grant_gifts()` берёт название и эмодзи из
`waysgram_gifts.settings()`, пишет `gift_id` в `user_gifts` и метаданные `{"source": "waysgram"}`,
а `attribute_rows()` отдаёт 14 моделей плюс донорские фоны и узоры (донор — первый подарок с
загруженными атрибутами). Пула `gift_upgrade_pools.json` для Mellstroy нет, поэтому
«У коллекции нет полного набора» больше не всплывает: проверка `_gift_supports_upgrade()` для
своих подарков обходится.

### 7.3. Ошибка «У коллекции нет полного набора доступных атрибутов»

Причина была не в данных, а в условии: панель требовала **все три** слоя (`model`, `backdrop`,
`pattern`), хотя у части коллекций загружены только модели. Теперь:

* список слоёв собирается из того, что реально есть (`slots`), пустые слои в него не попадают;
* `admin_grant_gifts()` принимает любое непустое подмножество `NFT_SLOTS` (нужен только
  известный источник — `telegram` или `waysgram`);
* недостающие слои докатываются `gift_upgrades.roll_traits(pool, now, live=…, gift_id=…)`
  и сохраняются в `attributes_json.collectible_traits` вместе с выбранными, поэтому клиент
  всегда получает полный набор трейтов (`roll_source: "admin_grant"`).

Если у коллекции действительно нет ни одного слоя — текст теперь «нет доступных атрибутов».

### 7.4. Фильтр по первой букве

Над списком подарков и над каждым слоем NFT-подарка появился алфавит: 6 букв + «Все» в ряд,
выбранная буква помечена «✅ ». Колбэки `wgadm:gletter:{token}:{idx|all}` для списка подарков
(внутри состояния `grant_select`) и `wgadm:nft:{token}:{stage}:o{idx|all}` для этапов
`model`/`backdrop`/`pattern`. Состояние выбора живёт 15 минут (`token` + `expires`).

Текущая реализация страниц пересчитывает страницу через `list.index(entry)` — это O(n) и
теоретически ломается на двух полностью равных словарях. Каталоги маленькие (десятки записей),
поэтому оставлено как есть, но при росте каталога индексы нужно хранить в состоянии.

### 7.5. Панель правит одно сообщение

Все переходы идут через `admin_show(callback, text, reply_markup)`: сначала `callback.message.edit_text`,
при `TelegramBadRequest` («message is not modified» и родственники) — отправка нового сообщения.
127 вызовов `callback.message.answer(` внутри `admin_callback` переведены на `admin_show`, так что
переходы по меню больше не плодят сообщения в чате. Отдельная проверка:
`tests/test_admin_panel.py::test_admin_navigation_edits_the_same_message`.

### 7.6. `/givenft` — выдача без кнопок

Формат: `/givenft @кому Подарок Модель Фон Узор [количество]`.

* Порядок слоёв свободный, лишние пропускаются, имена из нескольких слов — в кавычках.
* Количество — последнее число, по умолчанию 1, максимум 150 (`NFT_GRANT_MAX_QUANTITY`).
* Разбор через `shlex`, совпадения названий — «самое длинное из найденных», чтобы «Привет»
  не путался с более длинными названиями моделей.
* Чего не указали — докатывается случайно; в ответе видно, что было выбрано, а что случайно.
* Ошибки человеческие: «Не нашёл подарок …», «Не нашёл ни модель, ни фон, ни узор …».
* Команда доступна только админу (`is_authbot_admin`) и только в личке.
* Слова сравниваются целиком (`Black` не срабатывает внутри `Blackjack`), но коллекцию
  можно называть короче: `Cozy` находит `Cozy Gifts`, и в ответе написано, как понято
  название. Если коллекция не найдена — бот подсказывает похожие названия вместо
  сухого «не нашёл».

Пример: `/givenft @user Mellstroy "Gucci Leap" Black Diamonds 2`.

### 7.7. Чем проверено

`python -m pytest tests/test_admin_panel.py -q` — **39 passed** (было 31; добавлены проверки меню,
правки сообщения, `/givenft` с частичным набором слоёв, фильтра по букве в списке подарков и
в слоях NFT, Mellstroy в списке «Подарки Telegram» и частичной выдачи через `admin_grant_gifts`).
Полный прогон `pytest tests/ -q` — 574 passed, 4 failed; все четыре падения не относятся к панели
(см. ниже). `scripts/test_android_fragment_market.py` — 21 passed.


## 8. Повторное «пост удалён» и рывок анимации эмодзи (29.11.2026)

Симптомы пришли с устройства повторно: (1) в канале при нажатии «прокомментировать» снова
«Этот пост был удалён из группы для обсуждения»; (2) анимация эмодзи в отправленном сообщении
играет 0,3–0,5 с, затем начинается заново.

### 8.1. Разбор обсуждений: что ещё могло резать корень

Клиент идёт цепочкой
`/api/channels/{cid}/messages/{post}/discussion` → `/api/groups/{gid}/threads/{root}/replies`
→ `/api/groups/{gid}/messages?message_ids=`. Пустой ответ на любом шаге даёт ровно это
сообщение (`ChatActivity.processLoadedDiscussionMessage`, ветка `arrayList.isEmpty()`).

Прошлая правка сняла фильтр предистории для точных id, но в тех же запросах оставался ещё один
фильтр — `topic_id IS NULL`. Если корень обсуждения (или комментарий) лежит в теме группы
(форум), запрос по id его отбрасывал: список пуст → «пост удалён». Теперь точная ссылка по id
не фильтруется ни предисторией, ни темой: `floor_filter = 1=1`, `topic_filter`/`topic_sql`
пустые, когда запрос пришёл с `message_ids`. Обычные списки истории поведение не меняют.
Регресс закреплён тестом `test_discussion_root_in_a_topic_is_still_a_reference`.

Чтобы не гадать дальше, добавлен read-only отчёт `/fragment/discussion-report`: для последних
сорока постов он печатает канал, пост, группу, корень, есть ли строка корня в базе, её `topic_id`
и `send_as_id`, число комментариев, `pre_history_hidden` и floor автора поста.

**Что показал отчёт на живой базе (29.11.2026).**

```
posts=2 with_root=2 roots_ok=1 linked_groups=2
ch=23 post=63 group=4 root=99 row=yes topic=None send_as=23 comments=1 pre_history=0 floor_author=0
ch=23 post=34 group=4 root=70 row=NO  topic=-    send_as=-  comments=2 pre_history=0 floor_author=0
```

Ни `pre_history_hidden`, ни `topic_id` тут ни при чём (`pre_history=0`, `topic=None`): у поста 34
**ссылка на корень есть, а самого сообщения в группе нет** — `root_message_id=70` указывает на
удалённую строку `group_messages`. Поэтому `/threads/4/70/replies` отдавал `ids=[70]`, а
`/messages?message_ids=70` — пусто, и клиент писал «пост удалён из группы для обсуждения».

Правка: `ensure_post_discussion` теперь проверяет, что строка корня действительно существует, и
если её нет — создаёт корень заново из публикации канала (`INSERT … send_as_id=channel_id`,
`created_at` = дата поста) и переписывет `channel_post_discussions.root_message_id`. Ссылка на
пост в канале жива, поэтому и тред должен быть живым. Регресс:
`test_lost_discussion_root_is_recreated`. Удаление сообщений группы ссылку не трогает — лечится
при следующем открытии комментариев, комментарии при этом сохраняются.

Дополнительно те же потерянные корни восстанавливаются на старте сервера
(`heal_missing_discussion_roots`): иначе исправление ждало бы, пока кто-нибудь нажмёт
«прокомментировать». Регресс: `test_startup_restores_missing_discussion_roots`.
Сборка помечена `Fragment · 28.11.2026 · r5`.

### 8.2. Эмодзи: второй объект поверх играющего

`EmojiAnimationsOverlay.createDrawingObject` считает анимации по `messageId` и разрешает до
четырёх объектов на сообщение — это нужно для сообщения с несколькими разными премиум-эмодзи.
Но тот же эмодзи мог создать второй объект: он стартует с нулевого кадра поверх уже
играющего, и визуально это ровно «рывок через 0,3–0,5 с». Теперь дубль блокируется по паре
«сообщение + документ эмодзи», а разные эмодзи одного сообщения по-прежнему живут отдельно.
Правка клиентская: нужна пересборка APK (без разрешения не собираю).

### 8.3. Кнопка «прокомментировать» пропадала после перезахода в канал

`ChatActivity` рисует полоску комментариев только при `currentChat.has_link` (и `!megagroup`),
а `WaysGramChats.toChannel` выставляет `has_link` из `discussion_group_id`. Профиль канала
`/api/channels/{id}` это поле отдавал, а **список** `/api/channels` — нет: клиент строит объект
канала в том числе из списка и при обновлении диалогов терял признак связанной группы. Отсюда
симптом: сразу после публикации кнопка есть (профиль ещё в памяти), после перезахода в канал —
исчезает. Правка серверная: `list_channels` отдаёт `discussion_group_id`, как и `channel_row`.
Регресс: `test_channel_list_exposes_discussion_group`.

Кроме того, открытие комментариев — это три запроса подряд
(`/discussion`, `/threads/{g}/{root}/replies`, `/messages?message_ids=…`), и по логам сервера
не видно, какой из них отвечает пусто. Добавлен кольцевой буфер: middleware пишет код ответа,
метод, путь и ids для этих запросов, `/fragment/discussion-log` отдаёт их текстом.
Сборка помечена `Fragment · 28.11.2026 · r8` (r7 пришлось перевыпустить: диагностический блок попал внутрь `except` в middleware и все запросы падали с `UnboundLocalError`; регресс — `tests/test_bot_middleware.py`).

### 8.4. Настоящая причина «пост удалён из группы обсуждения»: треды без токена

Журнал `/fragment/discussion-log` с устройства показал:

```
401 GET /api/channels/23/messages/80/discussion 2ms   (шесть раз)
200 GET /api/channels/23/messages?message_ids=63 23ms
```

Сервер отвечал 401 за 2 мс, то есть до базы дело не доходило — приходил запрос **без заголовка
`Authorization`**. Причина в клиенте: `WaysGramTransport.execute` захватывает токен только для
узкого списка запросов (реакции, набор текста, черновики, закреп, оплаченные сообщения), а
`messages.getDiscussionMessage`/`messages.getReplies` в этот список не входили, поэтому в
`WaysGramThreads` приходил `token == null` и `WaysGramApi.request(..., null, ...)` не ставил
заголовок. На 401 клиент показывает `R.string.ChannelPostDeleted` — «Этот пост был удалён из
группы для обсуждения», хотя пост и тред целы (что и подтверждал `/fragment/discussion-report`
с `row=yes` у обоих постов).

Правка клиентская: `WaysGramThreads.handle` берёт текущий токен сессии, если вызывающий его не
передал, а `WaysGramTransport` дополнительно захватывает токен для `getDiscussionMessage`,
`getReplies` и `readDiscussion` (чтобы работала прежняя проверка «токен не сменился»).
Регресс: `scripts/test_android_comments_and_reactions.py::test_discussion_requests_carry_the_session_token`.
Требуется пересборка APK.
