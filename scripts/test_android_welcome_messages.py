#!/usr/bin/env python3
"""WaysGram hides the group and channel welcome editor."""
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TGNET = 'WaysGram-Android/TMessagesProj/src/main/java/org/telegram/tgnet/'


class WelcomeMessages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = b''.join((ROOT / f'WaysGram-Android.zip.part{i}').read_bytes() for i in range(1, 6))
        cls.archive = zipfile.ZipFile(io.BytesIO(data))
        cls.extras = cls.archive.read(TGNET + 'WaysGramExtras.java').decode('utf-8')
        cls.server = (ROOT / 'authbot' / 'messenger_api.py').read_text(encoding='utf-8')

    @classmethod
    def tearDownClass(cls):
        cls.archive.close()

    def test_existing_welcome_screen_gets_an_empty_result(self):
        self.assertIn('request instanceof TL_ephemeral.TL_getWelcomeMessages', self.extras)
        self.assertIn('return new TL_ephemeral.TL_welcomeMessages();', self.extras)
        self.assertNotIn('sendWelcomeMessage(', self.extras)

    def test_welcome_routes_and_setting_are_disabled(self):
        edit = self.archive.read(TGNET.replace('tgnet/', 'ui/') + 'ChatEditActivity.java').decode('utf-8')
        self.assertNotIn('/api/chats/{scope}/{chat_id}/welcome', self.server)
        self.assertIn('if (!org.telegram.tgnet.WaysGramTransport.ENABLED\n                    && ChatObject.canUserDoAdminAction(currentChat, ChatObject.ACTION_MANAGE_WELCOME))', edit)


if __name__ == '__main__':
    unittest.main()
