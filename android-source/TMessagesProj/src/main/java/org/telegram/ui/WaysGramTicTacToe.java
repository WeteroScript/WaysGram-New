package org.telegram.ui;

import android.content.Context;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.GridLayout;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.telegram.messenger.AndroidUtilities;
import org.telegram.messenger.LocaleController;
import org.telegram.messenger.MessageObject;
import org.telegram.messenger.R;
import org.telegram.messenger.UserConfig;
import org.telegram.messenger.waysgram.WaysGramGiftAttributes;
import org.telegram.messenger.waysgram.WaysGramProfileGiftsController;
import org.telegram.tgnet.TLRPC;
import org.telegram.tgnet.WaysGramApi;
import org.telegram.tgnet.WaysGramMapper;
import org.telegram.tgnet.tl.TL_stars;
import org.telegram.ui.ActionBar.AlertDialog;
import org.telegram.ui.ActionBar.Theme;
import org.telegram.ui.Components.LayoutHelper;
import org.telegram.ui.Gifts.GiftSheet;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.WeakHashMap;
import java.util.UUID;

final class WaysGramTicTacToe {
    private static final long POLL_INTERVAL = 3500;
    private final ChatActivity chat;
    private final int account;
    private final long me;
    private final String path;
    private final Runnable poll = this::pollGame;

    private final WeakHashMap<FrameLayout, String> boundCards = new WeakHashMap<>();
    private final LinkedHashMap<String, JSONObject> games = new LinkedHashMap<>(16, .75f, true);
    private GridLayout pickerCards;
    private JSONArray pickerItems;
    private int nextCard;
    private final WaysGramGiftAttributes.Listener giftListener = giftId -> {
        for (FrameLayout host : new ArrayList<>(boundCards.keySet())) {
            JSONObject state = games.get(boundCards.get(host));
            if (state == null || !host.isAttachedToWindow()) continue;
            for (String side : new String[]{"inviter_gift_card", "invitee_gift_card"}) {
                JSONObject gift = state.optJSONObject(side);
                if (gift != null && giftId.equals(gift.optString("telegram_gift_id"))) {
                    render(host, state);
                    break;
                }
            }
        }
        if (pickerCards != null && pickerItems != null) {
            for (int i = 0; i < pickerItems.length(); i++) {
                JSONObject gift = pickerItems.optJSONObject(i);
                if (gift != null && giftId.equals(gift.optString("telegram_gift_id"))) {
                    bindGift((GiftSheet.GiftCell) pickerCards.getChildAt(i), gift);
                }
            }
        }
    };
    private boolean running;
    private boolean polling;
    private boolean acting;
    private int generation;

    WaysGramTicTacToe(ChatActivity chat, int account, long peer) {
        this.chat = chat;
        this.account = account;
        me = UserConfig.getInstance(account).getClientUserId();
        path = "/api/minigames/tic-tac-toe/" + peer;
    }

    void resume() {
        if (running) return;
        running = true;
        WaysGramGiftAttributes.attach(chat.getParentActivity(), account);
        WaysGramGiftAttributes.addListener(giftListener);
        // The latest-game endpoint also restores the chat card for in-progress legacy games.
        polling = true;
        send("GET", path, null, false, response -> {
            JSONObject latest = response.optJSONObject("game");
            if (latest != null) display(latest);
        });
        AndroidUtilities.runOnUIThread(poll, 350);
    }

    void pause() {
        if (!running) return;
        running = false;
        WaysGramGiftAttributes.removeListener(giftListener);
        pickerCards = null;
        pickerItems = null;
        polling = false;
        acting = false;
        generation++;
        AndroidUtilities.cancelRunOnUIThread(poll);
    }

    void open() {
        if (!running || acting || chat.getParentActivity() == null) return;
        chat.showDialog(builder()
                .setTitle(string(R.string.WaysGramMiniGames))
                .setItems(new CharSequence[]{string(R.string.WaysGramTicTacToe)}, (dialog, index) ->
                        AndroidUtilities.runOnUIThread(() -> load()))
                .setNegativeButton(string(R.string.Cancel), null).create());
    }

    static String gameId(MessageObject message) {
        if (!(message.messageOwner.action instanceof TLRPC.TL_messageActionCustomAction)) return null;
        String action = message.messageOwner.action.message;
        return action != null && action.startsWith(WaysGramMapper.MINI_GAME_ACTION)
                ? action.substring(WaysGramMapper.MINI_GAME_ACTION.length()) : null;
    }

    void bind(FrameLayout host, String id) {
        boundCards.put(host, id);
        render(host, games.get(id));
    }

    private void pollGame() {
        if (!running) return;
        if (!acting && !polling) {
            ArrayList<String> visible = new ArrayList<>();
            for (FrameLayout host : new ArrayList<>(boundCards.keySet())) {
                String id = boundCards.get(host);
                JSONObject state = games.get(id);
                if (id != null && host.isAttachedToWindow() && (state == null || isCurrent(state))
                        && !visible.contains(id)) {
                    visible.add(id);
                }
            }
            if (!visible.isEmpty()) {
                nextCard %= visible.size();
                String id = visible.get(nextCard++);
                polling = true;
                send("GET", path + "/" + id, null, false, response -> {
                    JSONObject state = response.optJSONObject("game");
                    if (state != null) display(state);
                });
            }
        }
        AndroidUtilities.runOnUIThread(poll, POLL_INTERVAL);
    }

    private void load() {
        send("GET", path, null, true, response -> {
            JSONObject loaded = response.optJSONObject("game");
            if (loaded != null && isCurrent(loaded)) {
                display(loaded);
                int messageId = loaded.optInt("message_id");
                if (messageId > 0) chat.scrollToMessageId(messageId, 0, false, 0, true, 0);
            } else {
                chooseMode();
            }
        });
    }

    private void display(JSONObject loaded) {
        String id = loaded.optString("id");
        JSONObject previous = games.get(id);
        if (previous != null && loaded.optInt("version") <= previous.optInt("version")) return;
        games.put(id, loaded);
        if (games.size() > 64) games.remove(games.keySet().iterator().next());
        for (FrameLayout host : new ArrayList<>(boundCards.keySet())) {
            if (id.equals(boundCards.get(host))) render(host, loaded);
        }
    }

    private void render(FrameLayout host, JSONObject loaded) {
        host.removeAllViews();
        Context context = host.getContext();
        LinearLayout panel = new LinearLayout(context);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER_HORIZONTAL);
        int padding = AndroidUtilities.dp(16);
        panel.setPadding(padding, padding, padding, padding);
        panel.setBackground(Theme.createRoundRectDrawable(AndroidUtilities.dp(20), color(Theme.key_windowBackgroundWhite)));
        int width = Math.min(320, Math.max(220, (int) (AndroidUtilities.displaySize.x / AndroidUtilities.density) - 24));
        host.addView(panel, LayoutHelper.createFrame(width, LayoutHelper.WRAP_CONTENT, Gravity.CENTER_HORIZONTAL, 0, 4, 0, 4));
        panel.addView(label(context, R.string.WaysGramTicTacToe, 19, Theme.key_windowBackgroundWhiteBlackText, true),
                LayoutHelper.createLinear(LayoutHelper.MATCH_PARENT, LayoutHelper.WRAP_CONTENT));
        if (loaded == null) {
            panel.addView(label(context, R.string.Loading, 14, Theme.key_windowBackgroundWhiteGrayText, false));
            return;
        }
        boolean active = isCurrent(loaded);
        String status = loaded.optString("status");
        boolean pending = "pending".equals(status);
        boolean inviter = loaded.optLong("inviter") == me;
        boolean myTurn = active && !pending && loaded.optLong("turn") == me;
        int message = pending ? (inviter ? R.string.WaysGramGameWaiting : R.string.WaysGramGameInvite)
                : active ? (myTurn ? R.string.WaysGramGameYourTurn : R.string.WaysGramGameTheirTurn)
                : "draw".equals(status) ? R.string.WaysGramGameDraw
                : "won".equals(status) ? (loaded.optLong("winner") == me ? R.string.WaysGramGameWon : R.string.WaysGramGameLost)
                : R.string.WaysGramGameInvitationEnded;
        panel.addView(label(context, message, 14, Theme.key_windowBackgroundWhiteGrayText, false),
                LayoutHelper.createLinear(LayoutHelper.MATCH_PARENT, LayoutHelper.WRAP_CONTENT, 0, 6, 0, 10));

        if (!loaded.isNull("inviter_gift")) {
            LinearLayout stakeCards = new LinearLayout(context);
            stakeCards.setGravity(Gravity.CENTER);
            panel.addView(stakeCards, LayoutHelper.createLinear(LayoutHelper.MATCH_PARENT, LayoutHelper.WRAP_CONTENT, 0, 0, 0, 8));
            renderStakes(stakeCards, loaded);
        } else if (pending) {
            panel.addView(label(context, R.string.WaysGramGameNoWager, 14, Theme.key_windowBackgroundWhiteGrayText, false));
        }

        if (!pending && (active || "draw".equals(status) || "won".equals(status))) {
            panel.addView(board(context, loaded, myTurn), LayoutHelper.createLinear(LayoutHelper.MATCH_PARENT, LayoutHelper.WRAP_CONTENT));
        }
        if (pending) {
            LinearLayout actions = new LinearLayout(context);
            actions.setGravity(Gravity.CENTER);
            panel.addView(actions, LayoutHelper.createLinear(LayoutHelper.MATCH_PARENT, 44, 0, 8, 0, 0));
            if (pending && !inviter) {
                addAction(actions, R.string.Accept, true, () -> action(loaded, "accept", -1));
            }
            addAction(actions, R.string.Cancel, false, () -> action(loaded, "cancel", -1));
        }
    }

    private void renderStakes(LinearLayout stakeCards, JSONObject loaded) {
        stakeCards.removeAllViews();
        for (String side : new String[]{"inviter", "invitee"}) {
            JSONObject gift = loaded.optJSONObject(side + "_gift_card");
            if (gift == null) {
                TextView fallback = label(stakeCards.getContext(), 0, 14, Theme.key_windowBackgroundWhiteGrayText, false);
                fallback.setText(stakeLabel(loaded, side));
                stakeCards.addView(fallback, LayoutHelper.createLinear(102, 106, 4, 0, 4, 0));
            } else {
                GiftSheet.GiftCell card = new GiftSheet.GiftCell(stakeCards.getContext(), account, chat.getResourceProvider());
                bindGift(card, gift);
                stakeCards.addView(card, LayoutHelper.createLinear(102, 106, 4, 0, 4, 0));
            }
        }
    }

    private void bindGift(GiftSheet.GiftCell card, JSONObject gift) {
        ArrayList<TL_stars.SavedStarGift> gifts = WaysGramProfileGiftsController.toNativeGifts(new JSONArray().put(gift), account);
        if (!gifts.isEmpty()) {
            card.setStarsGift(gifts.get(0), true, false);
            card.setContentDescription(gift.optString("title"));
        }
    }

    private TextView label(Context context, int textId, int size, int colorKey, boolean bold) {
        TextView view = new TextView(context);
        view.setTextSize(size);
        view.setTextColor(color(colorKey));
        if (textId != 0) view.setText(string(textId));
        if (bold) view.setTypeface(AndroidUtilities.bold());
        view.setGravity(Gravity.CENTER);
        return view;
    }

    private int color(int key) {
        return Theme.getColor(key, chat.getResourceProvider());
    }

    private void addAction(LinearLayout actions, int id, boolean primary, Runnable click) {
        TextView button = label(actions.getContext(), id, 15, primary ? Theme.key_featuredStickers_buttonText
                : Theme.key_windowBackgroundWhiteBlueText, true);
        button.setBackground(Theme.createRoundRectDrawable(AndroidUtilities.dp(12),
                color(primary ? Theme.key_featuredStickers_addButton : Theme.key_windowBackgroundGray)));
        button.setOnClickListener(v -> click.run());
        actions.addView(button, LayoutHelper.createLinear(0, LayoutHelper.MATCH_PARENT, 1f, 4, 0, 4, 0));
    }

    private GridLayout board(Context context, JSONObject state, boolean myTurn) {
        GridLayout grid = new GridLayout(context);
        grid.setColumnCount(3);
        String cells = state.optString("board", ".........");
        for (int i = 0; i < 9; i++) {
            final int cell = i;
            String mark = cells.substring(i, i + 1);
            TextView button = label(context, 0, 24, "O".equals(mark) ? Theme.key_windowBackgroundWhiteBlackText
                    : Theme.key_windowBackgroundWhiteBlueText, true);
            boolean empty = ".".equals(mark);
            button.setText(empty ? "" : mark);
            button.setContentDescription(LocaleController.formatString(R.string.WaysGramGameCell, i + 1, empty ? "" : mark));
            button.setBackground(Theme.createRoundRectDrawable(AndroidUtilities.dp(10), color(Theme.key_windowBackgroundGray)));
            if (myTurn && empty) button.setOnClickListener(view -> action(state, "move", cell));
            GridLayout.LayoutParams layout = new GridLayout.LayoutParams(GridLayout.spec(i / 3), GridLayout.spec(i % 3, 1f));
            layout.width = 0;
            layout.height = AndroidUtilities.dp(44);
            layout.setMargins(AndroidUtilities.dp(3), AndroidUtilities.dp(3), AndroidUtilities.dp(3), AndroidUtilities.dp(3));
            layout.setGravity(Gravity.FILL);
            grid.addView(button, layout);
        }
        return grid;
    }

    private void chooseMode() {
        if (!running || chat.getParentActivity() == null) return;
        chat.showDialog(builder().setTitle(string(R.string.WaysGramTicTacToe))
                .setItems(new CharSequence[]{string(R.string.WaysGramGameNoWager), string(R.string.WaysGramGameWithWager)},
                        (dialog, index) -> AndroidUtilities.runOnUIThread(() -> {
                            if (index == 0) invite(null, null);
                            else send("GET", path + "/stakes", null, true, stakes -> pick(stakes, null));
                        }))
                .setNegativeButton(string(R.string.Cancel), null).create());
    }

    private void pick(JSONObject stakes, String mine) {
        if (!running || chat.getParentActivity() == null) return;
        JSONArray list = stakes.optJSONArray(mine == null ? "mine" : "opponent");
        if (list == null || list.length() == 0) {
            message(string(R.string.WaysGramGameNoEligibleGifts));
            return;
        }
        Context context = chat.getParentActivity();
        ScrollView scroll = new ScrollView(context);
        GridLayout grid = new GridLayout(context);
        grid.setColumnCount(2);
        int padding = AndroidUtilities.dp(12);
        grid.setPadding(padding, padding, padding, padding);
        scroll.addView(grid, new ScrollView.LayoutParams(LayoutHelper.MATCH_PARENT, LayoutHelper.WRAP_CONTENT));
        AlertDialog dialog = builder().setTitle(string(mine == null ? R.string.WaysGramGameChooseMine : R.string.WaysGramGameChooseOpponent))
                .setView(scroll).setNegativeButton(string(R.string.Cancel), null).create();
        for (int i = 0; i < list.length(); i++) {
            JSONObject gift = list.optJSONObject(i);
            GiftSheet.GiftCell card = new GiftSheet.GiftCell(context, account, chat.getResourceProvider());
            bindGift(card, gift);
            card.setOnClickListener(view -> {
                dialog.dismiss();
                String serial = gift.optString("serial_number");
                AndroidUtilities.runOnUIThread(() -> {
                    if (mine == null) pick(stakes, serial);
                    else invite(mine, serial);
                });
            });
            GridLayout.LayoutParams layout = new GridLayout.LayoutParams(GridLayout.spec(i / 2), GridLayout.spec(i % 2, 1f));
            layout.width = 0;
            layout.height = AndroidUtilities.dp(124);
            layout.setMargins(padding / 3, padding / 3, padding / 3, padding / 3);
            layout.setGravity(Gravity.FILL);
            grid.addView(card, layout);
        }
        pickerCards = grid;
        pickerItems = list;
        chat.showDialog(dialog, dismissed -> {
            if (pickerCards == grid) {
                pickerCards = null;
                pickerItems = null;
            }
        });
    }

    private void invite(String mine, String opponent) {
        JSONObject body = new JSONObject();
        put(body, "id", UUID.randomUUID().toString());
        if (mine != null) {
            put(body, "my_gift", mine);
            put(body, "opponent_gift", opponent);
        }
        send("POST", path, body, true, result -> {
            JSONObject created = result.optJSONObject("game");
            if (created != null) display(created);
        });
    }

    private void action(JSONObject state, String action, int cell) {
        JSONObject body = new JSONObject();
        put(body, "action", action);
        put(body, "version", state.optInt("version"));
        if (cell >= 0) put(body, "cell", cell);
        send("POST", path + "/" + state.optString("id"), body, true, result -> {
            JSONObject updated = result.optJSONObject("game");
            if (updated != null) display(updated);
        });
    }

    private interface Result {
        void receive(JSONObject response);
    }

    private void send(String method, String url, JSONObject body, boolean interactive, Result result) {
        if (!running || (interactive && acting)) return;
        String token = WaysGramApi.getToken(account);
        if (TextUtils.isEmpty(token)) {
            polling = false;
            return;
        }
        if (interactive) acting = true;
        int requestGeneration = generation;
        WaysGramApi.NETWORK.execute(() -> {
            JSONObject response = null;
            String error = null;
            try {
                response = WaysGramApi.request(method, url, body, token, 10000);
            } catch (WaysGramApi.ApiException e) {
                error = e.status >= 500 || e.status == 404 ? string(R.string.WaysGramGameUnavailable) : e.detail;
            }
            JSONObject value = response;
            String failure = error;
            AndroidUtilities.runOnUIThread(() -> {
                if (generation != requestGeneration || !running) return;
                if (interactive) acting = false;
                else polling = false;
                if (!TextUtils.equals(token, WaysGramApi.getToken(account))
                        || chat.getParentActivity() == null || !interactive && acting) return;
                if (value != null) result.receive(value);
                else if (interactive) message(failure);
            });
        });
    }

    private void message(String text) {
        chat.showDialog(builder().setTitle(string(R.string.WaysGramTicTacToe))
                .setMessage(text).setPositiveButton(string(R.string.OK), null).create());
    }

    private AlertDialog.Builder builder() {
        return new AlertDialog.Builder(chat.getParentActivity(), chat.getResourceProvider());
    }

    private static boolean isCurrent(JSONObject game) {
        String status = game.optString("status");
        return "pending".equals(status) || "active".equals(status);
    }

    private static String string(int id) {
        return LocaleController.getString(id);
    }

    private static void put(JSONObject json, String key, Object value) {
        try {
            json.put(key, value);
        } catch (JSONException e) {
            throw new IllegalArgumentException(e);
        }
    }

    private static String stakeLabel(JSONObject state, String role) {
        String label = state.optString(role + "_gift_title");
        String serial = state.optString(role + "_gift");
        return TextUtils.isEmpty(label) ? serial : label + " (" + serial + ")";
    }
}
