#!/usr/bin/env python3
"""Static checks for the native WaysGram bridge, not a compiled/device test."""
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = 'WaysGram-Android/TMessagesProj/src/main/java/org/telegram/'


class NativeMessagingSourceChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = b''.join((ROOT / f'WaysGram-Android.zip.part{i}').read_bytes() for i in range(1, 6))
        cls.archive = zipfile.ZipFile(io.BytesIO(data))
        assert len(cls.archive.namelist()) == len(set(cls.archive.namelist()))

    @classmethod
    def tearDownClass(cls):
        cls.archive.close()

    def source(self, path):
        return self.archive.read(BASE + path).decode('utf-8')

    def test_customization_targets_only_navigation_layers_and_requires_apply(self):
        # Изолированная кастомизация: только фон под интерфейсом, шапка/таб-бар и
        # индикатор штатные (подробности — test_android_customization_isolation.py).
        settings = self.source('ui/SettingsActivity.java')
        custom = self.source('ui/WaysGramCustomizationActivity.java')
        launch = self.source('ui/LaunchActivity.java')
        self.assertNotIn('presentFragment(new WaysGramCustomizationActivity())', settings)
        self.assertNotIn('R.string.WgCustomization', settings)
        tabs = self.source('ui/MainTabsActivity.java')
        self.assertIn('tabsViewBackground = iBlur3FactoryGlass.create(tabsView', tabs)
        self.assertIn('tabsView.setBackground(WaysGramCustomizationActivity.wrapBackground(', tabs)
        self.assertIn('ACTION_OPEN_DOCUMENT', custom)
        self.assertIn('https://t.wg/custom/', custom)
        self.assertIn('WaysGramCustomizationActivity.isLink(data)', launch)
        self.assertIn('setPositiveButton(LocaleController.getString(R.string.WgCustomApply', custom)
        self.assertIn('if (title.isEmpty())', custom)

    def test_admin_labels_decorate_settings_header(self):
        settings = self.source('ui/SettingsActivity.java')
        self.assertIn('WaysGramPeerBadges.decorate(', settings)
        self.assertIn('currentAccount, user.id, UserObject.getUserName(user), settingsBadgeChanged', settings)
        self.assertIn('settingsBadgeTick.run();', settings)
        self.assertIn('cancelRunOnUIThread(settingsBadgeTick);', settings)

    def test_worn_gift_header_does_not_reuse_model_as_pattern(self):
        artwork = self.source('tgnet/WaysGramProfile.java')
        header = self.source('ui/ProfileActivity.java')
        self.assertIn('if (pattern != null && pattern.id == modelId) pattern = null;', artwork)
        self.assertIn('WaysGramGiftTraits.name(traits, "pattern")', artwork)
        self.assertIn('hasEmoji = document != null;', header)
        self.assertIn('emoji.set(document, AnimatedEmojiDrawable.CACHE_TYPE_ALERT_PREVIEW_STATIC, false);', header)

    def test_t_wg_is_not_registered_with_android_as_an_external_link(self):
        for path in self.archive.namelist():
            if path.endswith('/AndroidManifest.xml'):
                self.assertNotIn(b'android:host="t.wg"', self.archive.read(path), path)
        self.assertIn('WaysGramCustomizationActivity.isLink(uri)', self.source('messenger/browser/Browser.java'))

    def test_branded_links_keep_api_transport_separate(self):
        links = self.source('tgnet/WaysGramLinks.java')
        launch = self.source('ui/LaunchActivity.java')
        self.assertIn('HOST = "t.wg"', links)
        self.assertIn('BuildVars.WAYSGRAM_API_BASE_URL', links)
        self.assertIn('/api/(groups|channels)/invites/', links)
        self.assertIn('/api/channel-subscriptions/', links)
        self.assertIn('WaysGramLinks.isShareRoute(data)', launch)
        self.assertIn('WaysGramLinks.canonicalShareLink(invite.link)', self.source('ui/ManageLinksActivity.java'))
        self.assertIn('TL_channels_exportMessageLink', self.source('tgnet/WaysGramTransport.java'))

    def test_call_privacy_preferences_do_not_claim_call_support(self):
        profile = self.source('tgnet/WaysGramProfile.java')
        controls = self.source('ui/PrivacyControlActivity.java')
        self.assertIn('TL_inputPrivacyKeyPhoneCall) return "calls"', profile)
        self.assertIn('TL_inputPrivacyKeyPhoneP2P) return "calls-p2p"', profile)
        self.assertEqual(controls.count('R.string.WaysGramCallsPrivacyPending'), 2)

    def test_account_inactivity_deletion_requires_explicit_confirmation(self):
        settings = self.source('ui/PrivacySettingsActivity.java')
        self.assertIn('WAYS_GRAM_INACTIVITY_PATH = "/api/me/inactivity-deletion"', settings)
        self.assertIn('WaysGramApi.request("GET", WAYS_GRAM_INACTIVITY_PATH', settings)
        self.assertIn('WaysGramApi.request("PUT", WAYS_GRAM_INACTIVITY_PATH', settings)
        self.assertIn('saveWaysGramInactivity(token, 0, false)', settings)
        self.assertIn('.setPositiveButton(getString(R.string.Confirm), (d, button) -> saveWaysGramInactivity(token, days, true))', settings)
        self.assertIn('new JSONObject().put("days", days).put("confirm", confirmed)', settings)

    def test_change_number_uses_authenticated_waysgram_rotation(self):
        intro = self.source('ui/ActionIntroActivity.java')
        self.assertIn('ROTATE_NUMBER_PATH = "/api/me/rotate-number"', intro)
        self.assertIn('WaysGramApi.request("GET", ROTATE_NUMBER_PATH, null, token', intro)
        self.assertIn('WaysGramApi.request("POST", ROTATE_NUMBER_PATH, body, token', intro)
        self.assertIn('result.optBoolean("password_required")', intro)
        self.assertIn('new JSONObject().put("phone", phone).put("code", code)', intro)
        self.assertIn('getUserConfig().saveConfig(true)', intro)
        self.assertIn('NotificationCenter.mainUserInfoChanged', intro)

    def test_live_direct_events_deliver_without_waiting_for_history_sweep(self):
        poller = self.source('tgnet/WaysGramPoller.java')
        section = poller.split('private static void pollEvents(', 1)[1].split('private static void handleEvent', 1)[0]
        regular = section.split('long cursor =', 1)[1]
        self.assertLess(regular.index('deliverDirectEvent('), regular.index('if (sweep) refreshMessages('))
        self.assertIn('"&message_ids=" + id + "&include_peer=true"', poller)
        self.assertIn('if (!firstDelivery(account, peer, id)) return;', poller)

    def test_stock_boost_and_statistics_rows_are_restored(self):
        chat = self.source('ui/ChatActivity.java')
        edit = self.source('ui/ChatEditActivity.java')
        self.assertNotIn('!org.telegram.tgnet.WaysGramTransport.ENABLED && ChatObject.isBoostSupported(currentChat)', chat)
        self.assertIn('if (ChatObject.isBoostSupported(currentChat)', chat)
        self.assertNotIn('!org.telegram.tgnet.WaysGramTransport.ENABLED && ChatObject.isChannelAndNotMegaGroup(currentChat)', edit)
        self.assertIn('if (ChatObject.isChannelAndNotMegaGroup(currentChat) && !ChatObject.isCommunity(currentChat))', edit)

    def test_paid_channel_reactions_require_confirmation_and_reuse_pending_key(self):
        menu = self.source('ui/ChatActivity.java')
        edit = self.source('ui/ChatEditActivity.java')
        payment = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('items.add(LocaleController.getString(R.string.WaysGramPaidReactions));', menu)
        self.assertNotIn('R.string.WaysGramPaidReactions', edit)
        self.assertIn('retryKey != null ? retryKey : UUID.randomUUID().toString()', payment)
        checkout = payment.split('private static void confirm(BaseFragment', 1)[1]
        self.assertLess(checkout.index('putString(slot, key)'), checkout.index('request("POST", path'))
        self.assertIn('put("stars", amount), token, 15000, key', payment)
        self.assertIn('data.optLong("total_stars"), data.optLong("my_stars")', payment)

    def test_paid_media_picker_checkout_and_viewer_use_server_channel_id(self):
        menu = self.source('ui/ChatActivity.java')
        payment = self.source('ui/WaysGramPaidReactions.java')
        self.assertIn('PICK_WAYSGRAM_PAID_MEDIA', menu)
        self.assertIn('WaysGramPaidReactions.confirmPaidMediaUpload', menu)
        self.assertIn('WaysGramChats.channelServer(channel) + "/messages/" + post + "/paid-media"', payment)
        self.assertIn('put("approved_price_stars", price)', payment)
        self.assertIn('if (offer.optBoolean("unlocked"))', payment)
        self.assertIn('viewer.openPhoto', payment)

    def test_sponsored_channel_posts_use_distinct_routes_and_consented_price(self):
        inbox = self.source('ui/WaysGramChannelInbox.java')
        stats = self.source('ui/WaysGramPaidReactions.java')
        self.assertIn('sponsored_offers_supported', inbox)
        self.assertIn('path + "/sponsored-offers"', inbox)
        self.assertIn('actionPath + "publish-sponsored"', inbox)
        self.assertIn('put("approved_sponsor_stars", sponsor)', inbox)
        self.assertIn('putInt(slot + ":sponsor", sponsor)', inbox)
        self.assertIn('data.optLong("sponsorship_stars")', stats)

    def test_group_identity_maps_group_and_channel_peers_without_personal_sender(self):
        chat = self.source('ui/ChatActivity.java')
        helper = self.source('ui/WaysGramGroupIdentity.java')
        mapper = self.source('tgnet/WaysGramChats.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_group_identity', chat)
        self.assertIn('put("send_as_id", identity)', helper)
        self.assertIn('root(group) + "/identity-messages"', helper)
        self.assertIn('send(chat, account, group, token, identity, body, key)', helper)
        self.assertIn('message.from_id = peer;', mapper)
        self.assertIn('from.channel_id = channelTg(identity)', mapper)
        self.assertIn('message.noforwards = identity >= 0', mapper)

    def test_group_stories_use_membership_scoped_routes_and_permission_controls(self):
        chat = self.source('ui/ChatActivity.java')
        stories = self.source('ui/WaysGramGroupStories.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_group_stories', chat)
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_group_identity', chat)
        self.assertIn('root(group) + "/story-settings"', stories)
        self.assertIn('data.optBoolean("can_pin")', stories)
        self.assertIn('row.optBoolean("can_delete")', stories)
        self.assertIn('put("random_id", random)', stories)

    def test_topic_notifications_open_the_matching_account_topic(self):
        topics = self.source('ui/WaysGramGroupTopics.java')
        push = self.source('messenger/waysgram/WaysGramPushNotifications.java')
        launch = self.source('ui/LaunchActivity.java')
        self.assertIn('path + "/notifications"', topics)
        self.assertIn('launchIntent.putExtra("waysgram_topic_recipient", recipient)', push)
        self.assertIn('getClientUserId() == wanted', launch)
        self.assertIn('WaysGramGroupTopics.openTopic(this, currentAccount, group, pushedTopic)', self.source('ui/ChatActivity.java'))

    def test_channel_giveaways_have_owner_creation_and_member_entry(self):
        chat = self.source('ui/ChatActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_channel_giveaways', chat)
        self.assertIn('data.optBoolean("can_create")', helper)
        self.assertIn('data.optBoolean("can_enter")', helper)
        self.assertIn('path + "/" + id + "/entry"', helper)
        self.assertIn('R.string.WaysGramGiveawayFunding', helper)

    def test_channel_view_requests_feed_reach(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        chats = self.source('tgnet/WaysGramChats.java')
        analytics = self.source('ui/WaysGramPaidReactions.java')
        self.assertIn('TL_messages_getMessagesViews', transport)
        self.assertIn('/post-views', transport)
        self.assertIn('TLObject.FLAG_9 | TLObject.FLAG_10 | TLObject.FLAG_14', chats)
        self.assertIn('data.optLong("reached_accounts")', analytics)

    def test_paid_direct_text_confirms_exact_fee_and_preserves_retry(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        privacy = self.source('ui/PrivacySettingsActivity.java')
        helper = self.source('ui/WaysGramPaidDm.java')
        # Цена правится на штатном экране «Сообщения», своего диалога у WaysGram нет.
        self.assertIn('new PrivacyControlActivity(ContactsController.PRIVACY_RULES_TYPE_MESSAGES)', privacy)
        self.assertNotIn('WaysGramPaidDm', privacy)
        # Цену и исключения пишет штатный экран Telegram: ключ paid-messages и
        # global privacy settings, списание по-прежнему идёт через /message-fee.
        self.assertIn('"/api/chats/" + peer + "/message-fee"', helper)
        self.assertIn('AlertsCreator.showPayForMessageAlert(account, peer', helper)
        self.assertIn('putInt(slot, fee).putLong(slot + ":since", since).commit()', transport)
        self.assertIn('body.put("approved_fee_stars", approvedFee)', transport)
        self.assertIn('confirmPaidText(account, send, token, changed, false', transport)

    def test_community_boosts_use_waysgram_and_explicit_move_confirmation(self):
        chat = self.source('ui/ChatActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_community_boosts', chat)
        self.assertIn('"/api/community-boosts/" + (channel ? "channel/" : "group/")', helper)
        self.assertIn('R.string.WaysGramBoostMoveConfirm', helper)
        self.assertIn('new JSONObject().put("slow_mode_bypass", !bypass)', helper)

    def test_group_topics_use_separate_history_and_server_management(self):
        chat = self.source('ui/ChatActivity.java')
        topics = self.source('ui/WaysGramGroupTopics.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_group_topics', chat)
        forum = self.source('ui/WaysGramForumActivity.java')
        self.assertIn('"/api/groups/" + groupId + "/topics"', forum)
        self.assertIn('data.optBoolean("can_manage")', forum)
        self.assertIn('new JSONObject().put("closed", !closed)', topics)
        self.assertIn('path + "/messages?limit=25&before_id="', topics)
        self.assertIn('Intent.ACTION_OPEN_DOCUMENT', forum)
        self.assertIn('new JSONObject().put("media_id", media)', topics)
        self.assertIn('new JSONObject().put("message_id", message)', topics)
        self.assertIn('new WaysGramForumActivity(account, group, topic)', topics)
        self.assertIn('void renderThread(JSONObject data)', forum)
        self.assertIn('AndroidUtilities.cancelRunOnUIThread(refresh)', forum)

    def test_channel_inbox_uses_distinct_owner_and_reader_flows_and_confirms_fee(self):
        chat = self.source('ui/ChatActivity.java')
        edit = self.source('ui/ChatEditActivity.java')
        inbox = self.source('ui/WaysGramChannelInbox.java')
        self.assertNotIn('headerItem.lazilyAddSubItem(waysgram_channel_inbox', chat)
        self.assertNotIn('R.string.WaysGramInboxSettings', edit)
        self.assertIn('root + "/me"', inbox)
        self.assertIn('root + "/threads/"', inbox)
        self.assertIn('if (fee > 0 || proposal) confirm(', inbox)
        self.assertLess(inbox.index('putString(slot, key)'), inbox.index('request("POST", sponsor > 0'))
        self.assertIn('put("approved_fee_stars", fee).put("sponsor_stars", sponsor), token, 15000, key', inbox)
        self.assertIn('status == 402 ? R.string.WaysGramInboxFeeChanged', inbox)

    def test_channel_post_proposals_use_inbox_and_explicit_owner_actions(self):
        inbox = self.source('ui/WaysGramChannelInbox.java')
        self.assertIn('put("propose_post", proposal)', inbox)
        self.assertIn('"pending".equals(state)', inbox)
        self.assertIn('actionPath + (when > 0 ? "schedule" : "publish")', inbox)
        self.assertIn('actionPath + "decline"', inbox)
        self.assertIn('putBoolean(slot + ":proposal", proposal)', inbox)

    def test_channel_discussions_open_the_native_replies_thread(self):
        chat = self.source('ui/ChatActivity.java')
        editor = self.source('ui/ChatEditActivity.java')
        discussion = self.source('ui/WaysGramDiscussions.java')
        threads = self.source('tgnet/WaysGramThreads.java')
        chats = self.source('tgnet/WaysGramChats.java')
        transport = self.source('tgnet/WaysGramTransport.java')

        self.assertNotIn('items.add(LocaleController.getString(R.string.WaysGramDiscussionGroup));', chat)
        self.assertNotIn('WaysGramDiscussions.open(', chat,
                         'кнопка «Прокомментировать» не должна открывать старый диалог')
        self.assertIn('openDiscussionMessageChat(currentChat.id, message, message.getId(), linkedChatId, maxReadId, 0, null);', chat)
        self.assertIn('WaysGramDiscussions.settings(this, currentAccount, chatId)', editor)
        self.assertIn('create()', discussion)
        self.assertIn('loadFullChat(channel, 0, true)', discussion)
        self.assertIn('new ChatLinkActivity(channel, true)', discussion)
        self.assertIn('picker.setInfo(full)', discussion)
        self.assertIn('WaysGramChats.channelServer(channel)', discussion)

        # The native Telegram selector keeps search and sends its selected group
        # through the transport bridge to the WaysGram discussion-group endpoint.
        group_picker = self.source('ui/ChatLinkActivity.java')
        self.assertIn('boolean chooseDiscussionGroup', group_picker)
        self.assertIn('searchAdapter.searchDialogs(text)', group_picker)
        self.assertIn('TL_channels_getGroupsForDiscussion', group_picker)
        self.assertIn('showLinkAlert(chat, true)', group_picker)
        self.assertIn('linkChat(chat, null)', group_picker)
        self.assertIn('WaysGramChats.setDiscussionGroup(account, link.broadcast.channel_id, groupId)', transport)
        self.assertIn('"/api/channels/" + channelServer(channelTgId) + "/discussion-group"', chats)

        # The native Telegram thread screen asks for the discussion root, then its replies.
        self.assertIn('request instanceof TLRPC.TL_messages_getDiscussionMessage', threads)
        self.assertIn('request instanceof TLRPC.TL_messages_getReplies', threads)
        self.assertIn('"/api/channels/" + channel + "/messages/" + req.msg_id + "/discussion"', threads)
        self.assertIn('0, 0, 1, true, selfId, token', threads)
        self.assertIn('int root = WaysGramChats.serverGroupId(req.msg_id);', threads)
        self.assertIn('limit, false, selfId, token', threads)
        self.assertIn('out.count = thread.count;', threads)
        self.assertIn('"/api/groups/" + group', chats)
        self.assertIn('"/threads/"', chats)
        self.assertIn('if (addOffset != 0)', chats)
        self.assertIn('int lastCommentClientId = clientGroupId(lastComment);', chats)
        self.assertIn('WaysGramThreads.handle(account, request, selfId, expectedToken)', transport)

    def test_paid_subscription_links_require_explicit_confirm_and_stable_retry(self):
        launch = self.source('ui/LaunchActivity.java')
        editor = self.source('ui/ChatEditActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertIn('wg/subscription/', launch)
        self.assertNotIn('R.string.WaysGramSubscription', editor)
        checkout = helper.split('private static void confirmSubscription', 1)[1].split('private static void subscriptionReceipt', 1)[0]
        self.assertLess(checkout.index('putString(slot, key)'), checkout.index('request("POST", path'))
        self.assertIn('put("approved_price_stars", price), session, 15000, key', checkout)
        self.assertIn('data.optLong("purchased_until")', helper)

    def test_channel_analytics_is_owner_only_and_reads_real_revenue(self):
        editor = self.source('ui/ChatEditActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('WaysGramPaidReactions.showAnalytics', editor)
        self.assertNotIn('R.string.WaysGramChannelAnalytics', editor)
        self.assertIn('int[] days = {7, 30, 90}', helper)
        self.assertIn('data.optLong("paid_reaction_stars")', helper)
        for metric in ("paid_media_stars", "subscription_stars", "inbox_stars", "total_revenue_stars"):
            self.assertIn(f'data.optLong("{metric}")', helper)

    def test_group_analytics_uses_group_endpoint_and_activity_metrics(self):
        editor = self.source('ui/ChatEditActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('R.string.WaysGramGroupAnalytics', editor)
        self.assertIn('"/api/groups/" + group, true', helper)
        self.assertIn('data.optLong("messages_remaining"), data.optLong("unique_authors")', helper)

    def test_group_send_permissions_uses_supported_restrictions_mask(self):
        editor = self.source('ui/ChatEditActivity.java')
        helper = self.source('ui/WaysGramPaidReactions.java')
        self.assertNotIn('R.string.WaysGramGroupSendPermissions', editor)
        self.assertIn('path + "/send-permissions"', helper)
        self.assertIn('put("default_send_restrictions", updated)', helper)
        self.assertIn('data.has("anti_spam_enabled")', helper)
        self.assertIn('payload.put("anti_spam_enabled", filter)', helper)

    def test_group_roster_visibility_uses_server_setting(self):
        editor = self.source('ui/ChatEditActivity.java')
        self.assertNotIn('groupRosterVisibility(null)', editor)
        self.assertIn('request("PUT", group + "/member-visibility"', editor)
        self.assertIn('put("members_hidden", hide)', editor)

    def test_secret_numbers_are_grouped_and_valid_at_login(self):
        login = self.source('ui/LoginActivity.java')
        picker = self.source('ui/CountrySelectActivity.java')
        mapper = self.source('tgnet/WaysGramMapper.java')
        self.assertIn('{"111", "999", "0", "333", "666"}', mapper)
        self.assertIn('secret.waysGramSecret = true', login)
        self.assertIn("WaysGramMapper.isSecretNumberDigits(text))", login)
        self.assertIn("COUNTRY_STATE_INVALID && !isSecretLoginNumber()", login)
        self.assertIn('params.putString("ephone", phoneNumber);', login)
        self.assertIn('!secretNumber && (codeField.length() == 0 || phoneField.length() == 0)', login)
        self.assertIn('TYPE_SECRET_HEADER', picker)
        self.assertIn('sortedCountries.add(0, SECRET_SECTION)', picker)

    def test_cloud_password_uses_waysgram_challenge_and_authenticated_settings(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        login = self.source('ui/LoginActivity.java')
        settings = self.source('ui/PrivacySettingsActivity.java')
        self.assertIn('return new CloudPasswordRequired(challenge, phone)', transport)
        self.assertIn('response instanceof WaysGramTransport.CloudPasswordRequired', login)
        self.assertIn('WaysGramApi.request("POST", "/api/auth/verify-password", body, null', login)
        self.assertIn('!dialog.isShowing()) return;', login)
        self.assertIn('onAuthSuccess(WaysGramTransport.completeCloudLogin', login)
        self.assertIn('WAYS_GRAM_CLOUD_PATH = "/api/me/cloud-password"', settings)
        self.assertIn('WaysGramApi.request("PUT", WAYS_GRAM_CLOUD_PATH, body, token', settings)
        self.assertIn('password == null ? JSONObject.NULL : password', settings)
        email_row, password_row = settings.split('CharSequence val = "";', 1)[1].split('int icon = R.drawable.menu_2sv;', 1)
        self.assertNotIn('waysGramCloudEnabled', email_row)
        self.assertIn('waysGramCloudEnabled', password_row.split('position == passkeysRow', 1)[0])

    def test_global_auto_delete_uses_confirmed_default_and_supported_durations(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        settings = self.source('ui/AutoDeleteMessagesActivity.java')
        popup = self.source('ui/Components/AutoDeletePopupWrapper.java')
        self.assertIn('WaysGramApi.get(account, "/api/me/auto-delete").optInt("seconds")', transport)
        self.assertIn('WaysGramApi.put(account, "/api/me/auto-delete", body)', transport)
        self.assertLess(settings.index('if (!(response instanceof TLRPC.TL_boolTrue))'), settings.index('getUserConfig().setGlobalTtl(minutes)'))
        self.assertIn('(WaysGramTransport.ENABLED ? 30 : 31)', settings)
        self.assertIn('(waysGramTimer ? 30 : 31)', popup)

    def test_private_auto_delete_uses_server_and_applies_after_success(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        profile = self.source('tgnet/WaysGramProfile.java')
        controller = self.source('messenger/MessagesController.java')
        self.assertIn('WaysGramApi.put(account, "/api/chats/" + ttl.peer.user_id + "/auto-delete", body)', transport)
        self.assertIn('full.ttl_period = json.optInt("dm_auto_delete_seconds")', profile)
        handler = controller.split('public void setDialogHistoryTTL(long did, int ttl, Runnable onApplied)', 1)[1].split('private void applyDialogHistoryTTL', 1)[0]
        self.assertLess(handler.index('if (error != null || response == null)'), handler.index('applyDialogHistoryTTL(did, ttl)'))
        self.assertIn('setDialogHistoryTTL(dialog_id, time, () -> {', self.source('ui/ChatActivity.java'))
        self.assertIn('setDialogHistoryTTL(did, time, () -> {', self.source('ui/ProfileActivity.java'))

    def test_chat_settings_refresh_enter_and_guard_bluetooth(self):
        settings = self.source('ui/ThemeActivity.java')
        composer = self.source('ui/Components/ChatActivityEnterView.java')
        self.assertIn('editor.putBoolean("send_by_enter", !send)', settings)
        self.assertIn('public void onResume() {\n        sendByEnter = MessagesController.getGlobalMainSettings().getBoolean("send_by_enter", false);', composer)
        self.assertIn('chatActivityEnterView.onResume()', self.source('ui/ChatActivity.java'))
        bluetooth = settings.split('Utilities.Callback<Boolean> selectBluetooth = granted -> {', 1)[1].split('Dialog dialog', 1)[0]
        self.assertLess(bluetooth.index('if (!granted) return;'), bluetooth.index('SharedConfig.recordViaSco = true;'))
        self.assertIn('Build.VERSION.SDK_INT >= Build.VERSION_CODES.S', bluetooth)
        self.assertIn('Manifest.permission.BLUETOOTH_CONNECT, selectBluetooth', bluetooth)
        self.assertIn('selectBluetooth.run(true)', bluetooth)

    def test_single_emoji_uses_bundled_vector_animation(self):
        import gzip
        import json

        emoji = self.source('tgnet/WaysGramAnimatedEmoji.java')
        media = self.source('messenger/MediaDataController.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        self.assertIn('application/x-tgsticker', emoji)
        self.assertIn('WaysGramAnimatedEmoji.find(emoji)', media)
        self.assertIn('WaysGramAnimatedEmoji.getFile', transport)
        # Рисунки эмодзи лежат в assets/waysgram_emoji/art (см. test_android_reactions.py).
        for name in ('2764', '1f525', '2b50'):
            asset = 'WaysGram-Android/TMessagesProj/src/main/assets/waysgram_emoji/art/' + name + '.tgs'
            animation = json.loads(gzip.decompress(self.archive.read(asset)))
            self.assertEqual((animation['w'], animation['h'], animation['fr']), (512, 512, 60))
            self.assertTrue(any(t['a'] == 1 for layer in animation['layers'] for t in layer['ks'].values()))

    def test_message_poller_waits_for_events_without_fixed_success_delay(self):
        poller = self.source('tgnet/WaysGramPoller.java')
        api = self.source('tgnet/WaysGramApi.java')
        self.assertIn('&wait_seconds=', poller)
        self.assertIn('nextDelay = Math.max(0, 200 -', poller)
        self.assertIn('refreshMessages(account, first, selfId, token, generation);', poller)
        self.assertIn('newScheduledThreadPool(org.telegram.messenger.UserConfig.MAX_ACCOUNT_COUNT', api)

    def test_channel_creation_and_subscriber_requests_use_waysgram_routes(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        profile = self.source('tgnet/WaysGramProfile.java')
        users = self.source('ui/ChatUsersActivity.java')
        create = self.source('ui/ChannelCreateActivity.java')
        channel_ui = self.source('ui/ProfileActivity.java')
        self.assertIn('WaysGramChats.channelParticipant(account', transport)
        self.assertIn('body.put("is_public", false)', profile)
        self.assertIn('WaysGramChats.CHANNEL_OFFSET) {\n                req.filter = new TLRPC.TL_channelParticipantsRecent()', users)
        self.assertIn('WaysGramInvites.channelInvite(account, id', create)
        self.assertNotIn('waysGramBroadcast', channel_ui)
        self.assertIn('if (ChatObject.canManageCalls(chat) && chatInfo.call == null)', channel_ui)
        self.assertIn('status.expires = lastSeen', self.source('tgnet/WaysGramMapper.java'))

    def test_channel_story_recorder_and_profile_use_server(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        stories = self.source('tgnet/WaysGramStories.java')
        chats = self.source('tgnet/WaysGramChats.java')
        profile = self.source('ui/ProfileActivity.java')
        self.assertIn('WaysGramStories.handle(account, request, selfId)', transport)
        self.assertIn('WaysGramMedia.uploadFor(account, send.media)', stories)
        self.assertIn('WaysGramApi.post(account, path(channelId), body)', stories)
        self.assertIn('full.stories = WaysGramStories.active', chats)
        self.assertIn('if (canAddStory)', profile)

    def test_blocked_users_ui_uses_server_list_and_mutations(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        self.assertIn('TLRPC.TL_contacts_getBlocked', transport)
        self.assertIn('WaysGramApi.get(account, "/api/blocks")', transport)
        self.assertIn('out.blocked.add(peer)', transport)
        self.assertIn('WaysGramApi.post(account, "/api/blocks", body)', transport)
        self.assertIn('WaysGramApi.delete(account, "/api/blocks/" + peer.user_id)', transport)

    def test_basic_group_admin_editor_uses_native_group_request(self):
        ui = self.source('ui/ChatRightsEditActivity.java')
        controller = self.source('messenger/MessagesController.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        self.assertIn('!isWaysGramBasicAdmin() && !ChatObject.isChannel(currentChat)', ui)
        self.assertIn('req.waysGramRights = (rights.change_info ? 1 : 0)', controller)
        self.assertIn('edit.is_admin, edit.waysGramRights', transport)
        self.assertIn("rights.manage_call ? 32 : 0", controller)
        self.assertIn("Настраивать медленный режим", ui)
        self.assertIn("showWaysGramMuteDuration(userId, rights)", self.source("ui/ProfileActivity.java"))
        profile = self.source("ui/ProfileActivity.java")
        self.assertIn("int[] bits = {1, 2, 4, 8, 16, 32}", profile)
        self.assertNotIn("otherItem.addSubItem(WAYSGRAM_SLOW_MODE", profile)

    def test_empty_chat_dialogs_do_not_shift_peer_messages(self):
        chats = self.source('tgnet/WaysGramChats.java')
        collect = chats.split('Snapshot collect(', 1)[1].split('// ---------------------------------------------------------------- history', 1)[0]
        self.assertIn('last == null ? 0 : clientGroupId', collect)
        self.assertIn('last == null ? 0 : last.optInt', collect)
        self.assertEqual(collect.count('if (last != null) out.messages.add'), 2)
        self.assertIn('channelDialog.flags |= TLObject.FLAG_0', collect)
        transport = self.source('tgnet/WaysGramTransport.java')
        peer_dialogs = transport.split('private static TLObject getPeerDialogs(', 1)[1]
        self.assertIn('wantedChannels.contains(message.peer_id.channel_id)', peer_dialogs)
        self.assertNotIn('chats.messages.get(i)', peer_dialogs)

    def test_file_completion_and_cancellation_use_stage_queue(self):
        conn = self.source('tgnet/ConnectionsManager.java')
        loader = self.source('messenger/FileLoadOperation.java')
        sync = conn.split('public int sendRequestSync(', 1)[1].split('public int sendRequest(', 1)[0]
        self.assertIn('-> Utilities.stageQueue.postRunnable', sync)
        self.assertIn('response.freeResources()', sync)
        cancel = conn.split('boolean notifyServer, Runnable onCancelled)', 1)[1]
        self.assertLess(cancel.index('stageQueue.postRunnable(onCancelled)'), cancel.index('native_cancelRequest'))
        self.assertIn('info != null && info.requestToken != 0', loader)
        self.assertIn('requestInfo != null && requestInfo.requestToken != 0', loader)
        self.assertIn('waitingForCancelledCount[0] == 0 && fullyCancelled != null', loader)

    def test_inbox_catchup_and_empty_history(self):
        poller = self.source('tgnet/WaysGramPoller.java')
        self.assertIn('first && c.optInt("unread_count") == 0', poller)
        self.assertIn('known = first ? c.optInt("my_read_id", 0) : 0', poller)
        controller = self.source('messenger/MessagesController.java')
        self.assertIn('WaysGramTransport.ENABLED && isCache && dialogId < 0', controller)
        self.assertIn('NotificationCenter.loadingMessagesFailed, classGuid, req, error, loadIndex', controller)
        self.assertIn('waitingForLoad.remove((Integer) args[3])', self.source('ui/ChatActivity.java'))

    def test_native_photo_orientation_and_complete_binary_downloads(self):
        loader = self.source('messenger/ImageLoader.java')
        self.assertIn('if (waysGramPhoto ||', loader)
        self.assertIn('rotation == 90 || rotation == 270', self.source('tgnet/WaysGramMedia.java'))
        api = self.source('tgnet/WaysGramApi.java')
        self.assertIn('"Accept-Encoding", "identity"', api)
        self.assertIn('expected != out.size()', api)

    def test_native_reschedule_has_a_separate_request_and_keeps_scheduled_id(self):
        scheduled = self.source('tgnet/WaysGramScheduled.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        chat = self.source('ui/ChatActivity.java')
        self.assertIn('request instanceof WaysGramScheduled.RescheduleRequest', transport)
        self.assertIn('WaysGramScheduled.reschedule(account', transport)
        self.assertIn('"PATCH", "/api/messages/scheduled/" + (req.id / 2)', scheduled)
        self.assertIn('body.put("peer_id", peer)', scheduled)
        self.assertIn('row.optInt("native_id") != req.id', scheduled)
        self.assertIn('TL_updateNewScheduledMessage', scheduled)
        self.assertIn('new org.telegram.tgnet.WaysGramScheduled.RescheduleRequest()', chat)

    def test_native_repeat_picker_matches_the_server_intervals(self):
        alerts = self.source('ui/Components/AlertsCreator.java')
        scheduled = self.source('tgnet/WaysGramScheduled.java')
        self.assertIn('final int repeatCount = waysGram ? 3 : repeatValues.length', alerts)
        self.assertIn('if (!waysGram && !UserConfig.getInstance(UserConfig.selectedAccount).isPremium())', alerts)
        self.assertIn('body.put("repeat_interval_seconds", req.schedule_repeat_period)', scheduled.split('public static TLObject reschedule', 1)[1])

    def test_native_scheduled_messages_cannot_enter_ordinary_text_editor(self):
        chat = self.source('ui/ChatActivity.java')
        editor = chat.split('private void startEditingMessageObject(MessageObject messageObject, boolean asSuggestion)', 1)[1]
        self.assertIn('chatMode == MODE_SCHEDULED || messageObject.scheduled', editor.split('if (selectionReactionsOverlay', 1)[0])

    def test_pins_bridge_scope_paging_and_refresh(self):
        pins = self.source('tgnet/WaysGramPins.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        media = self.source('messenger/MediaDataController.java')
        chat = self.source('ui/ChatActivity.java')
        profile = self.source('tgnet/WaysGramProfile.java')
        chats = self.source('tgnet/WaysGramChats.java')
        for value in ('/api/pins/capabilities', '/api/pins/v2', '"one_side", req.pm_oneside',
                      '"notify", !req.silent', 'WaysGramChats.serverGroupId', 'order_by_id=true',
                      '"total_count"', 'TL_messages_messagesSlice', 'PINS_CHANGED_RETRY',
                      '/api/pins/clear', 'java.util.UUID.randomUUID()', 'null, token, 30000'):
            self.assertIn(value, pins)
        for value in ('TL_messages_updatePinnedMessage', 'TL_messages_unpinAllMessages',
                      'TL_inputMessagesFilterPinned', 'pinQueue(account)',
                      'pinReadRequest', 'WaysGramPins.change', 'WaysGramPins.clear', 'WaysGramPins.search'):
            self.assertIn(value, transport)
        for kind in ('pin', 'unpin', 'pin_local', 'unpin_local'):
            self.assertIn('kind.equals("' + kind + '")', poller)
        self.assertIn('loadPinnedMessages(dialogId, 0, 0)', poller)
        self.assertIn('pendingPinnedRefresh', media)
        self.assertIn('Never erase a good local snapshot', media)
        self.assertIn('loadPinnedMessages(dialog_id, 0, 0)', chat)
        self.assertIn('full.can_pin_message = !WaysGramBotFather.is(userId)', profile)
        self.assertIn('chat.admin_rights = groupAdminRights(', chats)
        self.assertIn('rights.pin_messages = (mask & 8) != 0', chats)

    def test_pin_refresh_retry_and_pinned_screen_reconcile(self):
        media = self.source('messenger/MediaDataController.java')
        chat = self.source('ui/ChatActivity.java')
        controller = self.source('messenger/MessagesController.java')
        for marker in ('pinnedLoadTokens', 'pinnedRetries', 'pinnedRetryAttempts',
                       'schedulePinnedRetry(dialogId, pinToken, error != null && error.code == 420)', 'error.code == -1000',
                       'error.code >= 500', 'PINS_CHANGED_RETRY', 'Math.min(60000L',
                       'AndroidUtilities.cancelRunOnUIThread', 'pinnedRetries.size() >= 128',
                       'if (floodWait) delay = Math.max(delay, 30000L)',
                       'TextUtils.equals(pinToken, org.telegram.tgnet.WaysGramApi.getToken(currentAccount))'):
            self.assertIn(marker, media)
        for marker in ('maxPinnedMessageId = pinnedMessageIds.isEmpty()',
                       'oldPinned.keySet()', 'if (!pinnedMessageObjects.containsKey(oldId))',
                       'processDeletedMessages(removed, ChatObject.isChannel(currentChat) ? -dialog_id : 0, false, false)',
                       'messagesDict[0].get(mid) == null', 'MessageObject copy = new MessageObject(object.currentAccount',
                       'replaceMessageObjects(replacements, 0, false)',
                       'processNewMessages(added, false)'):
            self.assertIn(marker, chat)
        segment = controller[controller.index('    public void unpinAllMessages('):controller.index('    public void deleteAllReactionsFrom(')]
        self.assertIn('final String pinToken', segment)
        self.assertIn('else if (org.telegram.tgnet.WaysGramTransport.ENABLED)', segment)
        self.assertIn('getMediaDataController().loadPinnedMessages(pinnedDialogId, 0, 0)', segment)

    def test_pin_clear_snapshot_and_durable_retry(self):
        pins = self.source('tgnet/WaysGramPins.java')
        for marker in ('clear_snapshot', '/api/pins/clear/v2', 'snapshot_event_id',
                       '"SHA-256"', 'waysgram_pin_clear', 'pending.optString("session")',
                       'PIN_CLEAR_PENDING_EXPIRED', '6L * 24 * 60 * 60 * 1000',
                       'prefs.edit().putString(prefKey, pending.toString()).commit()',
                       'prefs.edit().remove(prefKey).commit()', 'body, token, 30000, key'):
            self.assertIn(marker, pins)
        self.assertLess(pins.index('putString(prefKey, pending.toString()).commit()'),
                        pins.index('"POST", "/api/pins/clear/v2"'))
        chat = self.source('ui/ChatActivity.java')
        controller = self.source('messenger/MessagesController.java')
        notifications = self.source('messenger/NotificationCenter.java')
        self.assertIn('waysGramPinError = totalEvents++', notifications)
        self.assertIn('NotificationCenter.waysGramPinError', controller)
        self.assertIn('LaunchActivity.getSafeLastFragment() == this', chat)
        self.assertIn('R.string.WaysGramPinClearExpired', chat)
        self.assertIn('processDeletedMessages(ids, ChatObject.isChannel(currentChat) ? -dialog_id : 0, false)', chat)
        for lang in ('values', 'values-ru'):
            strings = self.archive.read(f'WaysGram-Android/TMessagesProj/src/main/res/{lang}/strings.xml').decode('utf-8')
            for name in ('WaysGramPinActionFailed', 'WaysGramPinClearExpired', 'WaysGramPinUpdateRequired'):
                self.assertIn('name="' + name + '"', strings)

    def test_pin_recovery_uses_session_bound_serial_queue(self):
        pins = self.source('tgnet/WaysGramPins.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        for marker in ('static String recoverPendingClear(', 'prefs.getAll().entrySet()',
                       'TextUtils.equals(digest, pending.optString("session"))',
                       'age > 6L * 24 * 60 * 60 * 1000', 'eligible.higherKey(afterKey)',
                       'sendPendingClear(account, token, t, prefs, name, pending)',
                       'e.status != 401 && e.status != 429', 'refreshAfterRecovery(account, token, dialogId, null)',
                       'WaysGramPoller.isRunning(account)'):
            self.assertIn(marker, pins)
        for marker in ('recoveringPins[account]', 'lastPinRecovery[account] < 30000',
                       'pinQueue(account).execute', 'WaysGramPins.recoverPendingClear',
                       'TextUtils.equals(token, WaysGramApi.getToken(account))'):
            self.assertIn(marker, transport)
        self.assertIn('WaysGramTransport.schedulePendingPinRecovery(account)', poller)
        connections = self.source('tgnet/ConnectionsManager.java')
        self.assertIn('WaysGramPoller.start(currentAccount)', connections)

    def test_pins_use_batched_history_when_available_and_keep_service_messages(self):
        pins = self.source('tgnet/WaysGramPins.java')
        media = self.source('messenger/MediaDataController.java')
        for marker in ('capabilities.optBoolean("batch_message_ids")',
                       '"/messages?message_ids="', '"&message_ids="',
                       'java.util.HashSet<Integer> requested', 'batch.put(id, row)',
                       'if (row == null) throw new WaysGramApi.ApiException(409, "PINS_CHANGED_RETRY")',
                       'WaysGramChats.groupMessage(row, t.id, selfId, account)',
                       'WaysGramChats.channelMessage(row, WaysGramChats.channelTg(t.id), selfId)',
                       'WaysGramMapper.toMessage(row, selfId, account)',
                       'WaysGramMedia.attach(account, message, row)',
                       'WaysGramMessages.fetchPrivate(account, t.id, id, selfId, token)'):
            self.assertIn(marker, pins)
        self.assertIn('message instanceof TLRPC.TL_messageService && !org.telegram.tgnet.WaysGramTransport.ENABLED', media)
        self.assertIn('message instanceof TLRPC.TL_messageEmpty', media)

    def test_local_reaction_picker_and_bubble_fallback(self):
        import xml.etree.ElementTree as ET
        chat = self.source('ui/ChatActivity.java')
        bubble = self.source('ui/Components/Reactions/ReactionsLayoutInBubble.java')
        start = chat.index('    private boolean canUseWaysGramReactions(')
        end = chat.index('    public void selectReaction(', start)
        picker = chat[start:end]
        palette = self.source('tgnet/WaysGramReactions.java')
        self.assertIn('WaysGramReactions.contains(emoji)', picker)
        for value in ('👍', '❤️', '😂', '😮', '😢', '🎉', '🙏'):
            self.assertIn('"' + value + '"', palette)
        for guard in ('WaysGramTransport.ENABLED', 'chatMode == MODE_DEFAULT', '!isThreadChat()',
                      '!isSecretChat()', '!message.messageOwner.isThreadMessage',
                      'message.getId() > 0', 'message.isReactionsAvailable()',
                      '!message.isSecretMedia()', 'getMessagesController().isFrozen()',
                      'ChatObject.ACTION_SEND_REACTIONS', 'chosen.size() >= 3',
                      'visibleReaction.documentId == reaction.documentId', 'waysGramReactionRequests.contains(key)',
                      'getSendMessagesHelper().sendReaction(message, visibleReactions',
                      'waysGramReactionRequests.remove(key)'):
            self.assertIn(guard, picker)
        self.assertIn('if (!selected && !added)', picker)
        self.assertIn('ArrayList<ReactionsLayoutInBubble.VisibleReaction> visibleReactions = message.getChoosenReactions();', picker)
        self.assertIn('options.isEmpty() && optionsView == null && !waysGramReactionMenu', chat)
        self.assertNotIn('showWaysGramReactionPicker', chat)
        self.assertNotIn('R.string.WaysGramReactionSelected', chat)
        self.assertIn('isReactionsAvailable = waysGramReactionMenu', chat)
        self.assertIn('reactionsLayout.setWaysGramMessage(messageWithReactions)', chat)
        panel = self.source('ui/Components/ReactionsContainerLayout.java')
        self.assertIn('selectedReactions.addAll(message.getChoosenReactions())', panel)
        self.assertIn('for (String emoji : org.telegram.tgnet.WaysGramReactions.EMOJI)', panel)
        self.assertIn('waysGramPalette ? Math.min(7, getItemsCount())', panel)
        self.assertIn('&& !MediaDataController.getInstance(currentAccount).getReactionsMap().containsKey(react.emojicon)', panel)
        self.assertIn('Emoji.getEmojiDrawable(react.emojicon)', panel)
        self.assertIn('selectWaysGramReaction(cell, primaryMessage, reactionsLayout', chat)
        self.assertNotIn('isReactionsViewAvailable = !org.telegram.tgnet.WaysGramTransport.ENABLED', chat)
        self.assertIn('isReactionsViewAvailable = !isEphemeral', chat)
        self.assertIn('imageReceiver.setImageBitmap(Emoji.getEmojiDrawable(visibleReaction.emojicon))', bubble)
        keys = {'WaysGramReactionSelected', 'WaysGramReactionNotSelected', 'WaysGramReactionPending',
                'WaysGramReactionUnsupported', 'WaysGramReactionLimit'}
        for language in ('values', 'values-ru'):
            path = f'WaysGram-Android/TMessagesProj/src/main/res/{language}/waysgram_reactions.xml'
            xml = ET.fromstring(self.archive.read(path))
            self.assertEqual({entry.attrib['name'] for entry in xml}, keys)
            self.assertTrue(all(entry.text for entry in xml))

    def test_received_and_cached_plain_messages_are_linkified(self):
        obj = self.source('messenger/MessageObject.java')
        mapper = self.source('tgnet/WaysGramMapper.java')
        self.assertIn('WaysGramMapper.applyTextEntities(messageOwner)', obj)
        self.assertIn('messageOwner.send_state == MESSAGE_SEND_STATE_SENT', obj)
        self.assertIn('!message.entities.isEmpty()', mapper)
        self.assertIn('new TLRPC.TL_messageEntityMention()', mapper)
        self.assertIn('new TLRPC.TL_messageEntityHashtag()', mapper)
        self.assertIn('new TLRPC.TL_messageEntityUrl()', mapper)
        self.assertIn('entity.offset = matcher.start()', mapper)
        self.assertIn('message.flags |= TLRPC.MESSAGE_FLAG_HAS_ENTITIES', mapper)

    def test_format_entities_bridge_single_messages(self):
        mapper = self.source('tgnet/WaysGramMapper.java')
        self.assertIn('Long.parseLong(item.optString("document_id", ""))', mapper)
        self.assertNotIn('.document_id = item.optLong("document_id")', mapper)
        transport = self.source('tgnet/WaysGramTransport.java')
        chats = self.source('tgnet/WaysGramChats.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        media = self.source('tgnet/WaysGramMedia.java')
        helper = self.source('messenger/SendMessagesHelper.java')
        for entity, kind in (('Bold', 'bold'), ('Italic', 'italic'), ('Underline', 'underline'),
                             ('Strike', 'strike'), ('Spoiler', 'spoiler'), ('Code', 'code'),
                             ('Pre', 'pre'), ('TextUrl', 'text_url'), ('Url', 'url'),
                             ('Mention', 'mention'), ('Hashtag', 'hashtag')):
            self.assertIn('instanceof TLRPC.TL_messageEntity' + entity, mapper)
            self.assertIn('case "' + kind + '": entity = new TLRPC.TL_messageEntity' + entity, mapper)
        for value in ('FORMATTING_NOT_SUPPORTED', 'entity.offset', 'entity.length',
                      'item.put("language"', 'item.put("url"', 'Character.isLowSurrogate',
                      'length > message.message.length() - offset', 'readTextEntities(message, json)',
                      'existing instanceof TLRPC.TL_messageEntityCode', 'if (blocked) continue;'):
            self.assertIn(value, mapper)
        self.assertIn('WaysGramMapper.writeTextEntities(send.entities)', transport)
        self.assertLess(transport.index('JSONArray captionEntities = WaysGramMapper.writeTextEntities'),
                        transport.index('WaysGramMedia.uploadFor(account, send.media)'))
        self.assertIn('WaysGramMapper.readTextEntities(formatted, result)', transport)
        self.assertIn('sent.entities = formatted.entities', transport)
        self.assertIn('sent.flags |= TLObject.FLAG_7', transport)
        for section in (transport, chats):
            self.assertIn('body.put("entities", entities)', section)
        self.assertIn('body.put("entities", WaysGramMapper.writeTextEntities(req.entities))', messages)
        self.assertIn('WaysGramMapper.writeTextEntities(item.entities)', messages)
        self.assertIn('hasCaptionEntities |= entities.length() > 0', messages)
        self.assertIn('request.message = message[0].toString()', helper)
        self.assertIn('json.optJSONArray("entities").length() == 0', media)

    def test_typing_bridge_is_scoped_serial_and_ephemeral(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        typing = self.source('tgnet/WaysGramTyping.java')
        controller = self.source('messenger/MessagesController.java')
        self.assertIn('request instanceof TLRPC.TL_messages_setTyping', transport)
        self.assertIn('typingRequest ? typingQueue(account)', transport)
        self.assertIn('newSingleThreadExecutor', transport)
        self.assertIn('SystemClock.elapsedRealtime() - queuedAt > 8000', transport)
        self.assertIn('!TextUtils.equals(reactionToken, WaysGramApi.getToken(account))', transport)
        self.assertIn('WaysGramTyping.start(account)', poller)
        self.assertIn('WaysGramTyping.stop(account)', poller)
        self.assertIn('!org.telegram.tgnet.WaysGramTransport.ENABLED && user.status != null', controller)
        for value in ('TL_inputPeerUser', 'TL_inputPeerChat', 'req.top_msg_id != 0',
                      'TL_sendMessageTypingAction', 'TL_sendMessageCancelAction', 'WaysGramApi.request("PUT", "/api/typing", body, token, 30000)',
                      '/api/typing/active?limit=500', 'MAX_PAGES = 40', 'next_cursor', 'after_scope',
                      'generation[account] != expectedGeneration', 'TextUtils.equals(token, WaysGramApi.getToken(account))',
                      'TL_updateUserTyping', 'TL_updateChatUserTyping', 'remaining > 8',
                      'item.deadline <= SystemClock.elapsedRealtime()', 'if (complete)',
                      'if (controller.getUser(item.user) == null)', 'newSingleThreadScheduledExecutor'):
            self.assertIn(value, typing)
        self.assertNotIn('TL_inputPeerChannel)', typing)

    def test_group_and_channel_load_old_pages(self):
        chats = self.source('tgnet/WaysGramChats.java')
        self.assertIn('serverGroupId(req.offset_id)', chats)
        self.assertIn('serverGroupId(req.min_id)', chats)
        self.assertIn('"&before_id=" + before', chats)
        self.assertIn('"&after_id=" + after', chats)
        self.assertIn('"/api/groups/" + id + "/messages" + paging', chats)
        self.assertIn('"/api/channels/" + serverId + "/messages" + paging', chats)

    def test_static_location_has_native_send_and_receive_bridge(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        media = self.source('tgnet/WaysGramMedia.java')
        self.assertIn('send.media instanceof TLRPC.TL_inputMediaGeoPoint', transport)
        self.assertIn('body.put("location", location)', transport)
        chats = self.source('tgnet/WaysGramChats.java')
        self.assertIn('body.put("location", location)', chats)
        self.assertIn('TLRPC.TL_inputPeerChat || send.peer instanceof TLRPC.TL_inputPeerChannel', transport)
        self.assertIn('WaysGramApi.postIdempotent(account, "/api/groups/"', chats)
        self.assertIn('Long.toString(randomId).getBytes(java.nio.charset.StandardCharsets.UTF_8)', chats)
        self.assertIn('send.schedule_date != 0', transport)
        self.assertIn('TLRPC.TL_inputPeerSelf', transport)
        self.assertIn('json.optDouble("location_latitude"', media)
        self.assertIn('json.optJSONObject("location")', media)
        self.assertIn('new TLRPC.TL_messageMediaGeo()', media)
        self.assertIn('new TLRPC.TL_messageMediaVenue()', media)

    def test_waysgram_address_search_uses_device_geocoder_without_bot(self):
        adapter = self.source('ui/Adapters/BaseLocationAdapter.java')
        search = adapter[adapter.index('    private void searchWaysGramAddresses('):
                         adapter.index('    protected void update(boolean animated)')]
        self.assertIn('Geocoder.isPresent()', search)
        self.assertIn('Utilities.globalQueue.postRunnable', search)
        self.assertIn('geocoder.getFromLocationName(query, 5)', search)
        self.assertIn('generation == waysGramSearchGeneration', search)
        self.assertIn('generation != waysGramSearchGeneration', search)
        self.assertIn('AndroidUtilities.runOnUIThread', search)
        self.assertIn('locations.addAll(found)', search)
        self.assertIn('venue.provider = "android-geocoder"', search)
        self.assertIn('venue.icon = "pin"', search)
        self.assertNotIn('TL_messages_getInlineBotResults', search)
        start = adapter.index('    public void searchPlacesWithQuery(final String query, final Location coordinate, boolean searchUser, boolean animated)')
        end = adapter.index('        TLObject object =', start)
        entry = adapter[start:end]
        self.assertIn('WaysGramTransport.ENABLED && !stories && !biz', entry)
        self.assertLess(entry.index('searchWaysGramAddresses('), entry.index('return;'))
        self.assertIn('Utilities.searchQueue.cancelRunnable(searchRunnable)', adapter)
        self.assertIn('codePointCount', search)

    def test_address_search_handles_permission_and_provider_failures(self):
        adapter = self.source('ui/Adapters/BaseLocationAdapter.java')
        results = self.source('ui/Adapters/LocationActivitySearchAdapter.java')
        attach = self.source('ui/Components/ChatAttachAlertLocationLayout.java')
        activity = self.source('ui/LocationActivity.java')
        delayed = adapter[adapter.index('    public void searchDelayed('):adapter.index('    private void searchBotUser(')]
        self.assertIn('places.clear()', delayed)
        self.assertIn('locations.clear()', delayed)
        self.assertLess(delayed.index('locations.clear()'), delayed.index('searchWaysGramAddresses(query.trim(), generation)'))
        self.assertIn('query.codePointCount(0, query.length()) > 200', adapter)
        self.assertIn('WG_SEARCH_UNAVAILABLE', adapter)
        self.assertIn('WG_SEARCH_TOO_LONG', adapter)
        self.assertIn('generation != waysGramSearchGeneration) return', adapter)
        self.assertIn('!myLocationDenied || org.telegram.tgnet.WaysGramTransport.ENABLED && !stories && !biz && isSearching()', results)
        self.assertEqual(attach.count('locationDenied && !parentAlert.isStoryLocationPicker && !org.telegram.tgnet.WaysGramTransport.ENABLED'), 2)
        for screen in (attach, activity):
            self.assertIn('searchAdapter.getWaysGramSearchError()', screen)
            self.assertIn('R.string.WaysGramAddressSearchUnavailable', screen)
            self.assertIn('R.string.WaysGramAddressSearchTooLong', screen)
        import xml.etree.ElementTree as ET
        keys = {'WaysGramAddressSearchError', 'WaysGramAddressSearchUnavailable', 'WaysGramAddressSearchTooLong'}
        for language in ('values', 'values-ru'):
            path = f'WaysGram-Android/TMessagesProj/src/main/res/{language}/waysgram_location.xml'
            xml = ET.fromstring(self.archive.read(path))
            self.assertEqual({entry.attrib['name'] for entry in xml}, keys)
            self.assertTrue(all(entry.text for entry in xml))

    def test_venue_send_receive_and_metadata(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        media = self.source('tgnet/WaysGramMedia.java')
        utils = self.source('messenger/utils/tlutils/TlUtils.java')
        for value in ('send.media instanceof TLRPC.TL_inputMediaVenue', 'location.put("label", place.title',
                      'venue.put("address", place.address', 'venue.put("provider", place.provider',
                      'venue.put("venue_id", place.venue_id', 'venue.put("venue_type", place.venue_type',
                      'location.put("venue", venue)'):
            self.assertIn(value, transport)
        for value in ('location.optJSONObject("venue")', 'json.optString("location_venue_json"',
                      'details.optString("address"', 'details.optString("provider"',
                      'details.optString("venue_id"', 'details.optString("venue_type"'):
            self.assertIn(value, media)
        self.assertIn('WaysGramTransport.ENABLED && location.venue_type != null ? location.venue_type', utils)
        self.assertIn('TlUtils.toInputMediaGeo(location)', self.source('messenger/SendMessagesHelper.java'))

    def test_native_location_accepts_default_sender_but_not_alternate_identity(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        location = transport.split('if (send.media instanceof TLRPC.TL_inputMediaGeoPoint', 1)[1].split('JSONArray captionEntities', 1)[0]
        self.assertIn('!usesDefaultLocationSender(send.send_as, send.peer, selfId)', location)
        self.assertNotIn('send.send_as != null', location)
        helper = transport.split('private static boolean usesDefaultLocationSender', 1)[1].split('private static TLObject', 1)[0]
        self.assertIn('sender.user_id == selfId', helper)
        self.assertIn('sender.channel_id == target.channel_id', helper)

    def test_native_text_edit_uses_supported_put_and_shows_actual_error(self):
        chat = self.source('ui/ChatActivity.java')
        preflight = chat.split('WaysGram checks ownership on the edit PUT', 1)[1].split('TL_messages_getMessageEditData req', 1)[0]
        self.assertIn('!org.telegram.tgnet.WaysGramTransport.ENABLED', preflight)
        api = self.source('tgnet/WaysGramApi.java')
        bridge = self.source('tgnet/WaysGramMessages.java')
        self.assertIn('return request("PUT", path, body, getToken(account), 30000)', api)
        start = bridge.index('public static TLObject edit(')
        end = bridge.index('// ---------------------------------------------------------------- deleting', start)
        edit = bridge[start:end]
        for route in ('/api/messages/', '/api/groups/', '/api/channels/'):
            self.assertIn('WaysGramApi.put(account, "' + route, edit)
        self.assertNotIn('WaysGramApi.patch(', edit)
        self.assertIn('req.peer instanceof TLRPC.TL_inputPeerSelf', edit)
        helper = self.source('messenger/SendMessagesHelper.java')
        start = helper.index('public int editMessage(MessageObject messageObject, String message,')
        end = helper.index('public int editRichMessage(', start)
        self.assertIn('AlertsCreator.showSimpleAlert(fragment, detail)', helper[start:end])
        self.assertIn('processUpdateArray(updates.updates, null, null, false, updates.date)', helper[start:end])
        self.assertIn('processUpdateArray(updatesArr, null, null, false, updates.date)', helper)
        self.assertIn('if (updates.updates.isEmpty())', edit)

    def test_native_forward_and_private_delete_use_server(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        self.assertIn('request instanceof TLRPC.TL_messages_forwardMessages', transport)
        self.assertIn('WaysGramMessages.forward(', transport)
        self.assertIn('WaysGramApi.postIdempotent(account, "/api/forward"', messages)
        self.assertIn('req.id.size() > 20', messages)
        self.assertIn('req.id.size() != req.random_id.size()', messages)
        self.assertIn('WaysGramChats.serverGroupId(id)', messages)
        self.assertIn('req.drop_author', messages)
        self.assertIn('req.drop_media_captions', messages)
        self.assertIn('req.silent', messages)
        self.assertIn('TL_update.TL_updateNewChannelMessage', messages)
        self.assertIn('TL_update.TL_updateMessageID', messages)
        helper = self.source('messenger/SendMessagesHelper.java')
        self.assertIn('req.from_peer = getMessagesController().getInputPeer(msgObj.getDialogId())', helper)
        self.assertIn('WaysGramTransport.ENABLED ? 20 : 100', helper)
        self.assertIn('req.peer instanceof TLRPC.TL_inputPeerSelf', messages)
        mapper = self.source('tgnet/WaysGramMapper.java')
        self.assertIn('forwarded_from_date', mapper)
        self.assertIn('message.grouped_id = Long.parseLong', mapper)
        self.assertIn('req.revoke ? "?for=all" : "?for=me"', messages)
        self.assertIn('kind.equals("delete_for_me")', poller)
        self.assertIn('forwarded_from_telegram_id', self.source('tgnet/WaysGramMapper.java'))


    def test_single_sends_keep_silent_and_reject_unsupported_schedule(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        chats = self.source('tgnet/WaysGramChats.java')
        handle_start = transport.index('private static TLObject handle(')
        text_start = transport.index('} else if (request instanceof TLRPC.TL_messages_sendMessage) {', handle_start)
        media_start = transport.index('} else if (request instanceof TLRPC.TL_messages_sendMedia) {', text_start)
        album_start = transport.index('} else if (request instanceof TLRPC.TL_messages_sendMultiMedia) {', media_start)
        text = transport[text_start:media_start]
        media = transport[media_start:album_start]
        self.assertIn('WaysGramScheduled.send(account, send, selfId, expectedToken)', text)
        self.assertIn('if (send.schedule_repeat_period != 0)', text)
        self.assertIn('send.schedule_date != 0 || send.schedule_repeat_period != 0', media)
        for section in (text, media):
            self.assertIn('SCHEDULE_NOT_SUPPORTED', section)
            self.assertIn('send.silent', section)
        self.assertLess(media.index('SCHEDULE_NOT_SUPPORTED'), media.index('WaysGramMedia.uploadFor'))
        direct = transport[transport.index('private static TLObject sendTo('):transport.index('private static TLRPC.TL_error mapError')]
        self.assertIn('nextPts(account), silent, location, contact, entities, quote, card, identity, approvedFee)', direct)
        self.assertIn('body.put("silent", silent)', direct)
        self.assertGreater(direct.index('body.put("silent", silent)'), direct.index('body.put("location", location)'))
        group = chats[chats.index('public static TLObject send('):chats.index('// ----------------------------------------------------------------', chats.index('public static TLObject send('))]
        self.assertIn('boolean silent', group)
        self.assertIn('body.put("silent", silent)', group)
        album = self.source('tgnet/WaysGramMessages.java')
        self.assertIn('body.put("silent", req.silent)', album)

    def test_private_clear_history_is_bounded_and_events_are_synchronized(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        self.assertIn('request instanceof TLRPC.TL_messages_deleteHistory', transport)
        self.assertIn('WaysGramMessages.clearHistory(', transport)
        clear = messages[messages.index('public static TLObject clearHistory('):messages.index('public static TLObject delete(', messages.index('public static TLObject clearHistory('))]
        for value in ('TL_inputPeerUser', 'TL_inputPeerSelf', 'req.max_id <= 0',
                      'req.min_date != 0', 'req.max_date != 0', 'req.revoke',
                      '"/api/conversations/"', '"&max_id=" + req.max_id',
                      'TL_messages_affectedHistory', 'result.offset = 0'):
            self.assertIn(value, clear)
        self.assertIn('kind.equals("delete_for_all_sync")', poller)
        self.assertIn('kind.equals("delete_for_me")', poller)
        self.assertIn('u.messages.add(messageId)', poller)

    def test_native_contact_round_trip_and_scope_guards(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        media = self.source('tgnet/WaysGramMedia.java')
        self.assertIn('send.media instanceof TLRPC.TL_inputMediaContact', transport)
        self.assertIn('media.first_name', transport)
        self.assertIn('media.last_name', transport)
        self.assertIn('media.phone_number', transport)
        self.assertIn('media.vcard', transport)
        self.assertIn('CONTACT_NOT_SUPPORTED', transport)
        self.assertIn('body.put("contact", contact)', transport)
        chats = self.source('tgnet/WaysGramChats.java')
        self.assertIn('body.put("contact", contact)', chats)
        self.assertIn('location != null || contact != null', transport)
        self.assertIn('new TLRPC.TL_messageMediaContact()', media)
        for name in ('contact_name', 'contact_first_name', 'contact_last_name', 'contact_phone', 'contact_vcard'):
            self.assertIn(name, media)
        self.assertIn('media.user_id = 0', media)
        self.assertIn('message.flags |= TLObject.FLAG_9', media)

    def test_existing_reactions_map_to_history_and_updates(self):
        mapper = self.source('tgnet/WaysGramMapper.java')
        media = self.source('tgnet/WaysGramMedia.java')
        poller = self.source('tgnet/WaysGramPoller.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        for value in ('json.optString("reaction_summary", "")', 'json.optJSONArray("my_reactions")',
                      'TLRPC.TL_reactionEmoji', 'TLRPC.TL_reactionCount', 'result.chosen = true',
                      'result.chosen_order = i', 'message.flags |= TLObject.FLAG_20'):
            self.assertIn(value, mapper)
        self.assertIn('WaysGramMapper.applyExtras(message, json', media)
        self.assertEqual(poller.count('kind.equals("reaction")'), 4)
        for value in ('e.optLong("user_a")', 'e.optLong("user_b")',
                      'WaysGramMapper.peerUser(other)', 'fetchPrivate(account, other, messageId, selfId)',
                      'fetchGroup(account, groupId, messageId, selfId)',
                      'fetchChannel(account, serverId, messageId, selfId)',
                      'TL_update.TL_updateMessageReactions', 'new TLRPC.TL_messageReactions()',
                      'update.updateUnreadState = false', 'update.msg_id = message.id'):
            self.assertIn(value, poller)
        self.assertIn('"&before_id=" + ((long) id + 1)', messages)
        self.assertIn('"/messages?limit=1&before_id=" + ((long) serverId + 1)', messages)

    def test_reaction_write_replaces_set_and_restores_after_error(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        bridge = self.source('tgnet/WaysGramMessages.java')
        mapper = self.source('tgnet/WaysGramMapper.java')
        helper = self.source('messenger/SendMessagesHelper.java')
        for value in ('TL_messages_sendReaction', 'TL_messages_getMessagesReactions',
                      'WaysGramMessages.setReactions', 'WaysGramMessages.refreshReactions',
                      'newSingleThreadExecutor', 'reactionToken', 'TextUtils.equals(reactionToken'):
            self.assertIn(value, transport)
        for value in ('WaysGramChats.serverGroupId(id)', 'WaysGramChats.channelServer(req.peer.channel_id)',
                      'body.put("peer_id", peer.user_id)', 'body.put("reactions", selected)',
                      'WaysGramApi.request("PUT", path + "/v2", body, token, 30000)',
                      'REACTION_NOT_SUPPORTED', 'start += 100', 'WaysGramMapper.readReactions(response)'):
            self.assertIn(value, bridge)
        self.assertIn('json.optJSONArray("reactions")', mapper)
        start = helper.index('    public void sendReaction(')
        end = helper.index('    public void requestUrlAuth(', start)
        for value in ('TL_messages_getMessagesReactions', 'refresh.id.add(req.msg_id)',
                      'getMessagesController().processUpdates((TLRPC.Updates) state, false)',
                      'AlertsCreator.showSimpleAlert(parentFragment', 'callback.run()'):
            self.assertIn(value, helper[start:end])

    def test_uncompressed_image_documents_stay_documents(self):
        media = self.source('tgnet/WaysGramMedia.java')
        self.assertIn('!forceDocument && !"document".equals(kind)', media)
        self.assertIn('json.optString("media_kind", "")', media)
        self.assertIn('buildMedia(account, mediaId, mime, name, kind, metadata, false)', media)
        self.assertIn('input instanceof TLRPC.TL_inputMediaUploadedDocument', media)

    def test_native_recordings_and_album_bridges(self):
        transport = self.source('tgnet/WaysGramTransport.java')
        media = self.source('tgnet/WaysGramMedia.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        api = self.source('tgnet/WaysGramApi.java')
        for value in ('TL_messages_uploadMedia', 'TL_messages_sendMultiMedia', 'WaysGramMessages.sendAlbum'):
            self.assertIn(value, transport)
        for value in ('TL_documentAttributeAudio', 'TL_documentAttributeVideo', 'attr.round_message',
                      'attr.voice', 'audio.waveform', 'video.round_message', 'MediaMetadataRetriever',
                      'media_metadata', 'existingMediaId', 'removeParts(media.file.id)'):
            self.assertIn(value, media)
        self.assertIn('X-Media-Kind', api)
        self.assertIn('X-Media-Metadata', api)
        album = messages[messages.index('public static TLObject sendAlbum'):messages.index('// ---------------------------------------------------------------- editing')]
        for value in ('/api/messages/album', '/messages/album', 'postIdempotent', '"captions"',
                      'TL_updateMessageID', 'TL_updateNewMessage', 'TL_updateNewChannelMessage',
                      'clientGroupId', 'markDelivered', 'existingMediaId'):
            self.assertIn(value, album)


    def test_native_edit_can_remove_single_attachment(self):
        messages = self.source('tgnet/WaysGramMessages.java')
        edit = messages[messages.index('public static TLObject edit('):
                        messages.index('// ---------------------------------------------------------------- deleting')]
        self.assertIn('req.media instanceof TLRPC.TL_inputMediaEmpty', edit)
        self.assertIn('body.put("remove_media", true)', edit)
        self.assertIn('replacingMedia ? "/media/v2" : ""', edit)

    def test_big_reaction_animation_round_trip(self):
        messages = self.source('tgnet/WaysGramMessages.java')
        mapper = self.source('tgnet/WaysGramMapper.java')
        self.assertIn('body.put("big", req.big)', messages)
        self.assertIn('addRecentReactions(reactions, json.optJSONArray("recent_reactions"))', mapper)
        self.assertIn('peerReaction.big = item.optBoolean("big", false)', mapper)
        self.assertIn('peerReaction.unread = item.optBoolean("unread", false)', mapper)
        self.assertIn('reactions.flags |= TLObject.FLAG_1', mapper)

    def test_private_chat_forward_uses_atomic_message_api(self):
        chat = self.source('messenger/waysgram/WaysGramChatFragment.java')
        start = chat.index('private void forwardMessage(')
        end = chat.index('private void editMessage(', start)
        forward = chat[start:end]
        for marker in ('payload.put("source_scope", "dm")',
                       'payload.put("source_peer_id", peerId)',
                       'payload.put("target_scope", "dm")',
                       'payload.put("target_peer_id", recipientId)',
                       'payload.put("message_ids", messageIds)',
                       'apiClient.post("/api/forward", payload, idempotencyKey',
                       'pendingForwardIdempotencyKey(keyScope)',
                       'clearPendingForwardIdempotencyKey(keyScope)'):
            self.assertIn(marker, forward)
        self.assertNotIn('/api/messages/" + messageId + "/forward', forward)
        for marker in ('import android.content.SharedPreferences;',
                       'forwardRetryPreferences()', 'preferences.getString(keyScope, null)',
                       'preferences.edit().putString(keyScope, key).putLong(keyScope + "_created", now).apply()',
                       'now - createdAt > 7L * 24 * 60 * 60 * 1000',
                       'preferences.edit().remove(keyScope).remove(keyScope + "_created").apply()'):
            self.assertIn(marker, chat)

    def test_media_spoilers_and_custom_video_covers_round_trip(self):
        media = self.source('tgnet/WaysGramMedia.java')
        messages = self.source('tgnet/WaysGramMessages.java')
        transport = self.source('tgnet/WaysGramTransport.java')
        self.assertIn('info.put("spoiler", media.spoiler)', media)
        self.assertIn('info.put("video_cover_media_id", coverMediaId)', media)
        self.assertIn('media.spoiler = info.optBoolean("spoiler", false)', media)
        self.assertIn('media.video_cover = videoCoverPhoto', media)
        self.assertIn('media.flags |= TLObject.FLAG_9', media)
        self.assertIn('videoCoverThumbnail(account, coverMediaId, mediaId)', media)
        self.assertIn('if (customThumb != null)', media)
        self.assertIn('catch (WaysGramApi.ApiException coverError)', media)
        self.assertNotIn('VIDEO_COVER_INVALID', media)
        self.assertIn('video_cover_media_id', media)
        self.assertIn('metadataForInput(req.media)', messages)
        self.assertIn('body.put("media_metadata"', messages)
        self.assertNotIn('requireVisibleMedia', messages)
        self.assertNotIn('requireVisibleMedia', transport)
        album = messages[messages.index('public static TLObject sendAlbum'):
                         messages.index('// ---------------------------------------------------------------- editing')]
        self.assertNotIn('item.media.spoiler', album)


if __name__ == '__main__':
    unittest.main()
