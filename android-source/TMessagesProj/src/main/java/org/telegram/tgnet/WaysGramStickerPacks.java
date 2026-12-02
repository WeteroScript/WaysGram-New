package org.telegram.tgnet;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONObject;
import org.telegram.messenger.ApplicationLoader;
import org.telegram.messenger.UserConfig;

import java.io.File;
import java.io.FileOutputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;

final class WaysGramStickerPacks {
    private static final String FILE_REFERENCE = "wg-pack:";
    private static final String PACK_NAME = "[A-Za-z0-9_]{1,64}";
    private static final String FILE_PATH = "[A-Za-z0-9_]{1,64}/[A-Za-z0-9_-]{1,128}";

    private WaysGramStickerPacks() {}

    private static SharedPreferences prefs(int account) {
        long userId = UserConfig.getInstance(account).getClientUserId();
        return ApplicationLoader.applicationContext.getSharedPreferences(
                "waysgram_sticker_packs_" + userId, Context.MODE_PRIVATE);
    }

    private static long stableId(String key) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(key.getBytes(StandardCharsets.UTF_8));
            return ByteBuffer.wrap(digest).getLong() & 0x0fffffffffffffffL | 0x6000000000000000L;
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static String name(int account, TLRPC.InputStickerSet input) throws WaysGramApi.ApiException {
        String name = input instanceof TLRPC.TL_inputStickerSetShortName
                ? input.short_name : input == null ? null : prefs(account).getString("set:" + input.id, null);
        if (name == null || !name.matches(PACK_NAME)) {
            throw new WaysGramApi.ApiException(404, "STICKERSET_INVALID");
        }
        return name.toLowerCase(Locale.ROOT);
    }

    static TLRPC.TL_messages_stickerSet load(int account, TLRPC.InputStickerSet input) throws WaysGramApi.ApiException {
        String name = name(account, input);
        JSONObject data = WaysGramApi.get(account, "/api/sticker-packs/" + name);
        JSONArray documents = data.optJSONArray("stickers");
        if (documents == null || documents.length() == 0) {
            throw new WaysGramApi.ApiException(404, "STICKERSET_INVALID");
        }
        TLRPC.TL_messages_stickerSet result = new TLRPC.TL_messages_stickerSet();
        TLRPC.TL_stickerSet set = new TLRPC.TL_stickerSet();
        set.id = stableId("set:" + name);
        set.access_hash = set.id;
        set.short_name = name;
        set.title = data.optString("title", name);
        set.emojis = data.optBoolean("custom_emoji");
        set.hash = data.toString().hashCode();
        set.installed_date = prefs(account).getInt("installed:" + name, 0);
        if (set.installed_date != 0) set.flags |= 1;
        result.set = set;
        TLRPC.TL_inputStickerSetShortName ref = new TLRPC.TL_inputStickerSetShortName();
        ref.short_name = name;
        Map<String, TLRPC.TL_stickerPack> packs = new LinkedHashMap<>();
        for (int i = 0; i < documents.length(); i++) {
            JSONObject item = documents.optJSONObject(i);
            if (item == null) continue;
            String file = name + "/" + item.optString("key");
            if (!file.matches(FILE_PATH)) continue;
            String emoji = item.optString("emoji", "");
            String format = item.optString("format");
            TLRPC.TL_document doc = new TLRPC.TL_document();
            doc.id = stableId("sticker:" + file);
            doc.access_hash = doc.id;
            doc.file_reference = (FILE_REFERENCE + file).getBytes(StandardCharsets.UTF_8);
            doc.dc_id = 2;
            doc.size = Math.max(0, item.optLong("size"));
            doc.mime_type = "tgs".equals(format) ? "application/x-tgsticker"
                    : "webm".equals(format) ? "video/webm" : "image/webp";
            int width = Math.max(1, item.optInt("width", 512));
            int height = Math.max(1, item.optInt("height", 512));
            TLRPC.TL_documentAttributeImageSize size = new TLRPC.TL_documentAttributeImageSize();
            size.w = width;
            size.h = height;
            doc.attributes.add(size);
            if ("webm".equals(format)) {
                TLRPC.TL_documentAttributeVideo video = new TLRPC.TL_documentAttributeVideo();
                video.w = width;
                video.h = height;
                video.nosound = true;
                doc.attributes.add(video);
            }
            if (set.emojis) {
                TLRPC.TL_documentAttributeCustomEmoji attribute = new TLRPC.TL_documentAttributeCustomEmoji();
                attribute.alt = emoji;
                attribute.stickerset = ref;
                attribute.free = true;
                doc.attributes.add(attribute);
            } else {
                TLRPC.TL_documentAttributeSticker attribute = new TLRPC.TL_documentAttributeSticker();
                attribute.alt = emoji;
                attribute.stickerset = ref;
                doc.attributes.add(attribute);
            }
            result.documents.add(doc);
            TLRPC.TL_stickerPack pack = packs.get(emoji);
            if (pack == null) {
                pack = new TLRPC.TL_stickerPack();
                pack.emoticon = emoji;
                packs.put(emoji, pack);
            }
            pack.documents.add(doc.id);
        }
        if (result.documents.isEmpty()) throw new WaysGramApi.ApiException(404, "STICKERSET_INVALID");
        result.packs.addAll(packs.values());
        set.count = result.documents.size();
        prefs(account).edit().putString("set:" + set.id, name).apply();
        return result;
    }

    static TLObject install(int account, TLRPC.InputStickerSet input, boolean installed) throws WaysGramApi.ApiException {
        String name = name(account, input);
        if (installed) {
            load(account, input);
            prefs(account).edit().putInt("installed:" + name, (int) (System.currentTimeMillis() / 1000)).apply();
            return new TLRPC.TL_messages_stickerSetInstallResultSuccess();
        }
        prefs(account).edit().remove("installed:" + name).apply();
        return new TLRPC.TL_boolTrue();
    }

    static TLObject installed(int account, boolean customEmoji) throws WaysGramApi.ApiException {
        TLRPC.TL_messages_allStickers result = new TLRPC.TL_messages_allStickers();
        for (String key : prefs(account).getAll().keySet()) {
            if (!key.startsWith("installed:")) continue;
            TLRPC.TL_inputStickerSetShortName input = new TLRPC.TL_inputStickerSetShortName();
            input.short_name = key.substring("installed:".length());
            try {
                TLRPC.StickerSet set = load(account, input).set;
                if (set.emojis == customEmoji) result.sets.add(set);
            } catch (WaysGramApi.ApiException e) {
                if (e.status != 404) throw e;
            }
        }
        return result;
    }

    private static String reference(long id, byte[] raw) throws WaysGramApi.ApiException {
        if (raw == null) return null;
        String ref = new String(raw, StandardCharsets.UTF_8);
        if (!ref.startsWith(FILE_REFERENCE)) return null;
        String path = ref.substring(FILE_REFERENCE.length());
        if (!path.matches(FILE_PATH) || id != stableId("sticker:" + path)) {
            throw new WaysGramApi.ApiException(400, "STICKER_INVALID");
        }
        return path;
    }

    static JSONObject prepareSend(int account, TLRPC.InputMedia media) throws WaysGramApi.ApiException {
        if (!(media instanceof TLRPC.TL_inputMediaDocument)) return null;
        TLRPC.InputDocument input = ((TLRPC.TL_inputMediaDocument) media).id;
        if (input == null) return null;
        String path = reference(input.id, input.file_reference);
        if (path == null) return null;
        return WaysGramApi.post(account, "/api/sticker-packs/" + path + "/media", new JSONObject());
    }

    static TLObject getFile(int account, TLRPC.TL_upload_getFile request) throws WaysGramApi.ApiException {
        if (!(request.location instanceof TLRPC.TL_inputDocumentFileLocation)) return null;
        TLRPC.TL_inputDocumentFileLocation location = (TLRPC.TL_inputDocumentFileLocation) request.location;
        String path = reference(location.id, location.file_reference);
        if (path == null) return null;
        if (request.offset < 0) {
            throw new WaysGramApi.ApiException(400, "STICKER_INVALID");
        }
        File dir = new File(ApplicationLoader.applicationContext.getCacheDir(), "waysgram_packs");
        File file = new File(dir, location.id + ".bin");
        try {
            if (!file.isFile()) {
                dir.mkdirs();
                byte[] bytes = WaysGramApi.download(account, "/api/sticker-packs/" + path);
                File temporary = File.createTempFile("sticker-", ".tmp", dir);
                try {
                    try (FileOutputStream stream = new FileOutputStream(temporary)) {
                        stream.write(bytes);
                    }
                    if (!temporary.renameTo(file) && !file.isFile()) {
                        throw new java.io.IOException("Sticker cache write failed");
                    }
                } finally {
                    temporary.delete();
                }
            }
            return WaysGramGifts.serveFile(file, request);
        } catch (java.io.IOException e) {
            throw new WaysGramApi.ApiException(502, "STICKERSET_UNAVAILABLE");
        }
    }
}
