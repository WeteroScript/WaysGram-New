package org.telegram.tgnet;

import android.content.SharedPreferences;
import android.text.TextUtils;
import android.util.Base64;
import org.json.JSONArray;
import org.telegram.messenger.ApplicationLoader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.util.Arrays;

final class WaysGramEmojiPacks {
    private static final byte[] MEDIA_REFERENCE = {87, 71, 69, 77};

    private static void routeMedia(TLRPC.Document doc) {
        doc.file_reference = MEDIA_REFERENCE;
        doc.thumbs.clear();
        doc.video_thumbs.clear();
    }

    private static synchronized File media(int account, long id) throws WaysGramApi.ApiException {
        File dir = ApplicationLoader.applicationContext.getCacheDir();
        File file = new File(dir, "waysgram-custom-emoji-" + id);
        if (!file.isFile()) {
            byte[] data = WaysGramApi.download(account, "/api/telegram/custom-emoji/" + id + "/media");
            try {
                File temp = File.createTempFile("emoji-", ".part", dir);
                try {
                    try (FileOutputStream out = new FileOutputStream(temp)) {
                        out.write(data);
                    }
                    if (!temp.renameTo(file)) throw new IOException("rename failed");
                } finally {
                    if (temp.exists()) temp.delete();
                }
            } catch (IOException e) {
                throw new WaysGramApi.ApiException(500, "EMOJI_CACHE_ERROR");
            }
        }
        return file;
    }

    static TLObject handle(int account, long self, TLObject request) throws WaysGramApi.ApiException {
        if (request instanceof TLRPC.TL_upload_getFile) {
            TLRPC.TL_upload_getFile file = (TLRPC.TL_upload_getFile) request;
            if (file.location instanceof TLRPC.TL_inputDocumentFileLocation && Arrays.equals(file.location.file_reference, MEDIA_REFERENCE)) {
                return WaysGramGifts.serveFile(media(account, file.location.id), file);
            }
            return null;
        }
        if (request instanceof TLRPC.TL_messages_getCustomEmojiDocuments) {
            java.util.List<Long> ids = ((TLRPC.TL_messages_getCustomEmojiDocuments) request).document_id;
            Vector<TLRPC.Document> result = new Vector<>(TLRPC.Document::TLdeserialize);
            for (int i = 0; i < ids.size(); i += 100) {
                String query = TextUtils.join(",", ids.subList(i, Math.min(i + 100, ids.size())));
                JSONArray docs = WaysGramApi.get(account, "/api/telegram/custom-emoji?ids=" + query).optJSONArray("documents");
                for (int j = 0; docs != null && j < docs.length(); j++) {
                    SerializedData data = new SerializedData(Base64.decode(docs.optString(j), Base64.DEFAULT));
                    TLRPC.Document doc = TLRPC.Document.TLdeserialize(data, data.readInt32(true), true);
                    routeMedia(doc);
                    result.objects.add(doc);
                }
            }
            return result;
        }
        if (!(request instanceof TLRPC.TL_messages_getStickerSet || request instanceof TLRPC.TL_messages_installStickerSet
                || request instanceof TLRPC.TL_messages_uninstallStickerSet || request instanceof TLRPC.TL_messages_getEmojiStickers)) return null;
        SharedPreferences prefs = ApplicationLoader.applicationContext.getSharedPreferences("waysgram-emoji-packs-" + self, 0);
        if (request instanceof TLRPC.TL_messages_getEmojiStickers) {
            TLRPC.TL_messages_allStickers result = new TLRPC.TL_messages_allStickers();
            for (String key : prefs.getAll().keySet()) {
                if (!key.startsWith("installed:")) continue;
                SerializedData data = new SerializedData(Base64.decode(prefs.getString(key, ""), Base64.DEFAULT));
                result.sets.add(TLRPC.StickerSet.TLdeserialize(data, data.readInt32(true), true));
            }
            return result;
        }
        TLRPC.InputStickerSet input;
        if (request instanceof TLRPC.TL_messages_getStickerSet) input = ((TLRPC.TL_messages_getStickerSet) request).stickerset;
        else if (request instanceof TLRPC.TL_messages_installStickerSet) input = ((TLRPC.TL_messages_installStickerSet) request).stickerset;
        else input = ((TLRPC.TL_messages_uninstallStickerSet) request).stickerset;
        if (input == null || input instanceof TLRPC.TL_inputStickerSetShortName
                && ((TLRPC.TL_inputStickerSetShortName) input).waysGramStickerLink) return null;
        String name = input.short_name;
        if (TextUtils.isEmpty(name)) name = prefs.getString("name:" + input.id, "");
        if (TextUtils.isEmpty(name) || !name.matches("[A-Za-z0-9_]{1,64}")) return null;
        name = name.toLowerCase(java.util.Locale.ROOT);
        if (request instanceof TLRPC.TL_messages_uninstallStickerSet) {
            if (!prefs.contains("installed:" + name)) return null;
            prefs.edit().remove("installed:" + name).apply();
            return new TLRPC.TL_boolTrue();
        }
        byte[] response;
        try {
            response = WaysGramApi.download(account, "/api/telegram/emoji-packs/" + name);
        } catch (WaysGramApi.ApiException error) {
            // A t.me/addstickers short name uses the same TL request as an emoji pack.
            if (error.status == 404) return null;
            throw error;
        }
        SerializedData data = new SerializedData(response);
        TLRPC.TL_messages_stickerSet pack = TLRPC.messages_StickerSet.TLdeserialize(data, data.readInt32(true), true);
        SharedPreferences.Editor editor = prefs.edit().putString("name:" + pack.set.id, name);
        if (request instanceof TLRPC.TL_messages_installStickerSet) {
            SerializedData metadata = new SerializedData(pack.set.getObjectSize());
            pack.set.serializeToStream(metadata);
            editor.putString("installed:" + name, Base64.encodeToString(metadata.toByteArray(), Base64.NO_WRAP)).apply();
            return new TLRPC.TL_messages_stickerSetInstallResultSuccess();
        }
        for (TLRPC.Document doc : pack.documents) routeMedia(doc);
        editor.apply();
        return pack;
    }
}
