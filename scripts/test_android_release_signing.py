#!/usr/bin/env python3
"""Check that release signing credentials stay outside the Android source archive."""
import io
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "WaysGram-Android/"

class AndroidReleaseSigningChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = b"".join((ROOT / f"WaysGram-Android.zip.part{i}").read_bytes() for i in range(1, 6))
        cls.archive = zipfile.ZipFile(io.BytesIO(data))

    @classmethod
    def tearDownClass(cls):
        cls.archive.close()

    def source(self, name):
        return self.archive.read(BASE + name).decode("utf-8")

    def test_release_signing_credentials_are_not_in_the_source_archive(self):
        self.assertNotIn(BASE + "TMessagesProj/config/release.keystore", self.archive.namelist())
        self.assertNotRegex(self.source("gradle.properties"), r"(?m)^RELEASE_(STORE_PASSWORD|KEY_ALIAS|KEY_PASSWORD)\s*=")
        for app in ("App", "AppStandalone", "AppHuawei", "AppHockeyApp"):
            gradle = self.source(f"TMessagesProj_{app}/build.gradle")
            self.assertIn('environmentVariable("WAYSGRAM_RELEASE_KEYSTORE")', gradle)
            self.assertNotIn('config/release.keystore', gradle)

    def test_the_release_manifest_keeps_quiet_permissions_out(self):
        manifest = self.source("TMessagesProj/src/main/AndroidManifest.xml")
        # Установка APK из чата — главный флаг «дроппера» для Play Protect.
        self.assertNotIn('android.permission.REQUEST_INSTALL_PACKAGES" />', manifest)
        self.assertIn('android:allowBackup="false"', manifest)
        self.assertNotIn('android:allowBackup="true"', manifest)
        # Cleartext остаётся: он нужен встроенному браузеру для http:// ссылок.
        self.assertIn('android:usesCleartextTraffic="true"', manifest)

    def test_the_build_refuses_an_apk_signed_with_another_key(self):
        workflow = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")
        self.assertIn("WAYSGRAM_RELEASE_CERT_SHA256", workflow)
        self.assertIn("APK is not signed with the configured WaysGram release certificate", workflow)


if __name__ == "__main__":
    unittest.main()
