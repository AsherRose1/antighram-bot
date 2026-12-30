"""Unit tests for document/photo forwarding, confinement, limits, and secret filtering."""

import asyncio
import os
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from telegram import error as tg_error

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:TEST_TOKEN_NOT_REAL_123456789012345")
os.environ.setdefault("TELEGRAM_ALLOWED_CHAT_IDS", "424242")

from agy_bot.handlers import media as media_mod
from agy_bot.handlers import session_cmds
from agy_bot.rendering import images as images_mod
from agy_bot.session import SESSIONS, ChatSession


class _FakeStreamResponse:
    def __init__(self, chunks, *, headers=None, status_error=None):
        self._chunks = chunks
        self.headers = headers or {}
        self._status_error = status_error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self._status_error is not None:
            raise self._status_error

    async def aiter_bytes(self, chunk_size=65536):
        for chunk in self._chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk


class _FakeAsyncClient:
    def __init__(self, response, **kwargs):
        self._response = response
        self.captured_urls = []
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def stream(self, method, url, headers=None):
        self.captured_urls.append((method, url, headers))
        return self._response


def _make_update(
    *,
    chat_id=424242,
    chat_type="private",
    document=None,
    photo=None,
    caption=None,
):
    msg = SimpleNamespace(
        document=document,
        photo=photo,
        caption=caption,
        reply_text=AsyncMock(),
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type)
    return SimpleNamespace(effective_chat=chat, message=msg), msg


def _make_context(bot=None):
    bot = bot or SimpleNamespace(get_file=AsyncMock())
    app = SimpleNamespace(bot=bot)
    return SimpleNamespace(bot=bot, application=app)


def _inbox_files(workspace: str):
    inbox = os.path.join(workspace, media_mod.INBOX_DIR_NAME)
    if not os.path.isdir(inbox):
        return []
    return sorted(os.listdir(inbox))


class MediaHelpersTests(unittest.TestCase):
    def test_pick_largest_photo_prefers_resolution_then_size(self):
        small = SimpleNamespace(file_id="s", width=90, height=90, file_size=1200)
        med = SimpleNamespace(file_id="m", width=320, height=240, file_size=9000)
        big_a = SimpleNamespace(file_id="ba", width=1280, height=720, file_size=50000)
        big_b = SimpleNamespace(file_id="bb", width=1280, height=720, file_size=75000)
        self.assertIs(media_mod.pick_largest_photo([small, big_a, med, big_b]), big_b)
        self.assertIsNone(media_mod.pick_largest_photo([]))

        # Handles objects missing width/height by falling back to file_size.
        no_dims_small = SimpleNamespace(file_id="ns", file_size=100)
        no_dims_large = SimpleNamespace(file_id="nl", file_size=500)
        self.assertIs(media_mod.pick_largest_photo([no_dims_small, no_dims_large]), no_dims_large)

    def test_sanitize_filename_strips_traversal_and_unsafe_chars(self):
        self.assertEqual(media_mod.sanitize_filename("../../../etc/report.pdf"), "report.pdf")
        self.assertEqual(media_mod.sanitize_filename(r"C:\evil\sub\archive.zip"), "archive.zip")
        self.assertEqual(media_mod.sanitize_filename("..hidden\x00 name?.txt"), "hidden_name.txt")
        self.assertEqual(media_mod.sanitize_filename("-flag.md"), "flag.md")
        self.assertEqual(media_mod.sanitize_filename("..."), "file")
        long_name = "a" * 200 + ".json"
        cleaned = media_mod.sanitize_filename(long_name)
        self.assertTrue(cleaned.endswith(".json"))
        self.assertLessEqual(len(cleaned), 100)

    def test_build_media_prompt_caption_and_defaults(self):
        p = "/ws/.antighram-inbox/123-report.pdf"
        with_cap = media_mod.build_media_prompt(p, "document", "Summarize section 2")
        self.assertIn(p, with_cap)
        self.assertIn("Summarize section 2", with_cap)

        no_cap_doc = media_mod.build_media_prompt(p, "document", "   ")
        self.assertIn(p, no_cap_doc)
        self.assertIn("document", no_cap_doc.lower())

        photo_p = "/ws/.antighram-inbox/123-photo.jpg"
        no_cap_photo = media_mod.build_media_prompt(photo_p, "photo", "")
        self.assertIn(photo_p, no_cap_photo)
        self.assertIn("photo", no_cap_photo.lower())

    def test_secret_content_sniffer(self):
        self.assertEqual(
            images_mod.sniff_secret_content(b"-----BEGIN OPENSSH PRIVATE KEY-----\nxxx", "note.txt"),
            "private key",
        )
        # Private key header caught even in binary-looking/renamed files.
        self.assertEqual(
            images_mod.sniff_secret_content(b"\x89PNG\r\n\x00-----BEGIN RSA PRIVATE KEY-----", "pic.png"),
            "private key",
        )
        self.assertEqual(
            images_mod.sniff_secret_content(b"token=123456789:TEST_TOKEN_NOT_REAL_123456789012345", "a.txt"),
            "bot token",
        )
        self.assertEqual(
            images_mod.sniff_secret_content(b"AKIAIOSFODNN7EXAMPLE", "notes.md"),
            "cloud access key",
        )
        self.assertEqual(
            images_mod.sniff_secret_content(b'{"type": "service_account", "private_key": "abc"}', "cfg.json"),
            "service account credentials",
        )
        self.assertEqual(
            images_mod.sniff_secret_content(b"DATABASE_PASSWORD=supersecretpassword123\n", "app.conf"),
            "credential assignment",
        )
        # Ordinary content and placeholders should pass cleanly.
        self.assertIsNone(
            images_mod.sniff_secret_content(b'password = "your_password_here"\nprint("hi")\n', "demo.py")
        )
        self.assertIsNone(
            images_mod.sniff_secret_content(b"PK\x03\x04\x00\x01\x02binary-zip-bytes", "bundle.zip")
        )

    def test_ensure_inbox_rejects_symlink_escape(self):
        with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as outside:
            inbox_link = os.path.join(ws, media_mod.INBOX_DIR_NAME)
            os.symlink(outside, inbox_link)
            with self.assertRaises(media_mod.MediaError):
                media_mod.ensure_inbox_dir(ws)

    def test_create_unique_inbox_file_mode_0600_and_unique(self):
        with tempfile.TemporaryDirectory() as ws:
            ws_real, inbox_real = media_mod.ensure_inbox_dir(ws)
            self.assertEqual(stat.S_IMODE(os.stat(inbox_real).st_mode), 0o700)

            p1, fd1 = media_mod.create_unique_inbox_file(inbox_real, ws_real, "report.pdf")
            os.close(fd1)
            p2, fd2 = media_mod.create_unique_inbox_file(inbox_real, ws_real, "report.pdf")
            os.close(fd2)

            self.assertNotEqual(p1, p2)
            self.assertTrue(images_mod.is_within_workspace(p1, ws_real))
            self.assertTrue(images_mod.is_within_workspace(p2, ws_real))
            self.assertEqual(stat.S_IMODE(os.stat(p1).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(p2).st_mode), 0o600)


class MediaForwardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = self.tmp.name
        self.old_sessions = dict(SESSIONS)
        SESSIONS.clear()
        self.session = ChatSession(chat_id=424242, workspace=self.ws)
        SESSIONS[424242] = self.session
        self.spawned_prompts = []

    def tearDown(self):
        SESSIONS.clear()
        SESSIONS.update(self.old_sessions)
        self.tmp.cleanup()

    async def _run_with_client(self, update, ctx, fake_client):
        async def fake_print(app, session, prompt):
            self.spawned_prompts.append(prompt)
            session.busy = False

        with patch.object(media_mod.httpx, "AsyncClient", return_value=fake_client), \
             patch.object(media_mod, "handle_print_message", side_effect=fake_print), \
             patch.object(media_mod, "remember_workspace"):
            await media_mod.on_media(update, ctx)
            tasks = list(session_cmds._BACKGROUND_TASKS)
            if tasks:
                await asyncio.gather(*tasks)

    async def test_allowlist_blocks_unauthorized_chat_and_group(self):
        doc = SimpleNamespace(file_id="f1", file_name="report.pdf", mime_type="application/pdf", file_size=10)
        for cid, ctype in ((999999, "private"), (424242, "group")):
            update, msg = _make_update(chat_id=cid, chat_type=ctype, document=doc)
            bot = SimpleNamespace(get_file=AsyncMock())
            ctx = _make_context(bot)
            fake_client = _FakeAsyncClient(_FakeStreamResponse([b"pdf"]))
            await self._run_with_client(update, ctx, fake_client)
            bot.get_file.assert_not_awaited()
            msg.reply_text.assert_not_awaited()
            self.assertEqual(fake_client.captured_urls, [])
            self.assertEqual(_inbox_files(self.ws), [])
            self.assertEqual(self.spawned_prompts, [])

    async def test_forwards_largest_photo_with_default_instruction(self):
        small = SimpleNamespace(file_id="small", width=100, height=100, file_size=500)
        large = SimpleNamespace(file_id="large", width=1600, height=1200, file_size=8000)
        update, msg = _make_update(photo=[small, large], caption=None)
        bot = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    file_path="https://api.telegram.org/file/bot123/photos/img.png",
                    file_size=8,
                )
            )
        )
        ctx = _make_context(bot)
        raw_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        fake_client = _FakeAsyncClient(_FakeStreamResponse([raw_png]))
        await self._run_with_client(update, ctx, fake_client)

        bot.get_file.assert_awaited_once_with("large")
        files = _inbox_files(self.ws)
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].endswith("-photo.png"))
        saved = os.path.realpath(os.path.join(self.ws, media_mod.INBOX_DIR_NAME, files[0]))
        self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), 0o600)
        with open(saved, "rb") as f:
            self.assertEqual(f.read(), raw_png)

        self.assertEqual(len(self.spawned_prompts), 1)
        prompt = self.spawned_prompts[0]
        self.assertIn(saved, prompt)
        self.assertNotIn("IHDR", prompt)
        self.assertNotIn("\\x89PNG", prompt)
        msg.reply_text.assert_not_awaited()

    async def test_forwards_ordinary_deliverables_with_caption_and_no_binary_inline(self):
        binary_payload = b"PK\x03\x04\x00\x00\xff\xfeBINARY_MARKER_XYZ"
        for name, mime in (
            ("bundle.zip", "application/zip"),
            ("app.apk", "application/vnd.android.package-archive"),
            ("spec.pdf", "application/pdf"),
            ("notes.txt", "text/plain"),
            ("readme.md", "text/markdown"),
            ("data.json", "application/json"),
            ("rows.csv", "text/csv"),
        ):
            self.spawned_prompts.clear()
            doc = SimpleNamespace(
                file_id=f"id-{name}",
                file_name=f"../../sub/{name}",
                mime_type=mime,
                file_size=len(binary_payload),
            )
            update, msg = _make_update(document=doc, caption=f"Analyze {name}")
            bot = SimpleNamespace(
                get_file=AsyncMock(
                    return_value=SimpleNamespace(
                        file_path=f"https://api.telegram.org/file/bot123/documents/{name}",
                        file_size=len(binary_payload),
                    )
                )
            )
            ctx = _make_context(bot)
            fake_client = _FakeAsyncClient(_FakeStreamResponse([binary_payload]))
            await self._run_with_client(update, ctx, fake_client)

            self.assertEqual(len(self.spawned_prompts), 1, f"failed for {name}")
            prompt = self.spawned_prompts[0]
            self.assertIn(f"Analyze {name}", prompt)
            self.assertIn(media_mod.INBOX_DIR_NAME, prompt)
            self.assertIn(name, prompt)
            self.assertNotIn("BINARY_MARKER_XYZ", prompt)
            msg.reply_text.assert_not_awaited()

        # Every file saved uniquely with no overwriting.
        self.assertEqual(len(_inbox_files(self.ws)), 7)

    async def test_rejects_sensitive_filenames_without_download_or_agy(self):
        sensitive = [
            ".env",
            ".env.local",
            "prod.env",
            "server.pem",
            "private.key",
            "debug.jks",
            "release.keystore",
            "id_rsa",
            "id_ed25519.pub",
            "credentials.json",
            "my_secret.txt",
            "passwords.csv",
            "bot_token.txt",
            ".ssh/config.txt",
            ".gnupg/pubring.kbx",
            ".aws/credentials",
        ]
        for fname in sensitive:
            doc = SimpleNamespace(file_id="f1", file_name=fname, mime_type="text/plain", file_size=20)
            update, msg = _make_update(document=doc)
            bot = SimpleNamespace(get_file=AsyncMock())
            ctx = _make_context(bot)
            fake_client = _FakeAsyncClient(_FakeStreamResponse([b"secret"]))
            await self._run_with_client(update, ctx, fake_client)

            bot.get_file.assert_not_awaited()
            self.assertEqual(fake_client.captured_urls, [])
            self.assertEqual(self.spawned_prompts, [])
            self.assertIn("sensitive", msg.reply_text.await_args[0][0].lower())
        self.assertEqual(_inbox_files(self.ws), [])

    async def test_rejects_secret_content_deletes_file_and_never_echoes_secret(self):
        secret_value = "ghp_" + "A1b2C3d4E5f6" * 3
        payload = f"notes\nexport TOKEN={secret_value}\n".encode("utf-8")
        doc = SimpleNamespace(file_id="f1", file_name="notes.txt", mime_type="text/plain", file_size=len(payload))
        update, msg = _make_update(document=doc, caption="read this")
        bot = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    file_path="https://api.telegram.org/file/bot123/documents/notes.txt",
                    file_size=len(payload),
                )
            )
        )
        ctx = _make_context(bot)
        fake_client = _FakeAsyncClient(_FakeStreamResponse([payload]))
        with self.assertLogs("antighram-bot", level="WARNING") as logs:
            await self._run_with_client(update, ctx, fake_client)

        self.assertEqual(_inbox_files(self.ws), [])
        self.assertEqual(self.spawned_prompts, [])
        reply = msg.reply_text.await_args[0][0]
        self.assertIn("Refusing to forward", reply)
        self.assertNotIn(secret_value, reply)
        for line in logs.output:
            self.assertNotIn(secret_value, line)

    async def test_enforces_50mb_limit_before_download_and_during_streaming(self):
        limit = images_mod.MAX_DOCUMENT_BYTES

        # 1. Declared size on Document exceeds 50 MB -> no get_file call.
        doc = SimpleNamespace(file_id="big", file_name="huge.zip", mime_type="application/zip", file_size=limit + 1)
        update, msg = _make_update(document=doc)
        bot = SimpleNamespace(get_file=AsyncMock())
        ctx = _make_context(bot)
        await self._run_with_client(update, ctx, _FakeAsyncClient(_FakeStreamResponse([b"x"])))
        bot.get_file.assert_not_awaited()
        self.assertIn("50 MB", msg.reply_text.await_args[0][0])

        # 2. Remote tg_file.file_size exceeds 50 MB -> no HTTP download.
        doc2 = SimpleNamespace(file_id="big2", file_name="huge.zip", mime_type="application/zip", file_size=None)
        update2, msg2 = _make_update(document=doc2)
        bot2 = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    file_path="https://api.telegram.org/file/bot123/documents/huge.zip",
                    file_size=limit + 1,
                )
            )
        )
        client2 = _FakeAsyncClient(_FakeStreamResponse([b"x"]))
        await self._run_with_client(update2, _make_context(bot2), client2)
        self.assertEqual(client2.captured_urls, [])
        self.assertIn("50 MB", msg2.reply_text.await_args[0][0])

        # 2b. HTTP Content-Length header exceeds max_bytes -> aborted before reading chunks.
        with tempfile.TemporaryDirectory() as ws:
            bot_cl = SimpleNamespace(
                get_file=AsyncMock(
                    return_value=SimpleNamespace(
                        file_path="https://api.telegram.org/file/bot123/documents/cl.zip",
                        file_size=None,
                    )
                )
            )
            client_cl = _FakeAsyncClient(
                _FakeStreamResponse([b"should not read"], headers={"content-length": "999"})
            )
            with patch.object(media_mod.httpx, "AsyncClient", return_value=client_cl):
                with self.assertRaises(media_mod.MediaTooLargeError):
                    await media_mod.download_and_validate_media(
                        bot_cl,
                        workspace=ws,
                        media_kind="document",
                        file_id="cl1",
                        raw_name="cl.zip",
                        max_bytes=100,
                    )
            self.assertEqual(_inbox_files(ws), [])

        # 3. Streaming exceeds max_bytes with no Content-Length -> partial file cleaned up.
        with tempfile.TemporaryDirectory() as ws:
            bot3 = SimpleNamespace(
                get_file=AsyncMock(
                    return_value=SimpleNamespace(
                        file_path="https://api.telegram.org/file/bot123/documents/stream.zip",
                        file_size=None,
                    )
                )
            )
            client3 = _FakeAsyncClient(_FakeStreamResponse([b"a" * 60, b"b" * 60]))
            with patch.object(media_mod.httpx, "AsyncClient", return_value=client3):
                with self.assertRaises(media_mod.MediaTooLargeError):
                    await media_mod.download_and_validate_media(
                        bot3,
                        workspace=ws,
                        media_kind="document",
                        file_id="s1",
                        raw_name="stream.zip",
                        max_bytes=100,
                    )
            self.assertEqual(_inbox_files(ws), [])

    async def test_error_paths_clean_up_partial_files_and_redact_tokens(self):
        # Missing file_id.
        doc_no_id = SimpleNamespace(file_id="", file_name="a.txt", mime_type="text/plain", file_size=5)
        update, msg = _make_update(document=doc_no_id)
        bot = SimpleNamespace(get_file=AsyncMock())
        await self._run_with_client(update, _make_context(bot), _FakeAsyncClient(_FakeStreamResponse([])))
        bot.get_file.assert_not_awaited()
        self.assertIn("missing a file identifier", msg.reply_text.await_args[0][0].lower())

        # get_file BadRequest("File is too big").
        doc_big = SimpleNamespace(file_id="fbig", file_name="a.zip", mime_type="application/zip", file_size=None)
        update, msg = _make_update(document=doc_big)
        bot = SimpleNamespace(get_file=AsyncMock(side_effect=tg_error.BadRequest("File is too big")))
        await self._run_with_client(update, _make_context(bot), _FakeAsyncClient(_FakeStreamResponse([])))
        self.assertIn("limit", msg.reply_text.await_args[0][0].lower())

        # Mid-stream HTTP error containing secret bot token -> cleaned up & redacted.
        secret_tok = "123456789:TEST_TOKEN_NOT_REAL_123456789012345"
        doc_err = SimpleNamespace(file_id="ferr", file_name="a.zip", mime_type="application/zip", file_size=None)
        update, msg = _make_update(document=doc_err)
        bot = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    file_path=f"https://api.telegram.org/file/bot{secret_tok}/documents/a.zip",
                    file_size=None,
                )
            )
        )
        err_stream = _FakeStreamResponse(
            [b"partial", httpx.ReadError(f"failed GET https://api.telegram.org/file/bot{secret_tok}/a.zip")]
        )
        with self.assertLogs("antighram-bot", level="WARNING") as logs:
            await self._run_with_client(update, _make_context(bot), _FakeAsyncClient(err_stream))
        self.assertEqual(_inbox_files(self.ws), [])
        self.assertNotIn(secret_tok, msg.reply_text.await_args[0][0])
        for line in logs.output:
            self.assertNotIn(secret_tok, line)

        # Download timeout -> partial file removed.
        err_timeout = _FakeStreamResponse([b"partial", asyncio.TimeoutError()])
        update, msg = _make_update(document=doc_err)
        await self._run_with_client(update, _make_context(bot), _FakeAsyncClient(err_timeout))
        self.assertEqual(_inbox_files(self.ws), [])
        self.assertIn("timed out", msg.reply_text.await_args[0][0].lower())

        # Disk write error -> partial file removed.
        orig_fdopen = os.fdopen

        class _FailingFile:
            def __init__(self, real):
                self._real = real

            def write(self, data):
                raise OSError("No space left on device")

            def flush(self):
                pass

            def close(self):
                self._real.close()

        update, msg = _make_update(document=doc_err)
        with patch.object(os, "fdopen", side_effect=lambda fd, mode: _FailingFile(orig_fdopen(fd, mode))):
            await self._run_with_client(
                update,
                _make_context(bot),
                _FakeAsyncClient(_FakeStreamResponse([b"chunk"])),
            )
        self.assertEqual(_inbox_files(self.ws), [])
        self.assertIn("disk", msg.reply_text.await_args[0][0].lower())

    async def test_busy_session_rejects_without_download_and_interactive_forwards_path(self):
        self.session.busy = True
        doc = SimpleNamespace(file_id="f1", file_name="notes.txt", mime_type="text/plain", file_size=5)
        update, msg = _make_update(document=doc)
        bot = SimpleNamespace(get_file=AsyncMock())
        await self._run_with_client(update, _make_context(bot), _FakeAsyncClient(_FakeStreamResponse([b"hello"])))
        bot.get_file.assert_not_awaited()
        self.assertIn("still working", msg.reply_text.await_args[0][0].lower())

        # Interactive mode with live child receives path prompt directly.
        fake_child = SimpleNamespace(send=MagicMock())
        self.session.busy = False
        self.session.mode = "interactive"
        self.session.interactive = SimpleNamespace(child=fake_child, dirty=False, last_data_at=0.0)
        update2, _ = _make_update(document=doc, caption="check this")
        bot2 = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(
                    file_path="https://api.telegram.org/file/bot123/documents/notes.txt",
                    file_size=5,
                )
            )
        )
        await self._run_with_client(update2, _make_context(bot2), _FakeAsyncClient(_FakeStreamResponse([b"hello"])))
        fake_child.send.assert_called_once()
        sent = fake_child.send.call_args[0][0]
        self.assertIn(media_mod.INBOX_DIR_NAME, sent)
        self.assertIn("check this", sent)

    def test_main_wires_media_handler_and_excludes_from_unsupported(self):
        from telegram.ext import MessageHandler
        from agy_bot import main as main_mod

        with patch.object(main_mod, "ALLOWED_CHAT_IDS", {424242}), \
             patch.object(main_mod, "load_sessions"), \
             patch.object(main_mod.ApplicationBuilder, "build") as mock_build:
            fake_app = MagicMock()
            mock_build.return_value = fake_app
            main_mod.main()

        msg_handlers = [
            call.args[0]
            for call in fake_app.add_handler.call_args_list
            if isinstance(call.args[0], MessageHandler)
        ]
        media_handlers = [h for h in msg_handlers if h.callback is media_mod.on_media]
        unsupported_handlers = [h for h in msg_handlers if h.callback is session_cmds.on_unsupported_message]
        self.assertEqual(len(media_handlers), 1)
        self.assertEqual(len(unsupported_handlers), 1)

        doc_msg = SimpleNamespace(
            document=object(), photo=(), text=None, caption=None, entities=(), caption_entities=()
        )
        photo_msg = SimpleNamespace(
            document=None, photo=(object(),), text=None, caption=None, entities=(), caption_entities=()
        )
        sticker_msg = SimpleNamespace(
            document=None, photo=(), sticker=object(), text=None, caption=None, entities=(), caption_entities=()
        )
        def _wrap_update(msg):
            return SimpleNamespace(
                effective_message=msg,
                message=msg,
                edited_message=None,
                channel_post=None,
                edited_channel_post=None,
                business_message=None,
                edited_business_message=None,
            )

        # Ensure filter expressions match document/photo via media handler only.
        media_filter = media_handlers[0].filters
        unsup_filter = unsupported_handlers[0].filters
        self.assertTrue(media_filter.check_update(_wrap_update(doc_msg)))
        self.assertTrue(media_filter.check_update(_wrap_update(photo_msg)))
        self.assertFalse(media_filter.check_update(_wrap_update(sticker_msg)))
        self.assertFalse(unsup_filter.check_update(_wrap_update(doc_msg)))
        self.assertFalse(unsup_filter.check_update(_wrap_update(photo_msg)))
        self.assertTrue(unsup_filter.check_update(_wrap_update(sticker_msg)))


if __name__ == "__main__":
    unittest.main()
