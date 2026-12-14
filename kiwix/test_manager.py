"""Small tests of the pure security helpers in manager.py.

Run: python3 -m unittest kiwix/test_manager.py   (from the repository root)
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import manager  # noqa: E402


class SandboxTests(unittest.TestCase):
    def test_content_is_sandboxed(self):
        for path in (
            "/reader/content/wikipedia_da/A/Hund",
            "/reader/raw/wikipedia_da/content/A/Hund",
            "/reader/content/wikipedia_da/I/billede.png?x=1",
            "/reader//content/x/A/y",
            "/reader/%63ontent/x/A/y",
            "/reader/skin/../content/x/A/y",
            "/reader/viewer/../content/x/A/y",
            "/reader/skin/%2e%2e/content/x/A/y",
            "/reader/unknown",
        ):
            self.assertTrue(manager.needs_sandbox(path, "text/html"), path)

    def test_own_pages_are_not(self):
        for path in (
            "/reader/viewer", "/reader/viewer/", "/reader/viewer?x=1",
            "/reader/search?pattern=hund", "/reader/suggest?term=a",
            "/reader/skin/kiwix.css", "/reader/catalog/v2/entries?count=1",
        ):
            self.assertFalse(manager.needs_sandbox(path, "text/html"), path)

    def test_pdf_is_not(self):
        self.assertFalse(manager.needs_sandbox("/reader/content/x/A/b.pdf", "application/pdf"))
        self.assertFalse(manager.needs_sandbox("/reader/content/x/A/b.pdf", "Application/PDF; x=y"))
        self.assertTrue(manager.needs_sandbox("/reader/content/x/A/b", "application/pdf-not"))

    def test_policy_value(self):
        self.assertEqual(manager.SANDBOX_CSP, "sandbox allow-scripts allow-forms allow-popups")


class PostPolicyTests(unittest.TestCase):
    J = "application/json"

    def test_bookmark_from_sandbox(self):
        self.assertEqual(manager.post_policy("/api/bookmarks", "null", self.J), (0, None, "null"))
        self.assertEqual(manager.post_policy("/api/bookmarks", "null", self.J + "; charset=utf-8")[0], 0)

    def test_other_routes_refuse_null_origin(self):
        for route in ("/api/download", "/api/delete", "/api/visibility", "/api/auto-update"):
            self.assertEqual(manager.post_policy(route, "null", self.J)[0], 403, route)
            self.assertEqual(manager.post_policy(route, "null", "text/plain")[0], 403, route)

    def test_json_required(self):
        for route in ("/api/bookmarks", "/api/download"):
            for ctype in ("", "text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
                self.assertEqual(manager.post_policy(route, "", ctype)[0], 415)

    def test_same_origin_unchanged(self):
        self.assertEqual(manager.post_policy("/api/download", "https://ha.example", self.J), (0, None, None))
        self.assertEqual(manager.post_policy("/api/bookmarks", "", self.J), (0, None, None))



class StorageGuardTests(unittest.TestCase):
    URL = "https://download.kiwix.org/zim/wikipedia/wikipedia_da_all_2026-01.zim"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = (manager.LIBRARY_DIR, manager.QUEUE_FILE, manager.REQUIRE_NETWORK_STORAGE,
                       manager.OPTIONS_FILE, manager.os.path.ismount)
        self.addCleanup(self._restore)
        manager.LIBRARY_DIR = manager.Path(self._tmp.name)
        manager.QUEUE_FILE = manager.LIBRARY_DIR / ".downloads.json"
        self.mounted = False
        manager.os.path.ismount = lambda path: self.mounted

    def _restore(self):
        (manager.LIBRARY_DIR, manager.QUEUE_FILE, manager.REQUIRE_NETWORK_STORAGE,
         manager.OPTIONS_FILE, manager.os.path.ismount) = self._saved

    def test_option_off_never_blocks(self):
        manager.REQUIRE_NETWORK_STORAGE = False
        self.assertTrue(manager.storage_ok())
        self.assertEqual(manager.storage_state(), {"required": False, "mounted": False, "ok": True})

    def test_option_on_follows_the_mount(self):
        manager.REQUIRE_NETWORK_STORAGE = True
        self.assertFalse(manager.storage_ok())
        self.assertEqual(manager.storage_state(), {"required": True, "mounted": False, "ok": False})
        self.mounted = True
        self.assertTrue(manager.storage_ok())
        self.assertTrue(manager.storage_state()["ok"])

    def test_start_is_refused_without_mount(self):
        manager.REQUIRE_NETWORK_STORAGE = True
        queue = manager.DownloadManager()
        with self.assertRaises(ValueError) as caught:
            queue.start(self.URL, 1000)
        self.assertEqual(str(caught.exception), manager.STORAGE_ERROR)
        self.assertEqual(queue.snapshot(), [])

    def test_download_is_refused_without_mount(self):
        manager.REQUIRE_NETWORK_STORAGE = True
        job = manager.Job(self.URL, "wikipedia_da_all_2026-01.zim", 1000)
        part = manager.LIBRARY_DIR / "wikipedia_da_all_2026-01.zim.part"
        with self.assertRaises(OSError) as caught:
            manager.DownloadManager()._download(job, part)
        self.assertEqual(str(caught.exception), manager.STORAGE_ERROR)
        self.assertFalse(part.exists())

    def test_auto_update_waits_without_mount(self):
        manager.REQUIRE_NETWORK_STORAGE = True
        info = {"file": "a_2025-01.zim", "new_file": "a_2026-01.zim", "size": 10, "title": "A"}
        self.assertFalse(manager.updates._try_start(info))

    def test_options_file(self):
        path = manager.LIBRARY_DIR / "options.json"
        manager.OPTIONS_FILE = path
        self.assertEqual(manager.load_options(), {})
        path.write_text("not json")
        self.assertEqual(manager.load_options(), {})
        path.write_text("[1]")
        self.assertEqual(manager.load_options(), {})
        path.write_text('{"require_network_storage": true}')
        self.assertIs(manager.load_options().get("require_network_storage"), True)

class ChecksumTests(unittest.TestCase):
    URL = "https://download.kiwix.org/zim/wikipedia/a_2026-01.zim"

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.part = manager.Path(self._tmp.name) / "a_2026-01.zim.part"
        self.part.write_bytes(b"zim data")
        self.job = manager.Job(self.URL, "a_2026-01.zim", 8)
        self._saved = manager.published_sha256
        self.addCleanup(lambda: setattr(manager, "published_sha256", self._saved))

    def test_match_keeps_the_file(self):
        import hashlib
        manager.published_sha256 = lambda url: hashlib.sha256(b"zim data").hexdigest()
        manager.verify_sha256(self.job, self.part)
        self.assertTrue(self.part.exists())

    def test_mismatch_discards_the_file(self):
        manager.published_sha256 = lambda url: "0" * 64
        with self.assertRaises(OSError):
            manager.verify_sha256(self.job, self.part)
        self.assertFalse(self.part.exists())

    def test_missing_checksum_is_accepted(self):
        manager.published_sha256 = lambda url: None
        manager.verify_sha256(self.job, self.part)
        self.assertTrue(self.part.exists())


if __name__ == "__main__":
    unittest.main()
