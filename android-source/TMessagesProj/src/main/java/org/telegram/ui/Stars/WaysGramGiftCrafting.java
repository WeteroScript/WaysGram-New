package org.telegram.ui.Stars;

import android.content.Context;
import android.content.SharedPreferences;
import android.text.TextUtils;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.telegram.messenger.AndroidUtilities;
import org.telegram.messenger.LocaleController;
import org.telegram.messenger.R;
import org.telegram.messenger.UserConfig;
import org.telegram.messenger.Utilities;
import org.telegram.messenger.waysgram.WaysGramGiftAttributes;
import org.telegram.messenger.waysgram.WaysGramGiftDocuments;
import org.telegram.messenger.waysgram.WaysGramProfileGiftsController;
import org.telegram.tgnet.TLRPC;
import org.telegram.tgnet.WaysGramApi;
import org.telegram.tgnet.tl.TL_stars;
import org.telegram.ui.ActionBar.AlertDialog;
import org.telegram.ui.ActionBar.Theme;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.UUID;
import java.util.function.BooleanSupplier;

/** Connects Telegram Android's native craft sheet to the WaysGram gift inventory. */
final class WaysGramGiftCrafting {
    private static final String PENDING = "request";
    private final Context context;
    private final int account;
    private final Theme.ResourcesProvider resources;
    private final String anchor;
    private final String token;
    private final BooleanSupplier active;
    private final SharedPreferences preferences;
    private final LinkedHashMap<String, JSONObject> ingredients = new LinkedHashMap<>();
    private JSONObject catalog;
    private JSONObject request;
    private boolean busy;

    WaysGramGiftCrafting(Context context, int account, Theme.ResourcesProvider resources,
                         String anchor, BooleanSupplier active) {
        this.context = context;
        this.account = account;
        this.resources = resources;
        this.anchor = anchor;
        this.active = active;
        token = WaysGramApi.getToken(account);
        preferences = context.getSharedPreferences("waysgram_craft_" + UserConfig.getInstance(account).getClientUserId(),
                Context.MODE_PRIVATE);
        String saved = preferences.getString(PENDING, null);
        if (saved != null) {
            try {
                request = new JSONObject(saved);
            } catch (JSONException ignored) {
                preferences.edit().remove(PENDING).apply();
            }
        }
    }

    void load(Runnable loaded, Runnable onError) {
        JSONObject snapshot = request == null ? null : request.optJSONObject("catalog");
        if (snapshot != null) {
            readCatalog(snapshot);
            loaded.run();
            return;
        }
        fetch("GET", path(anchor), null, null, result -> {
            readCatalog(result);
            loaded.run();
        }, error -> {
            onError.run();
            showError(error);
        });
    }

    private void readCatalog(JSONObject response) {
        catalog = response;
        ingredients.clear();
        JSONArray gifts = response.optJSONArray("gifts");
        for (int i = 0; gifts != null && i < gifts.length(); i++) {
            JSONObject gift = gifts.optJSONObject(i);
            if (gift != null) ingredients.put(gift.optString("serial_number"), gift);
        }
    }

    int[][] inheritanceRates() {
        JSONArray rates = catalog.optJSONArray("attribute_permilles");
        if (rates == null || rates.length() != 4) return new int[][]{{0}, {0, 0}, {0, 0, 0}, {0, 0, 0, 0}};
        int[][] result = new int[4][];
        for (int i = 0; i < result.length; i++) {
            JSONArray row = rates.optJSONArray(i);
            result[i] = new int[i + 1];
            for (int j = 0; row != null && j < result[i].length; j++) result[i][j] = row.optInt(j);
        }
        return result;
    }

    ArrayList<TL_stars.SavedStarGift> owned() {
        JSONArray rows = new JSONArray();
        for (JSONObject gift : ingredients.values()) rows.put(gift);
        return WaysGramProfileGiftsController.toNativeGifts(rows, account);
    }

    ArrayList<TL_stars.SavedStarGift> initial() {
        ArrayList<TL_stars.SavedStarGift> result = new ArrayList<>();
        JSONArray pendingSerials = request == null || request.optJSONObject("body") == null
                ? null : request.optJSONObject("body").optJSONArray("serials");
        if (pendingSerials == null) {
            TL_stars.SavedStarGift first = nativeGift(ingredients.get(anchor));
            if (first != null) result.add(first);
        } else {
            for (int i = 0; i < pendingSerials.length(); i++) {
                TL_stars.SavedStarGift gift = nativeGift(ingredients.get(pendingSerials.optString(i)));
                if (gift != null) result.add(gift);
            }
        }
        return result;
    }

    void loadModels(String giftId, Utilities.Callback<ArrayList<TL_stars.StarGiftAttribute>> loaded) {
        WaysGramApi.NETWORK.execute(() -> {
            ArrayList<TL_stars.StarGiftAttribute> models = new ArrayList<>();
            JSONArray rows = catalog.optJSONArray("models");
            for (int i = 0; rows != null && i < rows.length() && isCurrent(); i++) {
                JSONObject row = rows.optJSONObject(i);
                if (row == null) continue;
                TLRPC.Document document = loadDocument(giftId, row.optLong("document_id"));
                if (document == null) continue;
                TL_stars.starGiftAttributeModel model = new TL_stars.starGiftAttributeModel();
                model.name = row.optString("name");
                model.document = document;
                model.crafted = true;
                switch (row.optString("rarity")) {
                    case "uncommon":
                        model.rarity = new TL_stars.TL_starGiftAttributeRarityUncommon();
                        break;
                    case "rare":
                        model.rarity = new TL_stars.TL_starGiftAttributeRarityRare();
                        break;
                    case "epic":
                        model.rarity = new TL_stars.TL_starGiftAttributeRarityEpic();
                        break;
                    case "legendary":
                        model.rarity = new TL_stars.TL_starGiftAttributeRarityLegendary();
                        break;
                    default:
                        TL_stars.TL_starGiftAttributeRarity rarity = new TL_stars.TL_starGiftAttributeRarity();
                        rarity.permille = row.optInt("permille");
                        model.rarity = rarity;
                }
                models.add(model);
            }
            AndroidUtilities.runOnUIThread(() -> {
                if (!active.getAsBoolean() || !isCurrent() || models.isEmpty()) return;
                HashSet<String> backdrops = new HashSet<>();
                HashSet<Long> patterns = new HashSet<>();
                for (TL_stars.SavedStarGift gift : owned()) {
                    for (TL_stars.StarGiftAttribute trait : gift.gift.attributes) {
                        if (trait instanceof TL_stars.starGiftAttributeBackdrop) {
                            if (backdrops.add(trait.name)) models.add(trait);
                        } else if (trait instanceof TL_stars.starGiftAttributePattern) {
                            TLRPC.Document document = ((TL_stars.starGiftAttributePattern) trait).document;
                            if (document != null && patterns.add(document.id)) models.add(trait);
                        }
                    }
                }
                loaded.run(models);
            });
        });
    }

    void prepareGift(TL_stars.StarGift gift, Utilities.Callback<TL_stars.StarGift> ready) {
        JSONObject row = ingredients.get(serial(gift));
        if (row == null) return;
        WaysGramApi.NETWORK.execute(() -> {
            warmTraits(row.optString("telegram_gift_id"), row.optJSONObject("attributes"));
            AndroidUtilities.runOnUIThread(() -> {
                if (!isCurrent()) return;
                TL_stars.SavedStarGift prepared = nativeGift(row);
                ready.run(prepared == null ? gift : prepared.gift);
            });
        });
    }

    void confirm(ArrayList<TL_stars.StarGift> gifts, Runnable start) {
        if (busy) return;
        if (request != null) {
            if (isCurrent() && sameIngredients(gifts, request.optJSONObject("body"))) {
                start.run();
            } else {
                builder().setMessage(text(R.string.WgCraftCheckResult))
                        .setPositiveButton(text(R.string.OK), null).show();
            }
            return;
        }
        JSONArray serials = new JSONArray();
        JSONArray snapshot = new JSONArray();
        for (TL_stars.StarGift gift : gifts) {
            String serial = serial(gift);
            JSONObject ingredient = ingredients.get(serial);
            if (ingredient == null) return;
            serials.put(serial);
            snapshot.put(ingredient);
        }
        String first = serials.optString(0);
        JSONObject body = new JSONObject();
        put(body, "serials", serials);
        fetch("POST", path(first) + "/preview", body, null, preview -> {
            String chance = LocaleController.formatString(R.string.GiftCraftProgressSuccessChance,
                    Math.min(100, (preview.optInt("chance_permille") + 5) / 10) + "%");
            builder().setTitle(text(R.string.GiftCraft)).setMessage(chance + "\n\n" + text(R.string.WgCraftConsumeWarning))
                    .setNegativeButton(text(R.string.Cancel), null)
                    .setPositiveButton(text(R.string.GiftCraft), (d, w) -> {
                        JSONObject local = new JSONObject();
                        put(local, "gifts", snapshot);
                        put(local, "attribute_permilles", catalog.optJSONArray("attribute_permilles"));
                        put(local, "models", catalog.optJSONArray("models"));
                        JSONObject pending = new JSONObject();
                        put(body, "revision", preview.optString("revision"));
                        put(pending, "body", body);
                        put(pending, "catalog", local);
                        put(pending, "serial", first);
                        put(pending, "key", UUID.randomUUID().toString());
                        if (!preferences.edit().putString(PENDING, pending.toString()).commit()) {
                            showError(null);
                            return;
                        }
                        request = pending;
                        start.run();
                    }).show();
        }, this::showError);
    }

    void submit(ArrayList<TL_stars.StarGift> gifts, Utilities.Callback<TL_stars.SavedStarGift> finished, Runnable failed) {
        if (request == null || !sameIngredients(gifts, request.optJSONObject("body"))) {
            failed.run();
            return;
        }
        String first = request.optString("serial");
        String key = request.optString("key");
        JSONObject body = request.optJSONObject("body");
        fetch("POST", path(first), body, key, response -> {
            String status = response.optString("status");
            if ("failed".equals(status)) {
                complete(gifts);
                finished.run(null);
                return;
            }
            if (!"crafted".equals(status)) {
                failed.run();
                showError(null);
                return;
            }
            JSONObject row = ingredients.get(first);
            if (row == null) {
                failed.run();
                return;
            }
            JSONObject attributes = new JSONObject();
            put(attributes, "crafted", true);
            put(attributes, "collectible_traits", response.optJSONObject("traits"));
            JSONObject result;
            try {
                result = new JSONObject(row.toString());
            } catch (JSONException e) {
                failed.run();
                return;
            }
            put(result, "attributes", attributes);
            put(result, "unique_num", response.optLong("unique_num"));
            put(result, "can_craft_at", 0);
            put(result, "craft_chance_permille", 0);
            WaysGramApi.NETWORK.execute(() -> {
                warmTraits(result.optString("telegram_gift_id"), attributes);
                AndroidUtilities.runOnUIThread(() -> {
                    if (!isCurrent()) return;
                    TL_stars.SavedStarGift gift = nativeGift(result);
                    if (gift == null) {
                        failed.run();
                        return;
                    }
                    complete(gifts);
                    finished.run(gift);
                });
            });
        }, error -> {
            if (error != null && error.status >= 400 && error.status < 500 && error.status != 401
                    && error.status != 408 && error.status != 429) clearPending();
            failed.run();
            showError(error);
        });
    }

    private void complete(ArrayList<TL_stars.StarGift> gifts) {
        for (TL_stars.StarGift gift : gifts) ingredients.remove(serial(gift));
        clearPending();
    }

    private void clearPending() {
        request = null;
        preferences.edit().remove(PENDING).apply();
    }

    private void warmTraits(String giftId, JSONObject attributes) {
        JSONObject traits = attributes == null ? null : attributes.optJSONObject("collectible_traits");
        if (traits == null) return;
        for (String kind : new String[]{"model", "pattern"}) {
            JSONObject trait = traits.optJSONObject(kind);
            if (trait != null) loadDocument(giftId, trait.optLong("document_id"));
        }
    }

    private TLRPC.Document loadDocument(String giftId, long documentId) {
        TLRPC.Document cached = WaysGramGiftAttributes.documentById(giftId, documentId);
        if (cached != null) return cached;
        if (documentId == 0 || !giftId.matches("[0-9]+") || !isCurrent()) return null;
        try {
            byte[] data = WaysGramApi.download(account, "/api/telegram/gifts/" + giftId + "/attributes/" + documentId);
            return WaysGramGiftDocuments.buildDocument(documentId, WaysGramGiftDocuments.storeSticker(documentId, data), "");
        } catch (WaysGramApi.ApiException ignored) {
            return null;
        }
    }

    private TL_stars.SavedStarGift nativeGift(JSONObject row) {
        if (row == null) return null;
        ArrayList<TL_stars.SavedStarGift> result = WaysGramProfileGiftsController.toNativeGifts(new JSONArray().put(row), account);
        return result.isEmpty() ? null : result.get(0);
    }

    private boolean sameIngredients(ArrayList<TL_stars.StarGift> gifts, JSONObject body) {
        JSONArray serials = body == null ? null : body.optJSONArray("serials");
        if (serials == null || serials.length() != gifts.size()) return false;
        for (int i = 0; i < gifts.size(); i++) {
            if (!serials.optString(i).equals(serial(gifts.get(i)))) return false;
        }
        return true;
    }

    private boolean isCurrent() {
        return !TextUtils.isEmpty(token) && TextUtils.equals(token, WaysGramApi.getToken(account));
    }

    private void fetch(String method, String path, JSONObject body, String key,
                       Utilities.Callback<JSONObject> result, Utilities.Callback<WaysGramApi.ApiException> failure) {
        if (busy) return;
        if (!isCurrent()) {
            failure.run(null);
            return;
        }
        busy = true;
        WaysGramApi.NETWORK.execute(() -> {
            JSONObject response = null;
            WaysGramApi.ApiException error = null;
            try {
                response = WaysGramApi.request(method, path, body, token, 30000, key);
            } catch (WaysGramApi.ApiException e) {
                error = e;
            }
            final JSONObject value = response;
            final WaysGramApi.ApiException problem = error;
            AndroidUtilities.runOnUIThread(() -> {
                busy = false;
                if (!active.getAsBoolean() || !isCurrent()) return;
                if (value == null) failure.run(problem);
                else result.run(value);
            });
        });
    }

    private void showError(WaysGramApi.ApiException error) {
        builder().setTitle(text(R.string.GiftCraft)).setMessage(error != null && !TextUtils.isEmpty(error.detail)
                        ? error.detail : text(R.string.WgCraftUnavailable))
                .setPositiveButton(text(R.string.OK), null).show();
    }

    private AlertDialog.Builder builder() {
        return new AlertDialog.Builder(context, resources);
    }

    private static String text(int stringId) {
        return LocaleController.getString(stringId);
    }

    private static String path(String serial) {
        return "/api/gifts/craft/" + serial;
    }

    private static String serial(TL_stars.StarGift gift) {
        String slug = gift.slug;
        return slug != null && slug.startsWith("waysgram://") ? slug.substring("waysgram://".length()) : "";
    }

    private static void put(JSONObject json, String key, Object value) {
        try {
            json.put(key, value);
        } catch (JSONException e) {
            throw new IllegalArgumentException(e);
        }
    }
}
