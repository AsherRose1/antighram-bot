"""Artifact (image & document) detection, security filtering, size cap, and send tests."""

import datetime
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import error as tg_error

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot.rendering import images as images_mod


def _write_file(path: str, data: bytes = b"hello"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class ArtifactDetectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.outside = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()
        self.outside.cleanup()

    def test_detects_explicit_documents_and_images(self):
        apk = _write_file(os.path.join(self.ws, "app", "Silica.apk"), b"PK\x03\x04apk")
        zf = _write_file(os.path.join(self.ws, "dist", "bundle.zip"), b"PK\x03\x04zip")
        pdf = _write_file(os.path.join(self.ws, "docs", "report.pdf"), b"%PDF-1.4")
        txt = _write_file(os.path.join(self.ws, "notes.txt"), b"notes")
        md = _write_file(os.path.join(self.ws, "summary.md"), b"# summary")
        png = _write_file(os.path.join(self.ws, "shot.png"), b"\x89PNG\r\n\x1a\n")

        text = (
            f"Built [Silica.apk](file://{apk}), [bundle.zip](file://{zf}), "
            f"[report.pdf](file://{pdf}), [notes.txt](file://{txt}), "
            f"[summary.md](file://{md}), and [shot.png](file://{png})."
        )
        found = images_mod.find_involved_images(text, self.ws)
        self.assertEqual(
            set(found),
            {os.path.realpath(p) for p in (apk, zf, pdf, txt, md, png)},
        )

    def test_detects_plain_path_mention_and_events_for_apk(self):
        apk = _write_file(os.path.join(self.ws, "silica-sand", "Silica.apk"), b"PK\x03\x04apk")
        found_text = images_mod.find_involved_images(f"Saved to {apk}", self.ws)
        self.assertEqual(found_text, [os.path.realpath(apk)])

        found_ev = images_mod.find_involved_images(
            "Done!",
            self.ws,
            events=[{"tool": "run_command", "output": f"Signed {apk}"}],
        )
        self.assertEqual(found_ev, [os.path.realpath(apk)])

    def test_events_ignore_plain_txt_and_md_reads(self):
        txt = _write_file(os.path.join(self.ws, "internal.txt"), b"read only")
        md = _write_file(os.path.join(self.ws, "README.md"), b"# readme")
        found = images_mod.find_involved_images(
            "All done.",
            self.ws,
            events=[{"tool": "read_file", "path": txt}, {"tool": "read_file", "path": md}],
        )
        self.assertEqual(found, [])

    def test_fallback_scan_finds_new_apk_and_skips_build_dir(self):
        started = time.time()
        good_apk = _write_file(os.path.join(self.ws, "silica-sand", "Silica.apk"), b"PK\x03\x04good")
        _write_file(os.path.join(self.ws, "silica-sand", "build", "unsigned.apk"), b"PK\x03\x04skip")
        _write_file(os.path.join(self.ws, "scratch.txt"), b"skip fallback txt")

        found = images_mod.find_involved_images("Build finished.", self.ws, started_at=started)
        self.assertEqual(found, [os.path.realpath(good_apk)])

    def test_rejects_outside_workspace_and_symlinks(self):
        ext_apk = _write_file(os.path.join(self.outside.name, "evil.apk"), b"PK\x03\x04ext")
        link_path = os.path.join(self.ws, "escape.apk")
        os.symlink(ext_apk, link_path)

        found = images_mod.find_involved_images(
            f"Check {ext_apk} and {link_path}",
            self.ws,
        )
        self.assertEqual(found, [])

    def test_rejects_symlink_masking_env_or_key_extension(self):
        env_file = _write_file(os.path.join(self.ws, ".env"), b"TELEGRAM_BOT_TOKEN=secret")
        link_txt = os.path.join(self.ws, "innocent.txt")
        os.symlink(env_file, link_txt)

        found = images_mod.find_involved_images(f"See {link_txt}", self.ws)
        self.assertEqual(found, [])

    def test_rejects_sensitive_filenames_and_extensions(self):
        bad_paths = [
            ".env",
            ".env.local",
            ".env.txt",
            "silica-debug.jks",
            "release.keystore",
            "server.key",
            "cert.pem",
            "bundle.p12",
            "id_rsa.txt",
            "id_ed25519.txt",
            "my_secret.txt",
            "secrets.md",
            "api_key.txt",
            "bot_token.txt",
            "credentials.json",
            "auth/password.txt",
            ".ssh/config.txt",
            ".docker/config.json",
            ".npmrc",
            ".pypirc",
            ".git-credentials",
            ".htpasswd",
            "prod.env.txt",
            "cert.pem.bak",
            ".antighram-sessions.json",
            ".antighram-conversations.json",
        ]
        created = [_write_file(os.path.join(self.ws, rel), b"sensitive") for rel in bad_paths]
        text = " ".join(f"[x](file://{p})" for p in created)
        found = images_mod.find_involved_images(text, self.ws)
        self.assertEqual(found, [])

    def test_outbound_content_secret_filtering_and_null_byte_safety(self):
        secret_tok = "ghp_" + "A1b2C3d4E5f6" * 3
        leaked_txt = _write_file(os.path.join(self.ws, "notes.txt"), f"token={secret_tok}\n".encode())
        clean_txt = _write_file(os.path.join(self.ws, "clean.txt"), b"hello world\n")
        found = images_mod.find_involved_images(
            f"See {leaked_txt}, {clean_txt}, and foo%00.png",
            self.ws,
        )
        self.assertEqual(found, [os.path.realpath(clean_txt)])

    def test_enforces_50mb_document_limit(self):
        ok_path = os.path.join(self.ws, "ok.apk")
        big_path = os.path.join(self.ws, "too_big.apk")
        with open(ok_path, "wb") as f:
            f.truncate(images_mod.MAX_DOCUMENT_BYTES)
            f.seek(0)
            f.write(b"x")
        with open(big_path, "wb") as f:
            f.truncate(images_mod.MAX_DOCUMENT_BYTES + 1)
            f.seek(0)
            f.write(b"y")

        found = images_mod.find_involved_images(f"{ok_path} {big_path}", self.ws)
        self.assertEqual(found, [os.path.realpath(ok_path)])

    def test_deduplicates_by_content_hash(self):
        a = _write_file(os.path.join(self.ws, "a.apk"), b"same-content")
        b = _write_file(os.path.join(self.ws, "copy", "b.apk"), b"same-content")
        found = images_mod.find_involved_images(f"{a} {b}", self.ws)
        self.assertEqual(len(found), 1)

    def test_real_silica_apk_detected(self):
        real_ws = "/home/ubuntu/agy-server-workspace"
        real_apk = os.path.join(real_ws, "silica-sand", "Silica.apk")
        if not os.path.isfile(real_apk):
            self.skipTest("Silica.apk not present in workspace")
        found = images_mod.find_involved_images(
            f"Built [Silica.apk](file://{real_apk}).",
            real_ws,
        )
        self.assertEqual(found, [os.path.realpath(real_apk)])


class ArtifactSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    async def test_sends_apk_via_send_document_with_filename(self):
        apk = _write_file(os.path.join(self.ws, "Silica.apk"), b"PK\x03\x04apk")
        app = SimpleNamespace(
            bot=SimpleNamespace(
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
            )
        )
        await images_mod.send_images(app, 424242, [apk])
        app.bot.send_photo.assert_not_awaited()
        app.bot.send_document.assert_awaited_once()
        kwargs = app.bot.send_document.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 424242)
        self.assertEqual(kwargs["filename"], "Silica.apk")
        self.assertEqual(kwargs["caption"], "Silica.apk")

    async def test_sends_png_via_send_photo(self):
        png = _write_file(os.path.join(self.ws, "preview.png"), b"\x89PNG\r\n\x1a\n")
        app = SimpleNamespace(
            bot=SimpleNamespace(
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
            )
        )
        await images_mod.send_images(app, 424242, [png])
        app.bot.send_photo.assert_awaited_once()
        app.bot.send_document.assert_not_awaited()

    async def test_send_images_defensively_skips_sensitive_and_oversized(self):
        key = _write_file(os.path.join(self.ws, "silica-debug.jks"), b"secret-key")
        big = os.path.join(self.ws, "giant.zip")
        with open(big, "wb") as f:
            f.truncate(images_mod.MAX_DOCUMENT_BYTES + 1)
        app = SimpleNamespace(
            bot=SimpleNamespace(
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
            )
        )
        await images_mod.send_images(app, 424242, [key, big])
        app.bot.send_photo.assert_not_awaited()
        app.bot.send_document.assert_not_awaited()

    async def test_send_images_blocks_secret_content_and_symlink_targets(self):
        secret_key = _write_file(
            os.path.join(self.ws, "notes.txt"),
            b"-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
        )
        real_pem = _write_file(os.path.join(self.ws, "server.pem"), b"not-a-key-body")
        sym_pem = os.path.join(self.ws, "innocent.txt")
        os.symlink(real_pem, sym_pem)

        real_log = _write_file(os.path.join(self.ws, "debug.log"), b"raw log")
        sym_log = os.path.join(self.ws, "summary.txt")
        os.symlink(real_log, sym_log)

        app = SimpleNamespace(
            bot=SimpleNamespace(
                send_photo=AsyncMock(),
                send_document=AsyncMock(),
            )
        )
        await images_mod.send_images(app, 424242, [secret_key, sym_pem, sym_log])
        app.bot.send_photo.assert_not_awaited()
        app.bot.send_document.assert_not_awaited()

    async def test_retry_after_timedelta_handled_in_send_images_and_final_response(self):
        png = _write_file(os.path.join(self.ws, "preview.png"), b"\x89PNG\r\n\x1a\n")
        app = SimpleNamespace(
            bot=SimpleNamespace(
                send_photo=AsyncMock(side_effect=[tg_error.RetryAfter(datetime.timedelta(seconds=2)), None]),
                send_document=AsyncMock(),
                send_message=AsyncMock(side_effect=[tg_error.RetryAfter(datetime.timedelta(seconds=1)), None]),
            )
        )
        with patch.object(images_mod.asyncio, "sleep", AsyncMock()) as sleep_mock:
            await images_mod.send_images(app, 424242, [png])
            await images_mod.send_final_response(app, 424242, "hello", "m", 1.0)
        self.assertEqual(app.bot.send_photo.await_count, 2)
        self.assertEqual(app.bot.send_message.await_count, 2)
        self.assertEqual(sleep_mock.await_args_list[0].args, (2.5,))
        self.assertEqual(sleep_mock.await_args_list[1].args, (1.5,))


if __name__ == "__main__":
    unittest.main()
