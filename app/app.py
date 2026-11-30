#!/usr/bin/env python3


# Thanks to:
"""
    Slixmpp OMEMO plugin
    Copyright (C) 2010  Nathanael C. Fritz
    Copyright (C) 2019 Maxime “pep” Buquet <pep@bouah.net>
    This file is part of slixmpp-omemo.

    See the file LICENSE for copying permission.

    https://code.bouah.net/pep/slixmpp-omemo/src/commit/33e4f7c84b220b2155acccc72d13da0ad2dbcecf/examples/echo_client.py

"""

import asyncio
import binascii
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import socket
import tempfile
from pathlib import Path
from typing import Any, Literal, Optional, cast
from urllib.parse import unquote, urlsplit

from slixmpp import ClientXMPP, JID
from slixmpp.exceptions import IqTimeout, IqError
from slixmpp.plugins import register_plugin
from slixmpp.plugins.xep_0380.eme import XEP_0380
from slixmpp.stanza import Message
from slixmpp.xmlstream.stanzabase import StanzaBase
from slixmpp.xmlstream.handler import CoroutineCallback
from slixmpp.xmlstream.matcher import MatchXPath
import slixmpp_omemo
from omemo import (
    Just,
    MessageNotForUs,
    NoEligibleDevices,
    NoSession,
    Nothing,
    SenderDistrusted,
    SenderNotFound,
    StillUndecided,
    Storage,
    TrustDecisionFailed,
)
from omemo.identity_key_pair import IdentityKeyPair
from omemo.types import JSONType

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import httpx


logger = logging.getLogger(__name__)


class LibraryLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith(
            ("slixmpp", "httpx", "httpcore", "omemo.core")
        )


MAX_FILE_SIZE = 50 * 1024 * 1024
RECONNECT_DELAY = 5
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class JsonOmemoStorage(Storage):
    def __init__(self, data_dir: Path):
        super().__init__()
        self.data_dir = Path(data_dir)
        self.storage_path = self.data_dir / "omemo.json"
        self.key_path = self.data_dir / "omemo-keys.json"
        self.device_path = self.data_dir / "omemo-devices.json"
        self._write_lock = asyncio.Lock()

        if self.data_dir.is_symlink():
            raise ValueError(f"OMEMO storage directory must not be a symbolic link: {self.data_dir}")
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.data_dir, 0o700)

        self._data = self._load_storage()

    @staticmethod
    def _validate_data(path: Path, data: object) -> dict[str, JSONType]:
        if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
            raise ValueError(f"Invalid OMEMO storage format in {path}")
        return data

    def _read_data(self, path: Path) -> Optional[dict[str, JSONType]]:
        if path.is_symlink():
            raise ValueError(f"OMEMO storage must not be a symbolic link: {path}")
        try:
            with path.open(encoding="utf-8") as storage_file:
                data = self._validate_data(path, json.load(storage_file))
        except FileNotFoundError:
            return None
        os.chmod(path, 0o600)
        return data

    def _load_storage(self) -> dict[str, JSONType]:
        data = self._read_data(self.storage_path)
        split_data = [
            (path, self._read_data(path))
            for path in (self.key_path, self.device_path)
        ]
        combined_data = {} if data is None else data

        for path, partition in split_data:
            if partition is None:
                continue
            for key, value in partition.items():
                if key in combined_data and combined_data[key] != value:
                    raise ValueError(
                        f"Conflicting OMEMO storage entries in {self.storage_path} and {path}"
                    )
                combined_data[key] = value

        if data is None or any(partition is not None for _, partition in split_data):
            self._write_data(self.storage_path, combined_data)
            if self._read_data(self.storage_path) != combined_data:
                raise OSError("OMEMO storage migration verification failed.")
            for path, partition in split_data:
                if partition is not None:
                    path.unlink()
            directory_fd = os.open(self.data_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

        return combined_data

    async def _load(self, key: str):
        if key in self._data:
            return Just(self._data[key])
        return Nothing()

    async def _store(self, key: str, value: JSONType) -> None:
        async with self._write_lock:
            updated = {**self._data, key: value}
            await asyncio.to_thread(self._write_data, self.storage_path, updated)
            self._data = updated

    async def _delete(self, key: str) -> None:
        async with self._write_lock:
            if key not in self._data:
                return
            updated = {item: value for item, value in self._data.items() if item != key}
            await asyncio.to_thread(self._write_data, self.storage_path, updated)
            self._data = updated

    def _write_data(self, path: Path, data: dict[str, JSONType]) -> None:
        if path.is_symlink():
            raise ValueError(f"OMEMO storage must not be a symbolic link: {path}")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        descriptor, temporary_path = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}."
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as storage_file:
                os.fchmod(storage_file.fileno(), 0o600)
                json.dump(data, storage_file, indent=2)
                storage_file.flush()
                os.fsync(storage_file.fileno())
            os.replace(temporary_path, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


class HttprintOmemoPlugin(slixmpp_omemo.XEP_0384):
    @property
    def storage(self) -> Storage:
        return cast(HttprintXmppBot, self.xmpp).omemo_storage

    @property
    def _btbv_enabled(self) -> bool:
        return True

    async def _devices_blindly_trusted(
        self, blindly_trusted, _identifier
    ) -> None:
        devices = ", ".join(
            f"{device.bare_jid}/{device.device_id}" for device in blindly_trusted
        )
        logger.warning("New OMEMO devices trusted through BTBV: %s", devices)

    async def _prompt_manual_trust(self, manually_trusted, _identifier) -> None:
        devices = ", ".join(
            f"{device.bare_jid}/{device.device_id}" for device in manually_trusted
        )
        logger.warning("Manual OMEMO device verification required: %s", devices)
        raise TrustDecisionFailed(
            "Manual OMEMO device verification is required before sending."
        )


register_plugin(HttprintOmemoPlugin)


async def validate_download_url(url: str, require_https: bool = False):
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ValueError("Invalid download URL") from error

    allowed_schemes = ("https",) if require_https else ("http", "https")
    if (
        parsed.scheme.lower() not in allowed_schemes
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or "%" in hostname
        or hostname.lower() == "localhost"
        or hostname.lower().endswith(".localhost")
        or hostname.lower().endswith(".local")
    ):
        raise ValueError("Download URL is not allowed")

    port = port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addresses = await asyncio.to_thread(
            socket.getaddrinfo, hostname, port, 0, socket.SOCK_STREAM
        )
    except OSError as error:
        raise ValueError("Download host could not be resolved") from error

    resolved_ips = {
        ipaddress.ip_address(str(address[4][0]).split("%", 1)[0])
        for address in addresses
    }
    if not resolved_ips or any(not address.is_global for address in resolved_ips):
        raise ValueError("Download URL must resolve only to public IP addresses")

    return parsed


def decrypt_xep0454_payload(params: str, encrypted_content: bytes) -> bytes:
    params_dec = binascii.unhexlify(params)
    if len(params_dec) not in (28, 36, 44):
        raise ValueError("Invalid AES-GCM parameters")
    if len(encrypted_content) < 16:
        raise ValueError("Encrypted document is too short")

    iv, key = params_dec[:12], params_dec[12:]
    return AESGCM(key).decrypt(iv, encrypted_content, None)


def parseopt(optstr: str) -> dict:
    if not optstr:
        return {}
    options = {}
    for option in optstr.lower().split():
        match option:
            case "single" | "one":
                options["sides"] = "one-sided"
            case "long" | "2l" | "2long" | "twol" | "duplex" | "two":
                options["sides"] = "two-sided-long-edge"
            case "short" | "2s" | "2short" | "twos":
                options["sides"] = "two-sided-short-edge"
            case "a3" | "a4" | "a5":
                options["media"] = option.upper()
            case "mono" | "gray" | "black" | "bw":
                options["color"] = "false"
            case "color" | "col" | "rgb" | "cmyk":
                options["color"] = "true"
            case _:
                if option.isnumeric():
                    options["copies"] = int(option)
    return options


class HttprintXmppBot(ClientXMPP):
    omemo_storage: JsonOmemoStorage

    eme_ns = 'eu.siacs.conversations.axolotl'
    cmd_prefix = '!'

    def __init__(
        self,
        jid,
        password,
        httprint_host,
        data_dir: Optional[Path] = None,
    ):
        super().__init__(jid, password)

        self.httprint_host = httprint_host.rstrip("/")
        if data_dir is None:
            data_dir = Path(__file__).resolve().parent / "data"
        self.omemo_storage = JsonOmemoStorage(data_dir)
        self._encrypted_reply_lock = asyncio.Lock()
        self.custom_address = None
        self._reconnect_handle = None
        self.add_event_handler("session_start", self.start)
        self.add_event_handler("disconnected", self.on_disconnected)
        self.register_handler(CoroutineCallback('Messages',
            MatchXPath(f'{{{self.default_ns}}}message'),
            self.message_handler,
        ))

    def start(self, _event) -> None:
        self.send_presence()
        self.get_roster()
        logger.info("Connected to XMPP as %s", self.boundjid.bare)
        task = self.loop.create_task(
            self.log_own_omemo_fingerprint(),
            name="log-omemo-fingerprint",
        )
        task.add_done_callback(self._log_omemo_fingerprint_failure)

    async def log_own_omemo_fingerprint(self) -> None:
        plugin = cast(HttprintOmemoPlugin, self["xep_0384"])
        await plugin.get_session_manager()
        identity_key_pair = await IdentityKeyPair.get(self.omemo_storage)
        fingerprint = hashlib.sha256(
            bytes(identity_key_pair.identity_key)
        ).hexdigest().upper()
        readable_fingerprint = " ".join(
            fingerprint[index : index + 4] for index in range(0, len(fingerprint), 4)
        )
        logger.info("OMEMO identity key SHA-256 fingerprint: %s", readable_fingerprint)

    @staticmethod
    def _log_omemo_fingerprint_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Could not initialize the OMEMO identity fingerprint at startup",
                exc_info=(type(error), error, error.__traceback__),
            )

    def on_disconnected(self, _event) -> None:
        if self._reconnect_handle is not None:
            logger.warning("Reconnect already scheduled; ignoring duplicate disconnect")
            return
        if self.is_connecting():
            logger.warning("Connection attempt already in progress; skipping reconnect")
            return
        logger.warning("XMPP disconnected; reconnecting in %s seconds", RECONNECT_DELAY)
        self._reconnect_handle = self.loop.call_later(
            RECONNECT_DELAY, self._reconnect
        )

    def _reconnect(self) -> None:
        self._reconnect_handle = None
        if self.is_connected() or self.is_connecting():
            return
        if self.custom_address is None:
            self.connect()
        else:
            self.connect(*self.custom_address)

    async def message_handler(self, msg: StanzaBase) -> None:
        if not isinstance(msg, Message):
            return None

        mto = msg['from']
        mtype = msg['type']

        if mtype not in ('chat', 'normal'):
            return None
        mtype = cast(Literal["chat", "normal"], mtype)

        message_body = msg['body'] or ""
        plugin = cast(HttprintOmemoPlugin, self['xep_0384'])
        reply: str
        reply_encrypted = False
        if not plugin.is_encrypted(msg):
            attachment_url = msg["oob"]["url"] or ""
            filename_hint = msg["oob"]["desc"] or None
            if not attachment_url:
                match = re.fullmatch(r"(https?://[^\s]+)", message_body)
                if not match:
                    return None
                attachment_url = match.group(1)
                options_text = message_body.replace(attachment_url, " ")
            else:
                options_text = message_body
            try:
                filename, content = await self.download_attachment(
                    attachment_url, filename_hint=filename_hint
                )
                logger.debug(
                    "Attachment download completed (%d bytes)",
                    len(content),
                )
                reply = await self.upload_attachment(
                    filename, content, parseopt(options_text)
                )
                logger.debug(
                    "Attachment upload completed (%d bytes)",
                    len(content),
                )
            except (httpx.HTTPError, OSError, ValueError) as error:
                logger.warning("Attachment upload failed: %s", error)
                reply = (
                    "🛑 An error occurred while downloading or uploading the "
                    "attachment. Please try again later."
                )
        else:
            if not message_body:
                return None

            reply_encrypted = True
            try:
                decrypted_msg, _ = await plugin.decrypt_message(msg)
                logger.debug("OMEMO message decryption completed")
                body = decrypted_msg["body"]
                if not body:
                    return None

                match = re.fullmatch(
                    r"aesgcm://([^#]+)#([0-9A-Fa-f]+)", body
                )
                if not match:
                    return None

                base_url, params = match.groups()
                http_url = f"https://{base_url}"
                filename, encrypted_content = await self.download_attachment(
                    http_url, require_https=True, max_size=MAX_FILE_SIZE + 16
                )
                logger.debug(
                    "Encrypted attachment download completed (%d bytes)",
                    len(encrypted_content),
                )
                try:
                    content = decrypt_xep0454_payload(params, encrypted_content)
                except (
                    binascii.Error,
                    InvalidTag,
                    UnicodeDecodeError,
                    ValueError,
                ) as error:
                    logger.warning(
                        "Encrypted attachment could not be decoded: %s",
                        error,
                    )
                    reply = (
                        "❌ Unable to decrypt the file. Check that the attachment "
                        "is intact and try again."
                    )
                    content = None
                else:
                    logger.debug(
                        "AES-GCM file decryption completed (%d bytes)",
                        len(content),
                    )

                if content is not None:
                    reply = await self.upload_attachment(
                        filename, content, parseopt("")
                    )
                    logger.debug(
                        "Decrypted attachment upload completed (%d bytes)",
                        len(content),
                    )

            except NoSession:
                reply = "Error: Message uses an encrypted session I don't know about."
                reply_encrypted = False

            except SenderDistrusted:
                reply = "Error: The sender's OMEMO device is not trusted."
                reply_encrypted = False

            except StillUndecided:
                reply = "Error: Verify the sender's OMEMO device before retrying."
                reply_encrypted = False

            except MessageNotForUs:
                logger.info("Ignoring encrypted message that was not addressed to this device")
                return None

            except SenderNotFound:
                reply = "Error: Could not verify the sender's OMEMO device."
                reply_encrypted = False

            except (IqError, IqTimeout):
                reply = (
                    "Error: Could not retrieve OMEMO information from the XMPP server."
                )
                reply_encrypted = False

            except (
                httpx.HTTPError,
                OSError,
                ValueError,
            ) as error:
                logger.warning("Encrypted attachment processing failed: %s", error)
                reply = (
                    "🛑 An error occurred while verifying or uploading the file. "
                    "Please try again later."
                )

        await self.send_reply(mto, mtype, reply, encrypted=reply_encrypted)
        logger.info("%s", reply)

        return None

    async def download_attachment(
        self,
        url: str,
        require_https: bool = False,
        max_size: int = MAX_FILE_SIZE,
        filename_hint: Optional[str] = None,
    ):
        parsed = await validate_download_url(url, require_https=require_https)
        filename = os.path.basename(unquote(parsed.path).replace("\\", "/"))
        if not filename:
            filename = os.path.basename(
                unquote((filename_hint or "").replace("\\", "/"))
            )
        if not filename:
            filename = "attachment"
        filename = re.sub(r"[\x00-\x1f\x7f]", "_", filename)

        content = bytearray()
        request_url = parsed._replace(fragment="").geturl()
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            async with client.stream("GET", request_url) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError as error:
                        raise ValueError("Invalid content length") from error
                    if declared_size < 0:
                        raise ValueError("Invalid content length")
                    if declared_size > max_size:
                        raise ValueError("Attachment exceeds the configured size limit")

                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > max_size:
                        raise ValueError("Attachment exceeds the configured size limit")

        logger.info("Attachment %s received", filename)
        return filename, bytes(content)

    async def upload_attachment(
        self, filename: str, content: bytes, options: Optional[dict] = None
    ) -> str:
        url = f"{self.httprint_host.rstrip('/')}/api/upload"
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        async with httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            trust_env=False,
        ) as client:
            logger.debug("HTTP POST /api/upload started (%d file bytes)", len(content))
            try:
                response = await client.post(
                    url,
                    files={"file": (filename, content, content_type)},
                    params=options or {},
                )
            except httpx.HTTPError as error:
                logger.warning("HTTP POST /api/upload failed: %s", error)
                raise

            logger.debug(
                "HTTP POST /api/upload returned %d (%d file bytes)",
                response.status_code,
                len(content),
            )
            if response.is_error:
                try:
                    error_body = response.json()
                except ValueError:
                    error_body = None

                if isinstance(error_body, dict):
                    detail = error_body.get("message") or error_body.get("error")
                else:
                    detail = None
                if not isinstance(detail, str) or not detail.strip():
                    detail = response.text.strip()[:1000]
                if not detail:
                    detail = "The server did not provide any details."

                logger.error(
                    "Upload API rejected %s with HTTP %s: %s",
                    filename,
                    response.status_code,
                    detail,
                )
                result = {"error": True, "message": detail}
            else:
                response.raise_for_status()
                result = response.json()
                if not isinstance(result, dict):
                    raise ValueError("Unexpected upload response format")

        icon = "❌" if result.get("error") else "✅"
        message = result.get("message") or "Upload completed"
        return f"{icon} {message}"


    async def send_reply(
        self,
        mto: JID,
        mtype: Literal["chat", "normal"],
        body: str,
        *,
        encrypted: bool = False,
    ) -> None:
        msg = self.make_message(mto=mto, mtype=mtype)
        msg["body"] = body
        if not encrypted:
            msg.send()
            return

        try:
            async with self._encrypted_reply_lock:
                encrypted_msg, errors = await cast(
                    HttprintOmemoPlugin, self["xep_0384"]
                ).encrypt_message(
                    msg, mto
                )
        except (StillUndecided, TrustDecisionFailed):
            await self.send_reply(
                mto, mtype,
                "Cannot send an encrypted reply until the recipient's OMEMO devices are verified."
            )
            return
        except NoEligibleDevices:
            await self.send_reply(
                mto, mtype,
                "Cannot send an encrypted reply because no eligible recipient device is available."
            )
            return
        except (IqError, IqTimeout):
            await self.send_reply(
                mto, mtype,
                "An error occurred while fetching information on a recipient."
            )
            return

        for error in errors:
            logger.warning(
                "OMEMO encryption issue for %s device %s (%s): %s",
                error.bare_jid,
                error.device_id,
                error.namespace,
                error.exception,
            )

        if encrypted_msg is None:
            await self.send_reply(
                mto, mtype, "Could not prepare an encrypted reply."
            )
            return

        namespaces = cast(
            HttprintOmemoPlugin, self["xep_0384"]
        ).is_encrypted(encrypted_msg)
        if self.eme_ns in namespaces:
            encrypted_msg["eme"]["namespace"] = self.eme_ns
            encrypted_msg["eme"]["name"] = cast(
                XEP_0380, self["xep_0380"]
            ).mechanisms[self.eme_ns]
        encrypted_msg.send()
















async def run_xmpp(
    jid: str, password: str, httprint_host: str, data_dir: Path
) -> None:
    xmpp = HttprintXmppBot(jid, password, httprint_host, data_dir)
    xmpp.register_plugin("xep_0030")
    xmpp.register_plugin("xep_0199")
    xmpp.register_plugin("xep_0066")
    xmpp.register_plugin("xep_0380")
    xmpp.register_plugin("xep_0384")

    try:
        await xmpp.connect()
    except OSError:
        logger.exception("Initial XMPP connection failed")
        xmpp.on_disconnected("initial connection failed")
    await asyncio.Event().wait()


if __name__ == '__main__':
    log_level = os.environ.get("LOG_LEVEL", "INFO")
    logging.basicConfig(level=log_level, format="%(levelname)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.addFilter(LibraryLogFilter())

    HTTPRINT_HOST = os.environ.get("HTTPRINT_HOST", "http://httprint:7777")
    XMPP_JID = os.environ.get("XMPP_JID", os.environ.get("XMPP_USERNAME", ""))
    XMPP_PASSWORD = os.environ.get("XMPP_PASSWORD", "")

    if not XMPP_JID or not XMPP_PASSWORD:
        raise ValueError("XMPP_JID and XMPP_PASSWORD must be configured")

    data_dir = Path(
        os.environ.get(
            "OMEMO_DATA_DIR",
            Path(__file__).resolve().parent / "data",
        )
    )
    asyncio.run(run_xmpp(XMPP_JID, XMPP_PASSWORD, HTTPRINT_HOST, data_dir))
