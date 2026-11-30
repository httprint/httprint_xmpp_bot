import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from PIL import Image
from slixmpp.stanza import Message
from slixmpp.xmlstream import ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from app import (
    HttprintXmppBot, MAX_AVATAR_BYTES, load_bot_icon, parse_xmpp_address, run_xmpp,
    split_message_body,
)
from httprint import Httprint


class HttprintTests(unittest.TestCase):
    def test_split_message_body_keeps_second_line_as_options(self):
        self.assertEqual(
            split_message_body("https://printer.example/file.pdf\r\nduplex a4"),
            ("https://printer.example/file.pdf", "duplex a4"),
        )
        self.assertEqual(
            split_message_body("https://printer.example/file.pdf"),
            ("https://printer.example/file.pdf", ""),
        )

    def test_parseopt_supports_shared_print_option_aliases(self):
        self.assertEqual(
            Httprint.parseopt("duplex A4 gray cmyk 3"),
            {
                "sides": "two-sided-long-edge",
                "media": "A4",
                "color": "true",
                "copies": 3,
            },
        )
        self.assertEqual(
            Httprint.parseopt("2short a5 black 2"),
            {
                "sides": "two-sided-short-edge",
                "media": "A5",
                "color": "false",
                "copies": 2,
            },
        )

    def test_upload_posts_file_and_print_options(self):
        client = Httprint("http://printer.example/")
        response = httpx.Response(
            200,
            json={"message": "Queued"},
            request=httpx.Request("POST", "http://printer.example/api/upload"),
        )
        stream = io.BytesIO(b"document")
        stream.seek(2)

        with patch("httprint.httpx.post", return_value=response) as post:
            result = client.upload("document.pdf", stream, "duplex a4 2")

        self.assertEqual(result, "✅ Queued")
        self.assertEqual(stream.tell(), 2)
        self.assertEqual(
            post.call_args.kwargs["params"],
            {
                "sides": "two-sided-long-edge",
                "media": "A4",
                "copies": 2,
            },
        )
        self.assertEqual(post.call_args.args[0], "http://printer.example/api/upload")

    def test_upload_reports_api_error(self):
        client = Httprint("http://printer.example")
        response = httpx.Response(400, json={"message": "Unsupported file"})

        with patch("httprint.httpx.post", return_value=response):
            result = client.upload("document.pdf", io.BytesIO(b"document"), "")

        self.assertEqual(result, "❌ Unsupported file")

    def test_upload_reports_transport_error(self):
        client = Httprint("http://printer.example")

        with patch(
            "httprint.httpx.post",
            side_effect=httpx.ConnectError("printer unavailable"),
        ):
            result = client.upload("document.pdf", io.BytesIO(b"document"), "")

        self.assertIn("An error occurred", result)

    def test_empty_host_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "HTTPRINT_HOST"):
            Httprint(" ")


class XmppUploadIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_xmpp_upload_uses_shared_client_off_event_loop(self):
        bot = MagicMock(spec=HttprintXmppBot)
        bot.httprint = MagicMock()
        bot.httprint.upload.return_value = "✅ Queued"

        result = await HttprintXmppBot.upload_attachment(
            bot,
            "document.pdf", b"document", "duplex a4"
        )

        self.assertEqual(result, "✅ Queued")
        args = bot.httprint.upload.call_args.args
        self.assertEqual(args[0], "document.pdf")
        self.assertEqual(args[1].read(), b"document")
        self.assertEqual(args[2], "duplex a4")
        self.assertEqual(bot.httprint.upload.call_args.kwargs, {})


class XmppConnectionTests(unittest.IsolatedAsyncioTestCase):
    def test_address_configuration(self):
        self.assertIsNone(parse_xmpp_address("", ""))
        self.assertEqual(parse_xmpp_address("xmpp.example.org", ""), ("xmpp.example.org", 5222))
        self.assertEqual(parse_xmpp_address("xmpp.example.org", "5223"), ("xmpp.example.org", 5223))
        for host, port in (("", "5222"), ("server", "abc"), ("server", "0"), ("server", "65536")):
            with self.subTest(host=host, port=port), self.assertRaises(ValueError):
                parse_xmpp_address(host, port)

    async def test_initial_connection_uses_configured_address(self):
        for address, expected in ((None, ()), (("xmpp.example.org", 5222), ("xmpp.example.org", 5222))):
            with self.subTest(address=address), patch("app.HttprintXmppBot") as bot_class, patch("app.asyncio.Event") as event:
                bot = bot_class.return_value
                bot.connect = AsyncMock()
                event.return_value.wait = AsyncMock(side_effect=asyncio.CancelledError)
                with self.assertRaises(asyncio.CancelledError):
                    await run_xmpp("bot@example.org", "password", "http://printer", Path("."), address)
                bot.connect.assert_awaited_once_with(*expected)

    def test_reconnect_reuses_selected_address(self):
        for address, expected in ((None, ()), (("xmpp.example.org", 5222), ("xmpp.example.org", 5222))):
            with self.subTest(address=address):
                bot = MagicMock(spec=HttprintXmppBot)
                bot.custom_address = address
                bot.is_connected.return_value = False
                bot.is_connecting.return_value = False
                HttprintXmppBot._reconnect(bot)
                bot.connect.assert_called_once_with(*expected)


class XmppMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bot = HttprintXmppBot(
            "bot@example.org", "password", "http://printer", Path(self.directory.name)
        )
        self.bot.register_plugin("xep_0066")
        self.bot.register_plugin("xep_0384")
        self.bot.download_attachment = AsyncMock(return_value=("file.pdf", b"file"))
        self.bot.upload_attachment = AsyncMock(return_value="✅ Queued")
        self.bot.send_reply = AsyncMock()

    @staticmethod
    def message(content: str) -> Message:
        return Message(xml=ET.fromstring(
            '<message xmlns="jabber:client" type="chat" '
            'from="alice@example.org/mobile">' + content + '</message>'
        ))

    async def test_typing_and_receipts_are_not_logged_as_messages(self):
        for content in (
            '<composing xmlns="http://jabber.org/protocol/chatstates"/>',
            '<paused xmlns="http://jabber.org/protocol/chatstates"/>',
            '<active xmlns="http://jabber.org/protocol/chatstates"/>',
            '<received xmlns="urn:xmpp:receipts" id="1"/>',
            "",
        ):
            with self.subTest(content=content), patch("app.logger") as log:
                await self.bot.message_handler(self.message(content))
                log.info.assert_not_called()
        self.bot.download_attachment.assert_not_awaited()
        self.bot.upload_attachment.assert_not_awaited()
        self.bot.send_reply.assert_not_awaited()

    async def test_text_message_is_logged_without_content(self):
        with patch("app.logger") as log:
            await self.bot.message_handler(self.message("<body>hello</body>"))
            log.info.assert_called_once_with("Message received from %s", "alice@example.org")
        self.bot.download_attachment.assert_not_awaited()

    async def test_bodyless_oob_attachment_is_still_processed(self):
        stanza = self.message(
            '<x xmlns="jabber:x:oob"><url>https://example.org/file.pdf</url></x>'
        )
        with patch("app.logger") as log:
            await self.bot.message_handler(stanza)
        log.info.assert_any_call("Message received from %s", "alice@example.org")
        self.bot.download_attachment.assert_awaited_once_with(
            "https://example.org/file.pdf", filename_hint=None
        )
        self.bot.upload_attachment.assert_awaited_once_with("file.pdf", b"file", "")
        self.bot.send_reply.assert_awaited_once()

    async def test_encrypted_message_with_fallback_is_still_decrypted(self):
        stanza = self.message(
            '<body>Encrypted message</body>'
            '<encrypted xmlns="eu.siacs.conversations.axolotl"/>'
        )
        plugin = self.bot["xep_0384"]
        decrypted = {"body": "aesgcm://example.org/file.pdf#" + "00" * 28 + "\nduplex"}
        with patch.object(plugin, "decrypt_message", new_callable=AsyncMock) as decrypt:
            decrypt.return_value = (decrypted, None)
            with patch("app.decrypt_xep0454_payload", return_value=b"file"):
                await self.bot.message_handler(stanza)
        decrypt.assert_awaited_once_with(stanza)
        self.bot.upload_attachment.assert_awaited_once_with("file.pdf", b"file", "duplex")
        self.assertTrue(self.bot.send_reply.await_args.kwargs["encrypted"])


class XmppAvatarTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data_dir = Path(self.directory.name)

    def test_icon_configuration_and_default(self):
        self.assertIsNone(load_bot_icon(self.data_dir, ""))
        Image.new("RGBA", (256, 200), (30, 60, 90, 128)).save(self.data_dir / "icon.png")
        data, content_type = load_bot_icon(self.data_dir, "")
        self.assertEqual(content_type, "image/png")
        self.assertLessEqual(len(data), MAX_AVATAR_BYTES)
        with Image.open(io.BytesIO(data)) as result:
            self.assertEqual(result.format, "PNG")
            self.assertEqual(result.size, (96, 75))
            self.assertEqual(result.convert("RGBA").getpixel((0, 0))[3], 128)
        Image.new("RGB", (10, 10), (100, 50, 20)).save(self.data_dir / "custom.jpg")
        relative = load_bot_icon(self.data_dir, "custom.jpg")
        self.assertEqual(relative, load_bot_icon(self.data_dir, str(self.data_dir / "custom.jpg")))
        self.assertEqual(relative[1], "image/png")

    def test_complex_image_is_reduced_to_exact_byte_limit(self):
        image = Image.new("RGB", (256, 256))
        image.putdata([
            ((i * 73) % 256, (i * 43 + i // 256) % 256, (i * 31 + i // 97) % 256)
            for i in range(256 * 256)
        ])
        image.save(self.data_dir / "icon.png")
        original = (self.data_dir / "icon.png").read_bytes()
        data, content_type = load_bot_icon(self.data_dir, "")
        self.assertEqual(content_type, "image/png")
        self.assertLessEqual(len(data), 4096)
        with Image.open(io.BytesIO(data)) as result:
            self.assertGreaterEqual(min(result.size), 64)
            self.assertLessEqual(max(result.size), 96)
            result.load()
        self.assertEqual((self.data_dir / "icon.png").read_bytes(), original)

    def test_small_and_narrow_images_have_minimum_dimensions(self):
        for size in ((1, 1), (10, 4), (1000, 20), (20, 1000)):
            with self.subTest(size=size):
                Image.new("RGBA", size, (100, 20, 50, 255)).save(
                    self.data_dir / "icon.png"
                )
                data, _ = load_bot_icon(self.data_dir, "")
                self.assertLessEqual(len(data), MAX_AVATAR_BYTES)
                with Image.open(io.BytesIO(data)) as result:
                    self.assertGreaterEqual(min(result.size), 64)
                    self.assertLessEqual(max(result.size), 96)
                    if size[0] != size[1] and min(size) / max(size) < 64 / 96:
                        self.assertEqual(result.convert("RGBA").getpixel((0, 0))[3], 0)

    def test_fails_instead_of_producing_smaller_avatar(self):
        Image.new("RGB", (96, 96), "red").save(self.data_dir / "icon.png")

        def too_large(_image, output, **_kwargs):
            output.write(b"x" * (MAX_AVATAR_BYTES + 1))

        with patch.object(Image.Image, "save", new=too_large):
            with self.assertRaisesRegex(ValueError, "minimum of 64x64"):
                load_bot_icon(self.data_dir, "")

    def test_rejects_missing_invalid_and_outside_icons(self):
        with tempfile.TemporaryDirectory() as external:
            outside = Path(external) / "outside.png"
            outside.write_bytes(b"png")
            (self.data_dir / "link.png").symlink_to(outside)
            (self.data_dir / "empty.png").touch()
            (self.data_dir / "file.txt").write_text("text", encoding="utf-8")
            for name in ("missing.png", "link.png", str(outside), "empty.png", "file.txt"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    load_bot_icon(self.data_dir, name)

    async def test_publishes_pep_and_vcard_avatars(self):
        bot = MagicMock()
        bot.bot_icon = (b"icon", "image/png")
        bot.boundjid.bare = "bot@example.org"
        pep = MagicMock()
        pep.generate_id.return_value = "sha1"
        pep.publish_avatar = AsyncMock()
        pep.publish_avatar_metadata = AsyncMock()
        vcard = MagicMock()
        vcard.get_vcard = AsyncMock(return_value={
            "vcard_temp": {"PHOTO": {"BINVAL": b"old", "TYPE": "image/png"}}
        })
        legacy = MagicMock()
        legacy.set_avatar = AsyncMock()
        bot.__getitem__.side_effect = {"xep_0084": pep, "xep_0054": vcard, "xep_0153": legacy}.__getitem__
        await HttprintXmppBot.publish_bot_avatar(bot)
        pep.publish_avatar.assert_awaited_once_with(b"icon", timeout=20.0)
        pep.publish_avatar_metadata.assert_awaited_once_with(
            {"id": "sha1", "type": "image/png", "bytes": 4}, timeout=20.0
        )
        legacy.set_avatar.assert_awaited_once_with(
            avatar=b"icon", mtype="image/png", timeout=20.0
        )

    async def test_unchanged_vcard_is_not_republished(self):
        bot = MagicMock()
        bot.bot_icon = (b"icon", "image/png")
        pep = MagicMock()
        pep.publish_avatar = AsyncMock()
        pep.publish_avatar_metadata = AsyncMock()
        vcard = MagicMock()
        vcard.get_vcard = AsyncMock(return_value={
            "vcard_temp": {"PHOTO": {"BINVAL": b"icon", "TYPE": "image/png"}}
        })
        legacy = MagicMock()
        legacy.set_avatar = AsyncMock()
        bot.__getitem__.side_effect = {"xep_0084": pep, "xep_0054": vcard, "xep_0153": legacy}.__getitem__
        await HttprintXmppBot.publish_bot_avatar(bot)
        legacy.set_avatar.assert_not_awaited()

    async def test_pep_failure_does_not_prevent_vcard_publication(self):
        from slixmpp.exceptions import IqTimeout

        bot = MagicMock()
        bot.bot_icon = (b"icon", "image/png")
        pep = MagicMock()
        pep.publish_avatar = AsyncMock(side_effect=IqTimeout(None))
        pep.publish_avatar_metadata = AsyncMock()
        vcard = MagicMock()
        vcard.get_vcard = AsyncMock(return_value={
            "vcard_temp": {"PHOTO": {"BINVAL": b"", "TYPE": ""}}
        })
        legacy = MagicMock()
        legacy.set_avatar = AsyncMock()
        bot.__getitem__.side_effect = {"xep_0084": pep, "xep_0054": vcard, "xep_0153": legacy}.__getitem__
        with self.assertLogs("app", level="WARNING"):
            await HttprintXmppBot.publish_bot_avatar(bot)
        pep.publish_avatar_metadata.assert_not_awaited()
        legacy.set_avatar.assert_awaited_once_with(
            avatar=b"icon", mtype="image/png", timeout=20.0
        )


if __name__ == "__main__":
    unittest.main()
