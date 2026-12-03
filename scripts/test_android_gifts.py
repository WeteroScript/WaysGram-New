#!/usr/bin/env python3
"""Static regression checks in the Android split archive; not an Android build or UI test."""
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "WaysGram-Android/TMessagesProj/src/main/java/org/telegram/"


class AndroidGiftSourceChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = b"".join((ROOT / f"WaysGram-Android.zip.part{i}").read_bytes() for i in range(1, 6))
        cls.archive = zipfile.ZipFile(io.BytesIO(data))
        assert len(cls.archive.namelist()) == len(set(cls.archive.namelist()))

    @classmethod
    def tearDownClass(cls):
        cls.archive.close()

    def source(self, name):
        return self.archive.read(BASE + name).decode("utf-8")

    def test_incoming_gifts_uses_only_the_stock_privacy_row(self):
        settings = self.source("ui/PrivacySettingsActivity.java")
        controls = self.source("ui/PrivacyControlActivity.java")
        for removed in (
            '"/api/me/gift-receive"',
            'WaysGramApi.request("GET", WAYS_GRAM_GIFT_RECEIVE_PATH',
            'WaysGramApi.request("PUT", WAYS_GRAM_GIFT_RECEIVE_PATH',
            'choices[selected] = "✓ " + choices[selected]',
        ):
            self.assertNotIn(removed, settings, removed)
        self.assertNotIn('waysGramGiftReceiveRow', settings)
        self.assertIn('position == giftsRow', settings)
        self.assertIn('R.string.PrivacyGifts', settings)
        # The stock Gifts privacy screen is still reachable.
        self.assertIn('new PrivacyControlActivity(ContactsController.PRIVACY_RULES_TYPE_GIFTS)', settings)
        self.assertIn('PRIVACY_RULES_TYPE_GIFTS', controls)

    def test_profile_uses_actual_owner_and_supports_nested_scrolling(self):
        layout = self.source("ui/Components/SharedMediaLayout.java")
        self.assertIn('getArguments().getLong("user_id", 0)', layout)
        # Подпись вкладки берётся из ресурсов (values/values-ru), а не из русского литерала:
        # владельцу — «Мои подарки», остальным — «Подарки».
        self.assertIn('waysGramProfileOwner == profileActivity.getUserConfig().getClientUserId()', layout)
        self.assertIn('R.string.WaysGramMyGifts : R.string.WaysGramGifts', layout)
        self.assertIn('waysGramGiftsContainer.getCurrentListView()', layout)
        self.assertIn('waysGramGiftsContainer.setVisibleHeight(height)', layout)
        self.assertIn('waysGramGiftsContainer.canScroll(forward)', layout)
        self.assertIn('userId != 0 || hasMedia', self.source("ui/ProfileActivity.java"))

    def test_inventory_sender_message_and_real_rarity(self):
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        for fragment in ('client.loadGifts(ownerId', 'item.optLong("owner_id"',
                         'item.optLong("sender_id"', 'optText(item, "gift_message")',
                         'trait.optInt("permille", 0)', 'container.replaceWaysGramInventory(nativeGifts)',
                         'downloadTelegramGiftStickerBytes(telegramGiftId, false'):
            self.assertIn(fragment, controller)
        client = self.source("messenger/waysgram/WaysGramGiftCatalogClient.java")
        self.assertIn('"/api/users/" + ownerId + "/gifts"', client)
        self.assertIn('response.optInt("next_offset"', client)

    def test_waysgram_order_mode_swaps_and_persists_only_owner_inventory(self):
        view = self.source("ui/Gifts/ProfileGiftsContainer.java")
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn("parent.dialogId == UserConfig.getInstance(currentAccount).getClientUserId()", view)
        self.assertIn("makeWaysGramEditRow(context)", view)
        self.assertIn('Зажмите подарок и перетащите его', view)
        self.assertIn(').show(true)', view)
        self.assertIn('java.util.Collections.swap(list.gifts, from, to)', view)
        self.assertIn('View targetView = giftUnder(dragX, dragY)', view)
        self.assertIn('if (!parent.waysGramInventory) reorder.attachToRecyclerView(listView)', view)
        self.assertIn('event.findPointerIndex(dragPointer)', view)
        self.assertIn('event.findPointerIndex(scrollPointer)', view)
        self.assertIn('listView.scrollBy(0, Math.round(scrollY - y))', view)
        self.assertIn('finishWaysGramDrag(action == MotionEvent.ACTION_UP)', view)
        self.assertIn('finishWaysGramDrag(false)', view)
        self.assertIn('listView.adapter.update(false)', view)
        self.assertIn('ViewConfiguration.getLongPressTimeout()', view)
        self.assertIn('MotionEvent.ACTION_CANCEL, dragX, dragY', view)
        self.assertIn('parent.waysGramOrderBusy', view)
        self.assertIn('if (parent.waysGramInventory) return;', view)
        self.assertIn('client.put("/api/me/gifts/order", payload', controller)
        self.assertIn('payload.put("expected", expected)', controller)
        self.assertIn('if (editingOrder || savingOrder)', controller)
        self.assertIn('lastInventory = null;', controller)

    def test_pepe_cache_version_and_partial_model_match_are_safe(self):
        documents = self.source("messenger/waysgram/WaysGramGiftDocuments.java")
        bridge = self.source("tgnet/WaysGramGifts.java")
        attributes = self.source("messenger/waysgram/WaysGramGiftAttributes.java")
        self.assertIn('"5936013938331222567".equals(value)', documents)
        self.assertIn('return 8999000000000000123L', documents)
        self.assertIn('WaysGramGiftDocuments.documentId(giftId)', bridge)
        self.assertIn('WaysGramGiftDocuments.documentId(id)', bridge)
        self.assertIn('WaysGramGiftDocuments.documentId(entry.getValue()) == documentId', bridge)
        start = attributes.index('private static Entry resolveEntry(')
        end = attributes.index('private static Entry directEntry(', start)
        lookup = attributes[start:end]
        self.assertLess(lookup.index('Entry byName'), lookup.index('byUniquePermille('))
        self.assertLess(lookup.index('METADATA_EXPIRES.containsKey(giftId)'), lookup.index('byUniquePermille('))

    def test_collectible_transfer_message_uses_exact_unique_card_and_refreshes_art(self):
        messages = self.source("messenger/waysgram/WaysGramGiftMessages.java")
        self.assertIn('json.optInt("gift_upgrade_level", 0) > 0', messages)
        self.assertIn('traits != null && traits.length() > 0', messages)
        self.assertIn('senderId != recipientId', messages)
        self.assertIn('new TLRPC.TL_messageActionStarGiftUnique()', messages)
        self.assertIn('WaysGramProfileGiftsController.toNativeGifts(inventory, account)', messages)
        self.assertIn('gift.num = Math.max(0, item.optInt("unique_num", 0))', messages)
        self.assertIn('item.put("unique_num", Math.max(0, json.optInt("gift_unique_num", 0)))', messages)
        self.assertIn('item.put("owner_id", recipientId)', messages)
        self.assertIn('action.transferred = true', messages)
        self.assertIn('size() > 512', messages)
        self.assertIn('changedGiftId.equals(item.optString("telegram_gift_id", ""))', messages)
        cells = self.source("ui/Cells/ChatActionCell.java")
        self.assertIn('refreshCollectibleArtwork(currentAccount, currentMessageObject.messageOwner, giftId)', cells)
        self.assertIn('WaysGramGiftAttributes.addListener(waysGramGiftListener)', cells)
        self.assertIn('WaysGramGiftAttributes.removeListener(waysGramGiftListener)', cells)
        layout = self.source("ui/Stars/StarGiftUniqueActionLayout.java")
        self.assertIn('imageReceiver.clearImage()', layout)
        self.assertIn('gift.num > 0 ? gift.title', layout)
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        serial_start = sheet.index('private String waysGramGiftSerial()')
        self.assertIn('final TL_stars.StarGift gift = getGift()', sheet[serial_start:serial_start + 450])
        self.assertIn('if (isWaysGramGift() || userStarGiftRepolling', sheet)
        self.assertIn('walletTransaction == null && !isWaysGramGift()', sheet)
        self.assertIn('else if (messageObject != null && showQuantity)', sheet)
        self.assertIn('if (!isWaysGramGift() && attr.rarity instanceof', sheet)
        self.assertIn('if (permille < 0) return ""', sheet)
        profile = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn('unknown.permille = -1', profile)
        self.assertIn('WaysGramGiftAttributes.traitDocument(', profile)

    def test_waysgram_upgrade_button_uses_stock_label_and_not_on_nfts(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        start = sheet.index("// WaysGram upgrade: a fixed 25 Stars")
        end = sheet.index("if (savedStarGift.refunded)", start)
        block = sheet[start:end]
        self.assertIn('canUpgradeWaysGramGift() && button != null', block)
        eligibility = sheet[sheet.index("private boolean canUpgradeWaysGramGift()"):sheet.index("private boolean waysGramUpgradeActive")]
        self.assertIn('isMineWithActions(currentAccount, dialogId)', eligibility)
        self.assertIn('savedStarGift.can_upgrade', eligibility)
        self.assertIn('savedStarGift.gift instanceof TL_stars.TL_starGift', eligibility)
        self.assertIn('getString(R.string.Gift2UpgradeButtonGift)', block)
        self.assertIn('formatString(R.string.Gift2UpgradeButton, price)', sheet)

    def test_upgrade_preview_confirm_reveal_and_durable_retry(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        block = sheet[sheet.index("private void openWaysGramUpgrade("):sheet.index("private ArrayList<TL_stars.StarGiftAttribute> sample_attributes;")]
        for fragment in ('client.previewGiftUpgrade(serial', 'showWaysGramUpgradePreview(serial, preview)',
                         'switchPage(PAGE_UPGRADE, true)', 'waysGramCandidateAttributes(giftId, pool)',
                         'topView.setPreviewingAttributes(attributes)', 'new AlertDialog.Builder',
                         'doWaysGramUpgrade(serial)',
                         'WaysGramGiftUpgrade.upgrade(getContext(), currentAccount, serial, keep',
                         'result.optJSONObject("roll_pool")', 'roller.preload(actualPool)',
                         'savedStarGift.gift = gift', 'rolling = animate',
                         'activeRoller.skip()', 'waysGramUpgradeActive(serial)'):
            self.assertIn(fragment, block)
        self.assertIn('refreshWaysGramResultArtwork(giftId)', sheet)
        self.assertIn('&& !(roller != null && roller.isRolling())', sheet)
        self.assertIn('WaysGramGiftTraits.remembered(currentAccount, waysGramGiftSerial())', sheet)
        self.assertIn('!isWaysGramGift() && isMine(currentAccount, DialogObject.getPeerDialogId(gift.owner_id))', sheet)
        helper = self.source("messenger/waysgram/WaysGramGiftUpgrade.java")
        for fragment in ('waysgram_pending_upgrades_', 'putBoolean(serial + ":keep", keepOriginal)',
                         'client.upgradeGift(serial, key, keepOriginal,',
                         'pending.getBoolean(serial + ":keep", false) != keepOriginal',
                         'remove(serial).remove(serial + ":keep").commit()'):
            self.assertIn(fragment, helper)
        client = self.source("messenger/waysgram/WaysGramGiftCatalogClient.java")
        self.assertIn('static final ConcurrentHashMap<String, Boolean> inFlightUpgradeSerials', client)
        self.assertIn('sessionProvider.getTelegramAccount() + ":" + giftSerial', client)
        self.assertIn('/upgrade-preview", "GET", null', client)
        self.assertIn('keep_original_details', client)
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn('attributes.optJSONObject("original_details")', controller)
        self.assertIn('WaysGramGiftTraits.remember(currentAccount, serial, traits)', controller)
        attrs = self.source("messenger/waysgram/WaysGramGiftAttributes.java")
        self.assertIn('traits.optBoolean("strict_artwork", false)', attrs)

    def test_nft_profile_transfer_is_internal_and_retains_retry_key(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        start = sheet.index("private boolean canTransferWaysGramGift()")
        end = sheet.index("public void onTransferClick", start)
        block = sheet[start:end]
        self.assertIn('TL_stars.TL_starGiftUnique', block)
        self.assertIn('return dialogId > 0 && myProfile && walletCollectible == null', block)
        self.assertIn('topView.setWaysGramTransferOnly(canTransfer)', sheet)
        self.assertIn('this::openWaysGramTransfer)', sheet)
        self.assertIn('if (isWaysGramGift()) {\n            openWaysGramTransfer();', sheet)
        self.assertIn('UserSelectorBottomSheet.TYPE_TRANSFER', block)
        self.assertNotIn('addTONOption', block)
        self.assertIn('recipient <= 0', block)
        self.assertIn('"/api/messages/gift"', block)
        self.assertIn('+ "/gifts/transfer"', block)
        self.assertIn('postIdempotent(currentAccount, path, body, key)', block)
        self.assertIn('pending.edit().putString(prefix + "key", key)', block)
        self.assertIn('pending.getString(prefix + "key", "")', block)
        self.assertIn('6L * 24 * 60 * 60 * 1000', block)
        self.assertIn('WaysGramGiftUpgrade.notifyDataChanged()', block)
        self.assertIn('не транзакция в блокчейне', block)

    def test_gift_shop_mine_tab_shows_transferable_waysgram_nfts_and_sends_them(self):
        sheet = self.source("ui/Gifts/GiftSheet.java")
        loader_start = sheet.index("private void loadWaysGramMyGifts()")
        loader_end = sheet.index("private void updatePremiumTiers()", loader_start)
        loader = sheet[loader_start:loader_end]
        self.assertIn("WaysGramSessionStore.getInstance", loader)
        self.assertIn("client.loadMyGifts", loader)
        self.assertIn("WaysGramProfileGiftsController.toNativeGifts(inventory, currentAccount)", loader)
        self.assertIn('gift.gift instanceof TL_stars.TL_starGiftUnique', loader)
        self.assertIn('jsonBoolean(item, "is_listed")', loader)
        self.assertIn('jsonBoolean(item, "is_auctioned")', loader)
        self.assertIn('item.has("can_transfer")', loader)
        self.assertIn('item.optLong("owner_id", currentUserId) != currentUserId', loader)

        fill = sheet[sheet.index("public void fillItems("):sheet.index("private static long shopPrice(")]
        self.assertIn("waysGramMyGiftsLoading || !waysGramGifts.isEmpty()", fill)
        self.assertIn("tabs.add(getString(R.string.Gift2TabMine))", fill)
        self.assertIn("tabs.add(getString(R.string.Gift2TabCollectibles))", fill)
        self.assertLess(fill.index('tabs.add(getString(R.string.Gift2TabMine))'),
                        fill.index('tabs.add(getString(R.string.Gift2TabCollectibles))'))
        self.assertIn("waysGramMyGifts", fill)
        self.assertIn("myGifts.gifts", fill)  # Existing Telegram gift-transfer entries remain in the same tab.
        self.assertIn("TextUtils.equals(ag.slug, bg.slug)", sheet)  # Distinguish native and WaysGram ids in the diff.

        click = sheet[sheet.index("recyclerListView.setOnItemClickListener"):sheet.index("loadWaysGramMyGifts();")]
        gift_click = click[click.index("else if (item.object instanceof TL_stars.StarGift)"):]
        self.assertIn("waysGramGiftSerial(gift)", gift_click)
        self.assertIn("openWaysGramTransfer(waysGramGift)", gift_click)
        self.assertLess(gift_click.index("openWaysGramTransfer(waysGramGift)"), gift_click.index("new SendGiftSheet"))
        self.assertIn("sheet.openWaysGramTransferTo(dialogId", sheet)

        strings_en = self.archive.read("WaysGram-Android/TMessagesProj/src/main/res/values/strings.xml").decode("utf-8")
        strings_ru = self.archive.read("WaysGram-Android/TMessagesProj/src/main/res/values-ru/strings.xml").decode("utf-8")
        self.assertIn('<string name="Gift2TabMine">My Gifts</string>', strings_en)
        self.assertIn('<string name="Gift2TabMine">Мои</string>', strings_ru)

        transfer = self.source("ui/Stars/StarGiftSheet.java")
        transfer_start = transfer.index("public void openWaysGramTransferTo(")
        transfer_end = transfer.index("public void onTransferClick", transfer_start)
        flow = transfer[transfer_start:transfer_end]
        self.assertIn('"/api/messages/gift"', flow)
        self.assertIn('+ "/gifts/transfer"', flow)
        self.assertIn('postIdempotent(currentAccount, path, body, key)', flow)
        self.assertIn("confirmWaysGramTransfer(serial, recipient, key, pending, prefix, false, onSuccess)", flow)
        self.assertIn("if (onSuccess != null)", flow)
        self.assertIn("WaysGramGiftUpgrade.notifyDataChanged()", flow)

    def test_gift_transfer_explains_paid_message_rejection(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        warning = sheet.split("private String waysGramGiftTransferFeeWarning(", 1)[1]
        warning = warning.split("private void confirmWaysGramTransfer(", 1)[0]
        self.assertIn("apiError.status != 402", warning)
        self.assertIn('"MESSAGE_FEE_UNSUPPORTED_FOR_SEND_TYPE".equals(detail.optString("code"))', warning)
        self.assertIn('detail.optLong("stars")', warning)
        handler = sheet.split("String text = waysGramGiftTransferFeeWarning(error);", 1)[1]
        self.assertLess(handler.index("if (text == null)"), handler.index("Если ответ потерян"))
        self.assertIn(".setMessage(text)", handler)
        for locale in ("values", "values-ru"):
            strings = self.archive.read(f"WaysGram-Android/TMessagesProj/src/main/res/{locale}/strings.xml").decode()
            self.assertRegex(strings, r'name="WaysGramGiftTransferPaidMessagePrice">[^<]*%1\$s')

    def test_catalog_does_not_wait_for_all_artwork(self):
        bridge = self.source("tgnet/WaysGramGifts.java")
        start = bridge.index("public static TL_stars.StarGifts catalog(")
        catalog = bridge[start:bridge.index("private static File placeholderSticker", start)]
        self.assertNotIn("invokeAll", catalog)
        self.assertIn("queueArtwork(account, id)", catalog)
        self.assertIn("placeholderSticker(stickerId)", catalog)
        self.assertIn("controller.giftsLoading", bridge)
        self.assertIn("scheduleCatalogRefresh(account)", bridge)

    def test_open_purchase_sheet_refreshes_artwork_after_catalog_load(self):
        sheet = self.source("ui/Gifts/SendGiftSheet.java")
        self.assertIn("private void refreshGiftArtwork()", sheet)
        self.assertIn("getStarGift(starGift.id)", sheet)
        self.assertIn("starGift.sticker = newDocument", sheet)
        self.assertIn("actionCell.setMessageObject(messageObject, true)", sheet)
        self.assertIn("addObserver(this, NotificationCenter.starGiftsLoaded)", sheet)
        self.assertIn("removeObserver(this, NotificationCenter.starGiftsLoaded)", sheet)
        self.assertIn("refreshGiftArtwork(); // Also handles a refresh that completed before attachment.", sheet)

    def test_attribute_downloads_have_bounded_parallelism(self):
        attributes = self.source("messenger/waysgram/WaysGramGiftAttributes.java")
        self.assertIn("MAX_DOWNLOAD_WORKERS = 3", attributes)
        self.assertIn("newFixedThreadPool(MAX_DOWNLOAD_WORKERS", attributes)
        self.assertIn("WaysGramGiftAttributes::drainDownloads", attributes)
        documents = self.source("messenger/waysgram/WaysGramGiftDocuments.java")
        self.assertIn("synchronized File storeSticker", documents)

    def test_model_loading_reuses_disk_deduplicates_and_retries_partial_metadata(self):
        attributes = self.source("messenger/waysgram/WaysGramGiftAttributes.java")
        self.assertIn('newFixedThreadPool(3', attributes)
        self.assertIn('PARTIAL_METADATA_TTL_MS = 62_000L', attributes)
        self.assertIn('MAX_PARTIAL_RECHECKS = 2', attributes)
        self.assertIn('if (!complete) schedulePartialRecheck(giftId)', attributes)
        self.assertIn('PARTIAL_RECHECK_SCHEDULED.contains(giftId)', attributes)
        self.assertIn('current.longValue() != expiry || LISTENERS.isEmpty()', attributes)
        self.assertIn('generation != recheckGeneration', attributes)
        self.assertIn('generation != request.requestGeneration', attributes)
        self.assertIn('generation != requestGeneration', attributes)
        self.assertIn('for (String giftId : giftIds) schedulePartialRecheck(giftId)', attributes)
        self.assertIn('return giftId + "|document|" + documentId', attributes)
        self.assertIn('documentCacheKey(giftId, entry.documentId)', attributes)
        self.assertIn('documentCacheKey(giftId, entry.documentId);', attributes)
        want_start = attributes.index('private static void wantTrait(')
        want_end = attributes.index('public static TLRPC.TL_document traitDocument(', want_start)
        self.assertIn('documentFor(giftId, entry)', attributes[want_start:want_end])
        document_start = attributes.index('private static TLRPC.TL_document documentFor(')
        document_end = attributes.index('private static void pushToFileLoader(', document_start)
        body = attributes[document_start:document_end]
        self.assertLess(body.index('WaysGramGiftDocuments.stickerFile'), body.index('enqueueLocked'))
        wanted_start = attributes.index('private static void queueWanted(')
        wanted_end = attributes.index('private static void enqueueLocked(', wanted_start)
        self.assertIn('documentFor(giftId, entry)', attributes[wanted_start:wanted_end])
        prefetch_start = attributes.index('public static void startServerPrefetch()')
        prefetch_end = attributes.index('public static void retryFailed()', prefetch_start)
        self.assertIn('WaysGramApi.NETWORK.execute', attributes[prefetch_start:prefetch_end])

    def test_gift_edit_menu_animates_both_directions_and_upgrade_respects_eligibility(self):
        container = self.source("ui/Gifts/ProfileGiftsContainer.java")
        self.assertIn('ItemOptions.makeOptions(parent.fragment, v)', container)
        self.assertIn('ValueAnimator.ofFloat(waysGramCheckProgress, active ? 1f : 0f)', container)
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn('!isCollectible && !isListed && !isAuctioned && optBooleanLike(item, "can_upgrade")', controller)

    def test_waysgram_wear_changes_native_profile_status_via_internal_api(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        self.assertIn('"/api/me/gifts/" + serial + "/wear"', sheet)
        self.assertIn('TL_updateUserEmojiStatus', sheet)
        self.assertIn('R.string.Gift2ActionWearOff', sheet)
        mapper = self.source("tgnet/WaysGramMapper.java")
        self.assertIn('user.emoji_status = wornGiftStatus(json.optJSONObject("worn_gift"))', mapper)
        profile = self.source("ui/ProfileActivity.java")
        self.assertIn('isWaysGramWornGift(status)', profile)
        self.assertIn('R.drawable.filled_crown_on', profile)

    def test_waysgram_crafting_uses_native_picker_and_result_animation(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        bridge = self.source("ui/Stars/WaysGramGiftCrafting.java")
        selector = self.source("ui/Gifts/ResaleGiftsFragment.java")
        self.assertIn("openWaysGramCrafting(giftUnique, clear)", sheet)
        self.assertIn("switchPage(PAGE_CRAFTING, true)", sheet)
        self.assertIn("view.setOnCraft((gifts, whenDone, onError) -> session.submit", sheet)
        self.assertIn("whenDone.run(result.gift", sheet)
        self.assertIn("whenDone.run(null, null)", sheet)
        self.assertIn("new Cube3D.AnimSequence(cube)", sheet)
        self.assertIn("R.raw.gift_broken", sheet)
        self.assertIn("new ResaleGiftsFragment.SelectGiftSheet", sheet)
        self.assertIn("list.gifts.addAll(owned);", selector)
        self.assertIn("if (!ownedOnly)", selector)
        self.assertIn('"/api/gifts/craft/" + serial', bridge)
        self.assertIn('request.optString("key")', bridge)
        self.assertIn("attribute_permilles", bridge)

    def test_worn_pattern_uses_resolved_artwork_not_an_unloaded_status_id(self):
        profile = self.source("ui/ProfileActivity.java")
        bridge = self.source("tgnet/WaysGramProfile.java")
        self.assertIn("WaysGramProfile.wornPatternDocument(currentAccount, profilePattern.collectible_id)", profile)
        self.assertIn("emoji.set(document, AnimatedEmojiDrawable.CACHE_TYPE_ALERT_PREVIEW_STATIC", profile)
        self.assertIn("ColorUtils.calculateContrast(tint", profile)
        self.assertIn("rememberWornPattern(account, gift.optLong", bridge)
        self.assertIn("WaysGramProfile.pinnedProfilePattern(currentAccount, user.id)", profile)

    def test_star_rating_uses_native_profile_badge_and_server_thresholds(self):
        profile = self.source("ui/ProfileActivity.java")
        bridge = self.source("tgnet/WaysGramProfile.java")
        self.assertIn("ratingView.set(userInfo.stars_rating)", profile)
        self.assertIn('full.stars_rating = readStarRating(json.optJSONObject("stars_rating"))', bridge)
        self.assertIn('rating.current_level_stars = value.optLong("current_level_stars")', bridge)
        self.assertIn('full.stars_my_pending_rating_date = json.optInt("stars_my_pending_rating_date")', bridge)

    def test_waysgram_collectible_pin_uses_internal_profile_route(self):
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        self.assertIn('this::toggleWaysGramPin', sheet)
        self.assertIn('"/api/me/gifts/" + serial + "/pin"', sheet)
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn('savedGift.pinned_to_top = isCollectible && optBooleanLike(item, "profile_pinned")', controller)

    def test_async_art_rebuild_does_not_lose_newly_pinned_gifts(self):
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        container = self.source("ui/Gifts/ProfileGiftsContainer.java")
        self.assertIn("restoreLivePinState(nativeGifts)", controller)
        self.assertIn("private void restoreLivePinState(", controller)
        self.assertIn("gift.pinned_to_top = current.pinned_to_top;", controller)
        self.assertIn('item.put("profile_pinned", gift.pinned_to_top && !gift.unsaved);', controller)
        self.assertIn("java.util.Collections.sort(nativeGifts", controller)
        self.assertIn("public ArrayList<TL_stars.SavedStarGift> getWaysGramGifts()", container)
        self.assertIn("copy.addAll(list.gifts);", container)

    def test_waysgram_pins_render_on_native_profile_cover_before_opening_gifts(self):
        profile = self.source("ui/ProfileActivity.java")
        media = self.source("ui/Components/SharedMediaLayout.java")
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        cover = self.source("ui/Stars/ProfileGiftsView.java")
        self.assertIn("sharedMediaLayout.loadWaysGramProfileCover()", profile)
        self.assertIn("ensureWaysGramGifts();\n        waysGramGiftsController.refresh();", media)
        self.assertIn("cover.setWaysGramGifts(nativeGifts)", controller)
        self.assertIn("gift.pinned_to_top && !gift.unsaved", cover)
        self.assertIn("maxCount = waysGram ? 6", cover)
        self.assertIn("if (!waysGram && emojiStatus instanceof TLRPC.TL_emojiStatusCollectible)", cover)
        self.assertIn("showWaysGramProfileGift(gift.id, gift.slug)", profile)
        self.assertIn("showWaysGramProfileGift(status.collectible_id, status.slug)", profile)
        self.assertIn("giftsView.findWaysGramGift(id, slug)", profile)
        self.assertIn(".set(saved, null).show()", profile)
        self.assertIn('!gift.slug.startsWith("waysgram://")', cover)

    def test_gift_batch_only_selects_eligible_regular_gifts_and_uses_internal_api(self):
        page = self.source("ui/Gifts/ProfileGiftsContainer.java")
        for fragment in ("GiftBatchMode.UPGRADE", "GiftBatchMode.SELL", "gift.gift instanceof TL_stars.TL_starGift",
                         "WaysGramGiftSell.canSell(gift, currentAccount)", "if (!selectedGiftSerials.remove(serial))",
                         "Общая стоимость:", '"/upgrade" : "/sell"', '"wg-batch-" + java.util.UUID.randomUUID()'):
            self.assertIn(fragment, page)
        cells = self.source("ui/Gifts/GiftSheet.java")
        self.assertIn("setWaysGramBatchMark", cells)
        self.assertIn("0xff34a853", cells)

    def test_batch_buttons_follow_visible_profile_bottom_above_main_tabs(self):
        page = self.source("ui/Gifts/ProfileGiftsContainer.java")
        media = self.source("ui/Components/SharedMediaLayout.java")
        profile = self.source("ui/ProfileActivity.java")
        self.assertIn("giftBatchMode == null ? View.GONE : View.VISIBLE", page)
        self.assertIn("setEnabled(!giftBatchBusy && !selectedGiftSerials.isEmpty())", page)
        self.assertIn("setTranslationY(-hiddenBottom - parent.inventoryBottomInset)", page)
        self.assertIn("parent.inventoryBottomInset + dp(giftBatchMode != null ? 72 : 12)", page)
        self.assertEqual(media.count("waysGramGiftsContainer.setInventoryBottomInset(pagesPaddingBottom)"), 2)
        self.assertIn("setPagesPaddingBottom(navigationBarHeight + additionNavigationBarHeight)", profile)

    def test_profile_nested_scroll_can_reach_gift_grid_and_return_to_header(self):
        profile = self.source("ui/ProfileActivity.java")
        media = self.source("ui/Components/SharedMediaLayout.java")
        self.assertIn("return waysGramGiftsContainer.getCurrentListView()", media)
        self.assertIn("top <= 0 && innerListView != null && dyUnconsumed != 0", profile)
        self.assertIn("innerListView.canScrollVertically(Integer.signum(dyUnconsumed))", profile)
        self.assertIn("innerListView.scrollBy(0, consumed[1])", profile)

    def test_shop_price_sort_is_persistent_and_uses_a_vector_icon(self):
        import xml.etree.ElementTree as ET
        sheet = self.source("ui/Gifts/GiftSheet.java")
        for fragment in ('getBoolean(PRICE_DESCENDING, false)', 'putBoolean(PRICE_DESCENDING, descending).apply()',
                         'topView.addView(sortButton', '.addChecked(priceDescending', '.addChecked(!priceDescending',
                         'items.subList(firstGift, items.size()).sort', 'Long.compare(shopPrice(b), shopPrice(a))',
                         'Long.compare(shopPrice(a), shopPrice(b))', 'return gift.resell_min_stars'):
            self.assertIn(fragment, sheet)
        for key in ('WaysGramGiftSortPrice', 'WaysGramGiftSortAscending', 'WaysGramGiftSortDescending'):
            self.assertIn(f'context.getString(R.string.{key})', sheet)
            for language in ('values', 'values-ru'):
                resources = ET.fromstring(self.archive.read(
                    f'WaysGram-Android/TMessagesProj/src/main/res/{language}/waysgram_gift_sort.xml'))
                self.assertTrue(resources.find(f"string[@name='{key}']").text.strip())
        path = 'WaysGram-Android/TMessagesProj/src/main/res/drawable/waysgram_gift_sort.xml'
        icon = ET.fromstring(self.archive.read(path))
        self.assertEqual(icon.tag, 'vector')
        self.assertIsNotNone(icon.find('path'))

    def test_waysgram_profile_keeps_media_and_gifts_as_separate_tabs(self):
        layout = self.source("ui/Components/SharedMediaLayout.java")
        tabs = layout.split("public void updateTabs(boolean animated)", 1)[1].split("private void startStopVisibleGifs", 1)[0]
        self.assertIn("hasMedia[0] > 0", tabs)
        self.assertIn("waysGramGiftsController.hasVisibleGifts()", tabs)
        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn("boolean visible = !nativeGifts.isEmpty()", controller)
        self.assertIn("boolean visibilityChanged = hasVisibleGifts != visible", controller)
        self.assertIn("hasVisibleGifts = visible", controller)
        self.assertIn("waysGramProfileOwner > 0 && org.telegram.tgnet.WaysGramTransport.ENABLED", tabs)
        self.assertIn("hasPhotoVideoTab != scrollSlidingTextTabStrip.hasTab(TAB_PHOTOVIDEO)", tabs)
        self.assertIn("if (hasPhotoVideoTab)", tabs)
        self.assertLess(tabs.index("tabs.add(new Pair(TAB_PHOTOVIDEO"),
                        tabs.index("tabs.add(new Pair(TAB_WAYSGRAM_GIFTS"))

    def test_profile_gift_tabs_show_three_animated_previews_and_refresh_them(self):
        layout = self.source("ui/Components/SharedMediaLayout.java")
        tabs = layout.split("public void updateTabs(boolean animated)", 1)[1].split(
            "private void startStopVisibleGifs", 1)[0]
        self.assertIn('giftsContainer.getLastEmojis(null)', tabs)
        self.assertIn('TextUtils.concat(getString(titleRes), previews)', tabs)
        self.assertIn('waysGramGiftsContainer.getLastEmojis(null)', tabs)
        self.assertIn('waysGramGiftsLastHash != waysGramGiftsContainer.getLastEmojisHash()', tabs)
        self.assertIn('waysGramGiftsLastHash = waysGramGiftsContainer != null', tabs)

        gifts = self.source("ui/Gifts/ProfileGiftsContainer.java")
        self.assertIn('gifts.size() < 3', gifts)
        self.assertIn('new AnimatedEmojiSpan(sticker, .9f, fontMetricsInt)', gifts)
        self.assertIn('Pair<Pair<Integer, Long>, Boolean>', gifts)

        strip = self.source("ui/Components/ScrollSlidingTextTabStrip.java")
        self.assertIn('new AnimatedEmojiSpan.TextViewEmojis(getContext())', strip)
        emoji = self.source("ui/Components/AnimatedEmojiSpan.java")
        self.assertIn('AnimatedEmojiSpan.drawAnimatedEmojis(canvas, getLayout(), stack', emoji)

        controller = self.source("messenger/waysgram/WaysGramProfileGiftsController.java")
        self.assertIn('if (changed || visibilityChanged)', controller)
        self.assertIn('notifyInventoryUpdated();', controller)
        self.assertIn('setInventoryUpdatedListener', layout)

    def test_profile_labels_refresh_does_not_reload_gifts(self):
        profile = self.source("messenger/waysgram/WaysGramUserProfileFragment.java")
        start = profile.index("private final Runnable waysGramLabelsTick")
        end = profile.index("@Override public void onResume()", start)
        tick = profile[start:end]
        self.assertIn('/api/labels?targets=', tick)
        self.assertIn('statusCode != 404 && statusCode != 405', tick)

    def test_purchase_text_and_owner_only_actions(self):
        bridge = self.source("tgnet/WaysGramGifts.java")
        self.assertIn('body.put("message", invoice.message.text)', bridge)
        self.assertIn('body.put("hide_name", invoice.hide_name)', bridge)
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        self.assertIn('return myProfile && isMine(currentAccount, dialogId)', sheet)
        self.assertIn('selfId != fromId || isForChannel || !myProfile', sheet)
        messages = self.source("messenger/waysgram/WaysGramGiftMessages.java")
        self.assertIn('action.flags |= TLObject.FLAG_1', messages)


    def test_upgrade_reel_downloads_and_waits_for_the_whole_model_pool(self):
        # Лента прокрутки улучшения умеет рисовать только уже скачанные анимации
        # (WaysGramGiftAttributes.documentById отдаёт документ лишь с диска), поэтому
        # снимок пула из одной модели крутился по кругу. Клиент должен сам поставить
        # в очередь весь пул и не стартовать спин, пока лента не наполнится.
        sheet = self.source("ui/Stars/StarGiftSheet.java")
        for marker in (
            "WAYSGRAM_REEL_MODELS = 8",
            "WAYSGRAM_REEL_PATTERNS = 3",
            "WAYSGRAM_PREVIEW_REEL_WAIT_ATTEMPTS = 10",
            "private void waysGramPrefetchReel(String giftId, JSONObject pool)",
            "waysGramPrefetchReel(preview == null",
            "private boolean waysGramReelReady(String giftId, JSONObject pool)",
            "waysGramHasAllAttributes(attributes) && (waitedEnough || waysGramReelReady(giftId, pool))",
            "final boolean reelReady = waysGramReelReady(resultGiftId, rollPool)",
            "final boolean reelWaitedEnough = attempts <= WAYSGRAM_REVEAL_ATTEMPTS - WAYSGRAM_REVEAL_REEL_WAIT_ATTEMPTS",
            "resultGiftId, rollPool);",
        ):
            self.assertIn(marker, sheet)
        # 0‰ в чипе шанса — это «<0.1 %», а не «0 %».
        self.assertIn('return permille <= 0 ? "<0.1%" : percents(permille);', sheet)
        self.assertNotIn("ButtonSpan.make(percents(rarity_permille)", sheet)


if __name__ == "__main__":
    unittest.main()
