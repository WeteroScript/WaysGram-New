package org.telegram.messenger.waysgram;

import android.content.Context;
import android.content.Intent;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Rect;
import android.media.MediaMetadataRetriever;
import android.net.Uri;
import android.os.Build;

import androidx.core.content.FileProvider;

import org.telegram.messenger.ApplicationLoader;
import org.telegram.tgnet.TLRPC;
import org.telegram.tgnet.WaysGramApi;
import org.telegram.ui.Components.RLottieNative;

import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** System notification text cannot carry Telegram's animated spans. Attach a static preview. */
public final class WaysGramNotificationEmoji {
    private static final int SIZE = 72;
    private static final int MAX_EMOJIS = 6;
    private static final int MAX_FILES = 160;
    private static final String DIRECTORY = "waysgram-notification-emoji";
    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();
    private static final LinkedHashMap<String, Long> REQUESTS = new LinkedHashMap<>();
    private static final LinkedHashMap<String, List<Runnable>> IN_FLIGHT = new LinkedHashMap<>();

    private WaysGramNotificationEmoji() {}

    public static List<Long> fromMessage(TLRPC.Message message) {
        List<Long> ids = new ArrayList<>();
        if (message == null || message.entities == null) return ids;
        for (TLRPC.MessageEntity entity : message.entities) {
            if (entity instanceof TLRPC.TL_messageEntityCustomEmoji) {
                long id = ((TLRPC.TL_messageEntityCustomEmoji) entity).document_id;
                if (id > 0) ids.add(id);
                if (ids.size() == MAX_EMOJIS) break;
            }
        }
        return ids;
    }

    static List<Long> fromPush(String value) {
        List<Long> ids = new ArrayList<>();
        if (value == null || value.length() > MAX_EMOJIS * 20) return ids;
        for (String part : value.split(",")) {
            try {
                long id = Long.parseLong(part);
                if (id > 0) ids.add(id);
            } catch (NumberFormatException ignored) {
                // Older or malformed push payloads still show their text.
            }
            if (ids.size() == MAX_EMOJIS) break;
        }
        return ids;
    }

    private static File directory(Context context) {
        return new File(context.getCacheDir(), DIRECTORY);
    }

    private static File previewFile(Context context, List<Long> ids) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256")
                    .digest(ids.toString().getBytes(StandardCharsets.UTF_8));
            StringBuilder name = new StringBuilder("preview-");
            for (byte value : digest) {
                name.append(Character.forDigit((value >>> 4) & 15, 16));
                name.append(Character.forDigit(value & 15, 16));
            }
            return new File(directory(context), name.append(".png").toString());
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    public static Uri cached(Context context, List<Long> ids) {
        if (Build.VERSION.SDK_INT < 28 || ids.isEmpty()) return null;
        File file = previewFile(context, ids);
        if (!file.isFile()) return null;
        try {
            Uri uri = FileProvider.getUriForFile(context, ApplicationLoader.getApplicationId() + ".provider", file);
            context.grantUriPermission("com.android.systemui", uri, Intent.FLAG_GRANT_READ_URI_PERMISSION);
            return uri;
        } catch (RuntimeException e) {
            return null;
        }
    }

    public static synchronized void prepare(Context context, int account, List<Long> ids, Runnable onReady) {
        if (Build.VERSION.SDK_INT < 28 || ids.isEmpty() || account < 0 ||
                !org.telegram.tgnet.WaysGramTransport.ENABLED) return;
        File preview = previewFile(context, ids);
        if (preview.isFile()) {
            onReady.run();
            return;
        }
        String key = account + ":" + preview.getName();
        List<Runnable> waiting = IN_FLIGHT.get(key);
        if (waiting != null) {
            if (waiting.size() < 12) waiting.add(onReady);
            return;
        }
        if (IN_FLIGHT.size() >= 12) return;
        long now = android.os.SystemClock.elapsedRealtime();
        Long requested = REQUESTS.get(key);
        if (requested != null && now - requested < 60_000) return;
        if (REQUESTS.size() >= 128) REQUESTS.remove(REQUESTS.keySet().iterator().next());
        REQUESTS.put(key, now);
        List<Runnable> callbacks = new ArrayList<>();
        callbacks.add(onReady);
        IN_FLIGHT.put(key, callbacks);
        EXECUTOR.execute(() -> {
            boolean rendered;
            try {
                rendered = render(context, account, ids, preview);
            } finally {
                synchronized (WaysGramNotificationEmoji.class) {
                    IN_FLIGHT.remove(key);
                }
            }
            if (rendered) {
                for (Runnable callback : callbacks) callback.run();
            }
        });
    }

    private static boolean render(Context context, int account, List<Long> ids, File preview) {
        File dir = directory(context);
        if (!dir.isDirectory() && !dir.mkdirs()) return false;
        Bitmap strip = Bitmap.createBitmap(SIZE * ids.size(), SIZE, Bitmap.Config.ARGB_8888);
        try {
            Canvas canvas = new Canvas(strip);
            Paint paint = new Paint(Paint.FILTER_BITMAP_FLAG);
            int position = 0;
            for (long id : ids) {
                Bitmap emoji = loadEmoji(account, dir, id);
                if (emoji == null) continue;
                canvas.drawBitmap(emoji, null, new Rect(position, 0, position + SIZE, SIZE), paint);
                emoji.recycle();
                position += SIZE;
            }
            if (position == 0) return false;
            Bitmap cropped = Bitmap.createBitmap(strip, 0, 0, position, SIZE);
            try {
                if (!writePng(cropped, preview)) return false;
            } finally {
                if (cropped != strip) cropped.recycle();
            }
            File[] files = dir.listFiles((file, name) -> name.endsWith(".png"));
            if (files != null && files.length > MAX_FILES) {
                Arrays.sort(files, Comparator.comparingLong(File::lastModified));
                for (int i = 0; i < files.length - MAX_FILES; i++) files[i].delete();
            }
            return true;
        } catch (RuntimeException e) {
            return false;
        } finally {
            strip.recycle();
        }
    }

    private static Bitmap loadEmoji(int account, File dir, long id) {
        File png = new File(dir, "emoji-" + id + ".png");
        if (png.isFile()) return BitmapFactory.decodeFile(png.getPath());
        File source = null;
        try {
            byte[] bytes = WaysGramApi.download(account, "/api/telegram/custom-emoji/" + id + "/media",
                    1500, 1800, 2 * 1024 * 1024);
            Bitmap emoji;
            if (bytes.length > 2 && bytes[0] == 0x1f && (bytes[1] & 0xff) == 0x8b) {
                source = File.createTempFile("emoji-", ".tgs", dir);
                try (FileOutputStream stream = new FileOutputStream(source)) {
                    stream.write(bytes);
                }
                RLottieNative animation = RLottieNative.createFromFile(source.getPath());
                if (animation == null) return null;
                try {
                    emoji = Bitmap.createBitmap(SIZE, SIZE, Bitmap.Config.ARGB_8888);
                    if (animation.getFrame(animation.getFrameCount() / 3, emoji, true) < 0) {
                        emoji.recycle();
                        return null;
                    }
                } finally {
                    animation.recycle();
                }
            } else if (bytes.length > 4 && bytes[0] == 0x1a && (bytes[1] & 0xff) == 0x45) {
                source = File.createTempFile("emoji-", ".webm", dir);
                try (FileOutputStream stream = new FileOutputStream(source)) {
                    stream.write(bytes);
                }
                MediaMetadataRetriever video = new MediaMetadataRetriever();
                try {
                    video.setDataSource(source.getPath());
                    emoji = video.getScaledFrameAtTime(100_000, MediaMetadataRetriever.OPTION_CLOSEST, SIZE, SIZE);
                } finally {
                    video.release();
                }
            } else {
                BitmapFactory.Options options = new BitmapFactory.Options();
                options.inJustDecodeBounds = true;
                BitmapFactory.decodeByteArray(bytes, 0, bytes.length, options);
                if (options.outWidth < 1 || options.outHeight < 1 || options.outWidth > 4096 || options.outHeight > 4096) {
                    return null;
                }
                options.inJustDecodeBounds = false;
                options.inSampleSize = Math.max(1, Math.max(options.outWidth, options.outHeight) / SIZE);
                emoji = BitmapFactory.decodeByteArray(bytes, 0, bytes.length, options);
            }
            if (emoji != null) writePng(emoji, png);
            return emoji;
        } catch (Exception e) {
            return null;
        } finally {
            if (source != null) source.delete();
        }
    }

    private static boolean writePng(Bitmap image, File file) {
        File temp = null;
        try {
            temp = File.createTempFile("emoji-", ".tmp", file.getParentFile());
            try (FileOutputStream output = new FileOutputStream(temp)) {
                if (!image.compress(Bitmap.CompressFormat.PNG, 100, output)) return false;
            }
            return temp.renameTo(file);
        } catch (java.io.IOException e) {
            return false;
        } finally {
            if (temp != null) temp.delete();
        }
    }
}
