from __future__ import annotations

import _bootstrap  # noqa: F401

import asyncio
import base64
import hashlib
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_bridge.ilink_client import ILinkClient, ILinkClientConfig
from wechat_bridge.media import (
    DEFAULT_CDN_BASE_URL,
    MediaError,
    WeChatMediaManager,
    _decrypt_aes_ecb,
    _encrypt_aes_ecb,
)
from wechat_bridge.models import Credentials, MessageItem, SendStatus
from wechat_bridge.security import CredentialStore


BASE = "https://ilinkai.weixin.qq.com"
CDN = "https://novac2c.cdn.weixin.qq.com"
PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]
KEY = bytes(range(16))
PLAINTEXT = bytes.fromhex("00112233445566778899aabbccddeeff")
CIPHERTEXT = bytes.fromhex(
    "69c4e0d86a7b0430d8cdb78070b4c55a954f64f2e4e86e9eee82d20216684899"
)


def public_resolver(host: str, port: int):
    return PUBLIC_DNS


def private_resolver(host: str, port: int):
    return [(2, 1, 6, "", ("10.0.0.8", port))]


def response(value, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=value)


def image_item(media: dict, *, aeskey: str | None = None) -> MessageItem:
    reference = {"media": media}
    if aeskey is not None:
        reference["aeskey"] = aeskey
    return MessageItem.from_dict({"type": 2, "image_item": reference})


def file_item(media: dict, *, file_name: str = "document.bin") -> MessageItem:
    return MessageItem.from_dict(
        {"type": 4, "file_item": {"media": media, "file_name": file_name, "len": "16"}}
    )


def video_item(media: dict) -> MessageItem:
    return MessageItem.from_dict({"type": 5, "video_item": {"media": media, "video_size": 16}})


@asynccontextmanager
async def manager_for(
    handler,
    *,
    max_bytes: int = 20 * 1024 * 1024,
    resolver=public_resolver,
    allowed_upload_roots=(),
):
    with tempfile.TemporaryDirectory() as temp:
        store = CredentialStore(temp)
        store.save(Credentials("bot-secret", "bot-1", "user-1", BASE))
        transport = httpx.MockTransport(handler)
        config = ILinkClientConfig(resolver=resolver)
        async with ILinkClient(config, transport=transport, credential_store=store) as client:
            yield WeChatMediaManager(
                client,
                max_bytes=max_bytes,
                resolver=resolver,
                allowed_upload_roots=allowed_upload_roots,
            )


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, started: asyncio.Event | None = None, release=None):
        self.chunks = chunks
        self.started = started
        self.release = release

    async def __aiter__(self):
        if self.started is not None:
            self.started.set()
        for chunk in self.chunks:
            yield chunk
        if self.release is not None:
            await self.release.wait()


class CryptoTests(unittest.TestCase):
    def test_aes_128_ecb_pkcs7_known_vector_and_roundtrip(self):
        self.assertEqual(_encrypt_aes_ecb(PLAINTEXT, KEY), CIPHERTEXT)
        self.assertEqual(_decrypt_aes_ecb(CIPHERTEXT, KEY), PLAINTEXT)
        self.assertEqual(_decrypt_aes_ecb(_encrypt_aes_ecb(b"hello", KEY), KEY), b"hello")


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_upload_json_ciphertext_and_dns_pinning(self):
        calls = []
        plaintext = b"hello media"

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path.endswith("/getuploadurl"):
                return response({"ret": 0, "upload_param": "opaque/upload+param"})
            if request.url.path == "/c2c/upload":
                return httpx.Response(200, headers={"x-encrypted-param": "download-secret"})
            raise AssertionError("unexpected request")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "payload.bin"
            path.write_bytes(plaintext)
            with patch("wechat_bridge.media.secrets.token_hex", return_value="ab" * 16), patch(
                "wechat_bridge.media.secrets.token_bytes", return_value=KEY
            ):
                async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                    uploaded = await manager.upload_file("user-2", path)

            self.assertEqual(uploaded.filekey, "ab" * 16)
            self.assertEqual(uploaded.encrypt_query_param, "download-secret")
            self.assertEqual(uploaded.aeskey, KEY.hex())
            self.assertEqual(uploaded.size, len(plaintext))
            self.assertEqual(uploaded.encrypted_size, 16)
            self.assertNotIn(KEY.hex(), repr(uploaded))
            self.assertNotIn("download-secret", repr(uploaded))

            self.assertEqual(len(calls), 2)
            api_request, cdn_request = calls
            self.assertEqual(api_request.url.path, "/ilink/bot/getuploadurl")
            self.assertEqual(
                json.loads(api_request.content),
                {
                    "filekey": "ab" * 16,
                    "media_type": 3,
                    "to_user_id": "user-2",
                    "rawsize": len(plaintext),
                    "rawfilemd5": hashlib.md5(plaintext).hexdigest(),
                    "filesize": 16,
                    "no_need_thumb": True,
                    "aeskey": KEY.hex(),
                    "base_info": {
                        "channel_version": "2.4.10",
                        "bot_agent": "telegram-muse-bridge/1.0",
                    },
                },
            )
            self.assertEqual(cdn_request.method, "POST")
            self.assertEqual(cdn_request.url.host, "93.184.216.34")
            self.assertEqual(cdn_request.headers["Host"], "novac2c.cdn.weixin.qq.com")
            self.assertEqual(cdn_request.extensions["sni_hostname"], "novac2c.cdn.weixin.qq.com")
            self.assertEqual(cdn_request.headers["Content-Type"], "application/octet-stream")
            self.assertEqual(cdn_request.content, _encrypt_aes_ecb(plaintext, KEY))
            self.assertEqual(
                dict(cdn_request.url.params),
                {"encrypted_query_param": "opaque/upload+param", "filekey": "ab" * 16},
            )

    async def test_upload_requires_encrypted_param_header(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/getuploadurl"):
                return response({"upload_param": "opaque"})
            return httpx.Response(200)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "payload.bin"
            path.write_bytes(b"data")
            async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                with self.assertRaises(MediaError) as raised:
                    await manager.upload_file("user", path)
            self.assertIn("x-encrypted-param", str(raised.exception))

    async def test_upload_rejects_voice_and_oversized_local_file(self):
        calls = []

        def handler(request):
            calls.append(request)
            return response({})

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "payload.bin"
            path.write_bytes(b"12345")
            async with manager_for(handler, max_bytes=4, allowed_upload_roots=(temp,)) as manager:
                with self.assertRaises(MediaError):
                    await manager.upload_file("user", path, media_type="voice")
                with self.assertRaises(MediaError) as raised:
                    await manager.upload_file("user", path)
            self.assertEqual(raised.exception.kind, "file_too_large")
            self.assertEqual(calls, [])

    async def test_upload_rejects_symlink(self):
        calls = []

        def handler(request):
            calls.append(request)
            return response({})

        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "target.bin"
            target.write_bytes(b"secret")
            link = Path(temp) / "link.bin"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlink creation is not permitted")
            async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                with self.assertRaises(MediaError):
                    await manager.upload_file("user", link)
            self.assertEqual(calls, [])


class SendTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_file_upload_then_exactly_one_structured_media_request(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path.endswith("/getuploadurl"):
                return response({"upload_param": "upload-param"})
            if request.url.path == "/c2c/upload":
                return httpx.Response(200, headers={"x-encrypted-param": "download-param"})
            if request.url.path.endswith("/sendmessage"):
                return response({"ret": 0, "message_id": 18446744073709551615})
            raise AssertionError("unexpected request")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.bin"
            path.write_bytes(b"abc")
            with patch("wechat_bridge.media.secrets.token_hex", return_value="cd" * 16), patch(
                "wechat_bridge.media.secrets.token_bytes", return_value=KEY
            ):
                async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                    result = await manager.send_file(
                        "user-2",
                        path,
                        context_token="context-secret",
                        client_id="client-1",
                    )

            self.assertEqual(result.status, SendStatus.DELIVERED)
            self.assertEqual(result.message_id, "18446744073709551615")
            send_calls = [call for call in calls if call.url.path.endswith("/sendmessage")]
            self.assertEqual(len(send_calls), 1)
            body = json.loads(send_calls[0].content)
            self.assertEqual(
                body["msg"]["item_list"],
                [
                    {
                        "type": 4,
                        "file_item": {
                            "media": {
                                "encrypt_query_param": "download-param",
                                "aes_key": base64.b64encode(KEY).decode("ascii"),
                                "encrypt_type": 1,
                            },
                            "file_name": "report.bin",
                            "len": "3",
                        },
                    }
                ],
            )
            self.assertEqual(body["msg"]["client_id"], "client-1")
            self.assertEqual(body["msg"]["context_token"], "context-secret")
            self.assertNotIn("context-secret", repr(result))

    async def test_caption_is_in_the_single_request_not_a_second_caption_request(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/getuploadurl"):
                return response({"upload_param": "upload-param"})
            if request.url.path == "/c2c/upload":
                return httpx.Response(200, headers={"x-encrypted-param": "download-param"})
            return response({"ret": 0})

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.bin"
            path.write_bytes(b"abc")
            async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                result = await manager.send_file(
                    "user",
                    path,
                    "caption",
                    context_token="context",
                    client_id="client-1",
                )
            self.assertEqual(result.status, SendStatus.DELIVERED)
            send_requests = [
                request for request in requests if request.url.path.endswith("/sendmessage")
            ]
            self.assertEqual(len(send_requests), 1)
            items = json.loads(send_requests[0].content)["msg"]["item_list"]
            self.assertEqual(items[0], {"type": 1, "text_item": {"text": "caption"}})
            self.assertEqual(items[1]["type"], 4)

    async def test_media_send_proto3_message_id_without_ret_and_fail_closed_cases(self):
        cases = [
            ({"message_id": 7412345678901234567}, SendStatus.DELIVERED, "7412345678901234567"),
            ({"message_id": "7412345678901234567", "errmsg": ""}, SendStatus.DELIVERED, "7412345678901234567"),
            ({}, SendStatus.DELIVERED, None),
            ({"message_id": "0"}, SendStatus.UNCERTAIN, None),
            ({"message_id": "7412345678901234567", "errmsg": "blocked"}, SendStatus.UNCERTAIN, None),
            ({"unexpected": "field"}, SendStatus.UNCERTAIN, None),
        ]
        for payload, expected_status, expected_mid in cases:
            with self.subTest(payload=payload):
                def handler(request: httpx.Request, body=payload) -> httpx.Response:
                    if request.url.path.endswith("/getuploadurl"):
                        return response({"upload_param": "upload-param"})
                    if request.url.path == "/c2c/upload":
                        return httpx.Response(200, headers={"x-encrypted-param": "download-param"})
                    if request.url.path.endswith("/sendmessage"):
                        return response(body)
                    raise AssertionError("unexpected request")

                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "report.bin"
                    path.write_bytes(b"abc")
                    async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                        result = await manager.send_file(
                            "user-2",
                            path,
                            context_token="context-secret",
                            client_id="client-1",
                        )
                self.assertEqual(result.status, expected_status)
                self.assertEqual(result.message_id, expected_mid)
                if expected_status == SendStatus.DELIVERED:
                    self.assertEqual(result.ret, 0)
                    self.assertEqual(result.errcode, 0)
                else:
                    self.assertEqual(result.reason, "server omitted delivery status")


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_encrypted_file_roundtrip_and_malicious_filename_containment(self):
        uploaded_ciphertext = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path.endswith("/getuploadurl"):
                return response({"upload_param": "upload-param"})
            if request.method == "POST" and request.url.path == "/c2c/upload":
                uploaded_ciphertext.append(request.content)
                return httpx.Response(200, headers={"x-encrypted-param": "download-param"})
            if request.method == "GET":
                return httpx.Response(200, content=uploaded_ciphertext[0])
            raise AssertionError("unexpected request")

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source.bin"
            source.write_bytes(PLAINTEXT)
            destination = Path(temp) / "downloads"
            async with manager_for(handler, allowed_upload_roots=(temp,)) as manager:
                uploaded = await manager.upload_file("user", source)
                item = file_item(
                    {
                        "encrypt_query_param": uploaded.encrypt_query_param,
                        # File/video commonly carry base64(raw hex key), not base64(raw key).
                        "aes_key": base64.b64encode(
                            uploaded.aeskey.encode("ascii")
                        ).decode("ascii"),
                        "encrypt_type": 1,
                    },
                    file_name="../../escape.txt",
                )
                saved = await manager.download_item(item, destination)

            self.assertEqual(saved.parent, destination)
            self.assertRegex(saved.name, r"^[0-9a-f]{32}\.bin$")
            self.assertEqual(saved.read_bytes(), PLAINTEXT)
            self.assertFalse((Path(temp) / "escape.txt").exists())
            self.assertEqual(list(destination.iterdir()), [saved])

    async def test_inbound_image_raw_hex_key_is_preferred(self):
        def handler(request):
            return httpx.Response(200, content=CIPHERTEXT)

        item = image_item(
            {
                "full_url": CDN + "/c2c/download?encrypted_query_param=image",
                "aes_key": "deliberately-invalid-but-not-preferred",
            },
            aeskey=KEY.hex(),
        )
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                saved = await manager.download_item(item, Path(temp) / "downloads")
            self.assertEqual(saved.read_bytes(), PLAINTEXT)

    async def test_video_download(self):
        def handler(request):
            return httpx.Response(200, content=CIPHERTEXT)

        item = video_item(
            {
                "encrypt_query_param": "video-param",
                "aes_key": base64.b64encode(KEY).decode("ascii"),
            }
        )
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                saved = await manager.download_item(item, Path(temp) / "downloads")
            self.assertEqual(saved.read_bytes(), PLAINTEXT)

    async def test_plain_image_fallback_uses_encoded_cdn_download_url(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"plain image")

        item = image_item({"encrypt_query_param": "a/b+c"})
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                saved = await manager.download_item(item, Path(temp) / "downloads")
            self.assertEqual(saved.read_bytes(), b"plain image")
            self.assertEqual(calls[0].url.path, "/c2c/download")
            self.assertEqual(dict(calls[0].url.params), {"encrypted_query_param": "a/b+c"})
            self.assertEqual(calls[0].headers["Host"], "novac2c.cdn.weixin.qq.com")

    async def test_ssrf_and_private_dns_are_rejected_before_transport(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"should not be read")

        unsafe_urls = [
            "http://novac2c.cdn.weixin.qq.com/c2c/download",
            "https://evil.test/download",
            "https://novac2c.cdn.weixin.qq.com:444/download",
            "https://user:pass@novac2c.cdn.weixin.qq.com/download",
            "https://novac2c.cdn.weixin.qq.com/download#fragment",
            "https://novac2c.cdn.weixin.qq.com/download#",
            "https://novac2c.cdn.weixin.qq.com.evil.test/download",
        ]
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                for url in unsafe_urls:
                    with self.subTest(url=url), self.assertRaises(MediaError) as raised:
                        await manager.download_item(
                            image_item({"full_url": url}), Path(temp) / "downloads"
                        )
                    self.assertEqual(raised.exception.kind, "security")
            async with manager_for(handler, resolver=private_resolver) as manager:
                with self.assertRaises(MediaError) as raised:
                    await manager.download_item(
                        image_item({"full_url": CDN + "/c2c/download"}),
                        Path(temp) / "downloads",
                    )
                self.assertEqual(raised.exception.kind, "security")
            self.assertEqual(calls, [])

    async def test_redirect_is_rejected_and_not_followed(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(302, headers={"Location": "https://evil.test/redirected"})

        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                with self.assertRaises(MediaError) as raised:
                    await manager.download_item(
                        image_item({"full_url": CDN + "/c2c/download"}),
                        Path(temp) / "downloads",
                    )
            self.assertEqual(raised.exception.kind, "redirect")
            self.assertEqual(len(calls), 1)
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_streamed_response_size_cap_and_declared_length_cap(self):
        def chunked_handler(request):
            return httpx.Response(200, stream=ChunkStream([b"ab", b"cde"]))

        def declared_handler(request):
            return httpx.Response(200, content=b"12345")

        with tempfile.TemporaryDirectory() as temp:
            for handler in (chunked_handler, declared_handler):
                with self.subTest(handler=handler.__name__):
                    async with manager_for(handler, max_bytes=4) as manager:
                        with self.assertRaises(MediaError) as raised:
                            await manager.download_item(
                                image_item({"full_url": CDN + "/c2c/download"}),
                                Path(temp) / "downloads",
                            )
                        self.assertEqual(raised.exception.kind, "response_too_large")
                    self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_invalid_aes_keys_are_rejected_before_transport(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, content=CIPHERTEXT)

        invalid_keys = [
            "not base64!",
            base64.b64encode(b"x" * 15).decode("ascii"),
            base64.b64encode(b"z" * 32).decode("ascii"),
        ]
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                for key in invalid_keys:
                    with self.subTest(key=key), self.assertRaises(MediaError):
                        await manager.download_item(
                            image_item(
                                {
                                    "full_url": CDN + "/c2c/download",
                                    "aes_key": key,
                                }
                            ),
                            Path(temp) / "downloads",
                        )
                with self.assertRaises(MediaError):
                    await manager.download_item(
                        image_item(
                            {"full_url": CDN + "/c2c/download"}, aeskey="00" * 15
                        ),
                        Path(temp) / "downloads",
                    )
            self.assertEqual(calls, [])

    async def test_invalid_ciphertext_length_and_padding_are_rejected(self):
        invalid_padding_encryptor = Cipher(algorithms.AES(KEY), modes.ECB()).encryptor()
        invalid_padding = invalid_padding_encryptor.update(b"123456789012345\x00")
        invalid_padding += invalid_padding_encryptor.finalize()
        invalid_ciphertexts = [
            b"",
            b"x" * 15,
            invalid_padding,
        ]

        with tempfile.TemporaryDirectory() as temp:
            for ciphertext in invalid_ciphertexts:
                with self.subTest(length=len(ciphertext)):
                    async with manager_for(
                        lambda request: httpx.Response(200, content=ciphertext)
                    ) as manager:
                        with self.assertRaises(MediaError):
                            await manager.download_item(
                                image_item(
                                    {
                                        "full_url": CDN + "/c2c/download",
                                        "aes_key": base64.b64encode(KEY).decode("ascii"),
                                    }
                                ),
                                Path(temp) / "downloads",
                            )
                    self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_voice_download_is_unsupported(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"voice")

        item = MessageItem.from_dict(
            {
                "type": 3,
                "voice_item": {
                    "media": {
                        "full_url": CDN + "/c2c/download",
                        "aes_key": base64.b64encode(KEY).decode("ascii"),
                    }
                },
            }
        )
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                with self.assertRaises(MediaError) as raised:
                    await manager.download_item(item, Path(temp) / "downloads")
            self.assertIn("voice", str(raised.exception))
            self.assertEqual(calls, [])

    async def test_pre_cancelled_download_does_not_start_transport(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, content=b"image")

        abort = asyncio.Event()
        abort.set()
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                with self.assertRaises(asyncio.CancelledError):
                    await manager.download_item(
                        image_item({"full_url": CDN + "/c2c/download"}),
                        Path(temp) / "downloads",
                        abort_signal=abort,
                    )
            self.assertEqual(calls, [])
            self.assertEqual(list(Path(temp).iterdir()), [])

    async def test_in_flight_cancellation_closes_stream_without_writing(self):
        started = asyncio.Event()
        release = asyncio.Event()

        def handler(request):
            return httpx.Response(200, stream=ChunkStream([b"partial"], started=started, release=release))

        abort = asyncio.Event()
        with tempfile.TemporaryDirectory() as temp:
            async with manager_for(handler) as manager:
                task = asyncio.create_task(
                    manager.download_item(
                        image_item({"full_url": CDN + "/c2c/download"}),
                        Path(temp) / "downloads",
                        abort_signal=abort,
                    )
                )
                await asyncio.wait_for(started.wait(), 1)
                abort.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 1)
            self.assertEqual(list(Path(temp).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
