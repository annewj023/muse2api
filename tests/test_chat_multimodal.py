"""Offline tests for multimodal inputs on muse-spark (chat completions & responses)."""
import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = tempfile.TemporaryDirectory(prefix="muse-chat-mm-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="test-only")

import app  # noqa: E402
from config import Config  # noqa: E402
from engine import MuseEngine  # noqa: E402
from store import Store  # noqa: E402
from test_media_delete import Client  # noqa: E402

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
    b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
WAV_BYTES = (
    b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
)
PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"

PNG_DATA = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
WAV_B64 = base64.b64encode(WAV_BYTES).decode()
PDF_DATA = "data:application/pdf;base64," + base64.b64encode(PDF_BYTES).decode()


class QuerySafeClient(Client):
    async def post_json(self, path: str, payload: dict):
        return await self.request(
            "POST",
            path,
            body=json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
        )


class ChatMultimodalTests(unittest.TestCase):
    def setUp(self):
        self.orig_store = app.store
        self.tmp = tempfile.TemporaryDirectory(prefix="muse-chat-mm-case-")
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        app.store = Store(cfg)
        app.store.accounts = []
        app.store.add_account({"hatch_sess": "fixture"}, "acc-1")

    def tearDown(self):
        app.store = self.orig_store
        self.tmp.cleanup()

    def test_chat_completions_multimodal_inline_and_top_level(self):
        seen = []

        def fake_stream(cookies, prompt, expires, timeout, account_id=None, reference_images=None):
            seen.append({"prompt": prompt, "refs": reference_images})
            yield "识别完成"

        payload = {
            "model": "muse-spark",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "分析这些附件"},
                        {"type": "image_url", "image_url": {"url": PNG_DATA}},
                        {"type": "input_audio", "input_audio": {"data": WAV_B64, "format": "wav"}},
                    ],
                }
            ],
            "files": [{"url": PDF_DATA}],
            "stream": False,
        }

        async def run():
            async with QuerySafeClient(app.app, {"Authorization": "Bearer test-only"}) as client:
                with patch.object(app, "safe_chat_stream", side_effect=fake_stream):
                    r = await client.post_json("/v1/chat/completions", payload)
                    self.assertEqual(r.status_code, 200, r.body)
                    self.assertEqual(r.json()["choices"][0]["message"]["content"], "识别完成")

        asyncio.run(run())
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]["refs"]), 3)
        self.assertTrue(seen[0]["refs"][0].startswith("data:image/png;base64,"))
        self.assertTrue(seen[0]["refs"][1].startswith("data:audio/wav;base64,"))
        self.assertTrue(seen[0]["refs"][2].startswith("data:application/pdf;base64,"))
        self.assertIn("附件对照", seen[0]["prompt"])

    def test_responses_api_multimodal_and_text_only_compat(self):
        seen = []

        def fake_text_only(cookies, prompt, expires, timeout, account_id=None):
            seen.append({"kind": "text", "prompt": prompt})
            yield "纯文本响应"

        def fake_mm(cookies, prompt, expires, timeout, account_id=None, reference_images=None):
            seen.append({"kind": "mm", "prompt": prompt, "refs": reference_images})
            yield "多模态响应"

        async def run():
            async with QuerySafeClient(app.app, {"Authorization": "Bearer test-only"}) as client:
                with patch.object(app, "safe_chat_stream", side_effect=fake_text_only):
                    r1 = await client.post_json("/v1/responses", {"model": "muse-spark", "input": "hello"})
                    self.assertEqual(r1.status_code, 200, r1.body)
                with patch.object(app, "safe_chat_stream", side_effect=fake_mm):
                    r2 = await client.post_json(
                        "/v1/responses",
                        {
                            "model": "muse-spark",
                            "input": [
                                {"type": "input_text", "text": "看图说话"},
                                {"type": "input_image", "image_url": PNG_DATA},
                            ],
                        },
                    )
                    self.assertEqual(r2.status_code, 200, r2.body)
                    self.assertEqual(r2.json()["output"][0]["content"][0]["text"], "多模态响应")

        asyncio.run(run())
        self.assertEqual(seen[0]["kind"], "text")
        self.assertEqual(len(seen[1]["refs"]), 1)

    def test_chat_rejects_over_10_attachments_and_private_url(self):
        too_many = {
            "model": "muse-spark",
            "messages": [{"role": "user", "content": "test"}],
            "images": [PNG_DATA] * 11,
        }
        private_url = {
            "model": "muse-spark",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "http://127.0.0.1:18610/v1/media/a.png"}},
                    ],
                }
            ],
        }

        async def run():
            async with QuerySafeClient(app.app, {"Authorization": "Bearer test-only"}) as client:
                r1 = await client.post_json("/v1/chat/completions", too_many)
                self.assertEqual(r1.status_code, 400)
                r2 = await client.post_json("/v1/chat/completions", private_url)
                self.assertEqual(r2.status_code, 400)

        asyncio.run(run())

    def test_engine_chat_stream_attaches_and_cleans_up_temp_dir(self):
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        eng = MuseEngine(cfg)
        upload_dir = tempfile.mkdtemp(prefix="muse2api-refs-", dir=self.tmp.name)
        polls = iter([(0, "", True), (1, "hello", False), (1, "hello", False), (1, "hello", False), (1, "hello", False)])

        with patch.object(eng, "ensure_page"), \
                patch.object(eng, "reset_thread") as reset_mock, \
                patch.object(eng, "_attach_images", return_value={"dir": upload_dir, "hashes": set()}) as attach_mock, \
                patch.object(eng, "_poll_chat", side_effect=lambda: next(polls)), \
                patch.object(eng, "_send", return_value="clicked"), \
                patch("engine.time.sleep", return_value=None):
            chunks = list(eng.chat_stream({"hatch_sess": "x"}, "hi", reference_images=[PNG_DATA]))

        self.assertEqual(chunks, ["hello"])
        reset_mock.assert_called_once_with(for_chat=False)
        attach_mock.assert_called_once_with([PNG_DATA])
        self.assertFalse(os.path.exists(upload_dir))

    def test_chat_completions_extracts_message_level_and_alias_media(self):
        seen = []

        def fake_stream(cookies, prompt, expires, timeout, account_id=None, reference_images=None):
            seen.append({"prompt": prompt, "refs": reference_images})
            yield "ok"

        payload = {
            "model": "muse-spark",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "分析视频@视频1"},
                        {"type": "inline_data", "inline_data": {"mime_type": "image/png", "data": base64.b64encode(PNG_BYTES).decode()}},
                    ],
                    "audios": [WAV_B64],
                }
            ],
            "file": PDF_DATA,
            "stream": False,
        }

        async def run():
            async with QuerySafeClient(app.app, {"Authorization": "Bearer test-only"}) as client:
                with patch.object(app, "safe_chat_stream", side_effect=fake_stream):
                    r = await client.post_json("/v1/chat/completions", payload)
                    self.assertEqual(r.status_code, 200, r.body)

        asyncio.run(run())
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(seen[0]["refs"]), 3)
        self.assertIn("[图1] 是第 1 个附件（图片）", seen[0]["prompt"])
        self.assertIn("@图N/@图片N/@视频N", seen[0]["prompt"])

    def test_chat_stream_reuses_thread_when_text_only(self):
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        eng = MuseEngine(cfg)
        polls = iter([(0, "", True), (1, "ok", False), (1, "ok", False), (1, "ok", False), (1, "ok", False)])
        with patch.object(eng, "ensure_page"), \
                patch.object(eng, "reset_thread") as reset_mock, \
                patch.object(eng, "_clear_attachments"), \
                patch.object(eng, "_poll_chat", side_effect=lambda: next(polls)), \
                patch.object(eng, "_send", return_value="clicked"), \
                patch("engine.time.sleep", return_value=None):
            chunks = list(eng.chat_stream({"hatch_sess": "x"}, "hello"))
        self.assertEqual(chunks, ["ok"])
        reset_mock.assert_called_once_with(for_chat=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
