package org.telegram.ui;

import android.app.Dialog;
import android.content.Context;
import android.text.TextUtils;
import android.view.Gravity;
import android.widget.Button;
import android.widget.GridLayout;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.telegram.messenger.AndroidUtilities;
import org.telegram.messenger.LocaleController;
import org.telegram.messenger.R;
import org.telegram.messenger.UserConfig;
import org.telegram.tgnet.WaysGramApi;
import org.telegram.ui.ActionBar.AlertDialog;

import java.util.UUID;

final class WaysGramTicTacToe {
    private static final long POLL_INTERVAL = 3500;
    private final ChatActivity chat;
    private final int account;
    private final long me;
    private final String path;
    private final Runnable poll = this::pollGame;

    private Dialog gameDialog;
    private JSONObject game;
    private String seenGame = "";
    private int shownVersion = -1;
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
        AndroidUtilities.runOnUIThread(poll, 350);
    }

    void pause() {
        running = false;
        polling = false;
        acting = false;
        generation++;
        AndroidUtilities.cancelRunOnUIThread(poll);
        dismissGame();
        shownVersion = -1;
    }

    void open() {
        if (!running || acting || chat.getParentActivity() == null) return;
        chat.showDialog(builder()
                .setTitle(string(R.string.WaysGramMiniGames))
                .setItems(new CharSequence[]{string(R.string.WaysGramTicTacToe)}, (dialog, index) ->
                        AndroidUtilities.runOnUIThread(() -> load(true)))
                .setNegativeButton(string(R.string.Cancel), null).create());
    }

    private void pollGame() {
        if (!running) return;
        if (!acting && !polling) load(false);
        AndroidUtilities.runOnUIThread(poll, POLL_INTERVAL);
    }

    private void load(boolean manual) {
        if (!running || acting) return;
        if (!manual) polling = true;
        send("GET", path, null, manual, response -> {
            JSONObject loaded = response.optJSONObject("game");
            if (loaded != null && isCurrent(loaded)) {
                if (manual) shownVersion = -1;
                display(loaded);
            } else if (manual) {
                chooseMode();
            } else if (loaded != null) {
                display(loaded);
            }
        });
    }

    private void display(JSONObject loaded) {
        String id = loaded.optString("id");
        int version = loaded.optInt("version");
        if (game != null && id.equals(game.optString("id")) && version < game.optInt("version")) return;
        game = loaded;
        boolean active = isCurrent(loaded);
        if (!active && !id.equals(seenGame)) return;
        if (id.equals(seenGame) && shownVersion == version) return;
        if (chat.getVisibleDialog() != null && chat.getVisibleDialog() != gameDialog) return;
        dismissGame();
        AlertDialog.Builder builder = builder().setTitle(string(R.string.WaysGramTicTacToe));
        String status = loaded.optString("status");
        if ("pending".equals(status)) {
            boolean inviter = loaded.optLong("inviter") == me;
            String message = string(inviter ? R.string.WaysGramGameWaiting : R.string.WaysGramGameInvite);
            if (!loaded.isNull("inviter_gift")) {
                message += "\n\n" + LocaleController.formatString(R.string.WaysGramGameStakes,
                        stakeLabel(loaded, "inviter"), stakeLabel(loaded, "invitee"));
            } else {
                message += "\n\n" + string(R.string.WaysGramGameNoWager);
            }
            builder.setMessage(message).setNegativeButton(string(R.string.Cancel),
                    (dialog, which) -> action(loaded, "cancel", -1));
            if (!inviter) {
                builder.setPositiveButton(string(R.string.Accept), (dialog, which) -> action(loaded, "accept", -1));
            }
        } else if (active) {
            boolean myTurn = loaded.optLong("turn") == me;
            builder.setMessage(string(myTurn ? R.string.WaysGramGameYourTurn : R.string.WaysGramGameTheirTurn))
                    .setView(board(loaded, myTurn))
                    .setNegativeButton(string(R.string.Close), null);
        } else {
            int message = R.string.WaysGramGameInvitationEnded;
            if ("draw".equals(status)) message = R.string.WaysGramGameDraw;
            if ("won".equals(status)) {
                message = loaded.optLong("winner") == me ? R.string.WaysGramGameWon : R.string.WaysGramGameLost;
            }
            builder.setMessage(string(message)).setView(board(loaded, false)).setPositiveButton(string(R.string.OK), null);
        }
        if (chat.showDialog(builder.create(), dialog -> {
            if (dialog == gameDialog) gameDialog = null;
        }) instanceof AlertDialog) {
            gameDialog = chat.getVisibleDialog();
            seenGame = id;
            shownVersion = version;
        }
    }

    private GridLayout board(JSONObject state, boolean myTurn) {
        Context context = chat.getParentActivity();
        GridLayout grid = new GridLayout(context);
        grid.setColumnCount(3);
        int padding = AndroidUtilities.dp(16);
        grid.setPadding(padding, 0, padding, 0);
        String cells = state.optString("board", ".........");
        for (int i = 0; i < 9; i++) {
            final int cell = i;
            String mark = cells.substring(i, i + 1);
            Button button = new Button(context);
            button.setText(".".equals(mark) ? "" : mark);
            button.setContentDescription(LocaleController.formatString(R.string.WaysGramGameCell, i + 1, mark));
            button.setEnabled(myTurn && ".".equals(mark));
            button.setOnClickListener(view -> action(state, "move", cell));
            GridLayout.LayoutParams layout = new GridLayout.LayoutParams(GridLayout.spec(i / 3), GridLayout.spec(i % 3, 1f));
            layout.width = 0;
            layout.height = AndroidUtilities.dp(56);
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
        CharSequence[] names = new CharSequence[list.length()];
        for (int i = 0; i < names.length; i++) names[i] = list.optJSONObject(i).optString("title");
        chat.showDialog(builder().setTitle(string(mine == null ? R.string.WaysGramGameChooseMine : R.string.WaysGramGameChooseOpponent))
                .setItems(names, (dialog, index) -> {
                    String serial = list.optJSONObject(index).optString("serial_number");
                    AndroidUtilities.runOnUIThread(() -> {
                        if (mine == null) pick(stakes, serial);
                        else invite(mine, serial);
                    });
                }).setNegativeButton(string(R.string.Cancel), null).create());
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

    private void dismissGame() {
        if (gameDialog != null) {
            gameDialog.dismiss();
            gameDialog = null;
        }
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
