"""Check that the Android build uses the corrected sticker-link error handler."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from prepare_android_dev_build import overlay_sticker_link_error_handler


class StickerLinkFallbackTest(unittest.TestCase):
    def test_build_uses_error_handler_with_external_link_fallback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "TMessagesProj/src/main/java/org/telegram/ui/Components/StickersAlert.java"
            target.parent.mkdir(parents=True)
            target.write_text("archive version")
            overlay_sticker_link_error_handler(root)
            java = target.read_text()
        self.assertIn('showStickerSetLoadError(error);', java)
        self.assertIn('"STICKERSET_INVALID".equals(error.text)', java)
        self.assertIn('R.string.ErrorOccurred', java)
        self.assertIn('"https://t.me/addstickers/" + shortName', java)
        self.assertIn('view.setSelector(browser)', java)
