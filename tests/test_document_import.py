"""Offline tests for Cookie parsing, Windows defaults, and document batch import."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = tempfile.TemporaryDirectory(prefix="muse-doc-import-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="test-only")

import app  # noqa: E402
from config import Config  # noqa: E402
from store import Store  # noqa: E402
from test_media_delete import Client  # noqa: E402


class MultipartClient(Client):
    async def request(self, method, path, body=b"", headers=None):
        clean_path, _, qs = path.partition("?")
        hdr = {**self.headers, **(headers or {})}
        hdr["content-length"] = str(len(body))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": clean_path,
            "raw_path": path.encode(), "query_string": qs.encode(), "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
            "server": ("test", 80), "client": ("test", 1),
        }
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        from test_media_delete import Response
        return Response(status, b"".join(m.get("body", b"") for m in messages))

    async def post_multipart(self, path: str, filename: str, content: bytes, default_label: str = ""):
        boundary = "----Muse2ApiTestBoundary7d9f"
        parts = [
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="default_label"\r\n\r\n'
            f"{default_label}\r\n",
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n",
        ]
        body = parts[0].encode() + parts[1].encode() + content + f"\r\n--{boundary}--\r\n".encode()
        return await self.request(
            "POST",
            path,
            body=body,
            headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        )


class DocumentImportTests(unittest.TestCase):
    def setUp(self):
        self.orig_store = app.store
        self.tmp = tempfile.TemporaryDirectory(prefix="muse-import-case-")
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        app.store = Store(cfg)
        app.store.accounts = []

    def tearDown(self):
        app.store = self.orig_store
        self.tmp.cleanup()

    def test_windows_local_defaults(self):
        env_clean = {k: v for k, v in os.environ.items()
                     if k not in ("MUSE2API_HOST", "MUSE2API_PROFILE_ROOT", "MUSE2API_HOME")}
        with patch.dict(os.environ, env_clean, clear=True):
            cfg = Config(base_dir=self.tmp.name)
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.profile_root, os.path.join(self.tmp.name, "data", "profiles"))

    def test_cookie_text_and_txt_formats(self):
        parsed = app.parse_cookie_text("cookie: hatch_sess=abc123; hatch_vml=vml456")
        self.assertEqual(parsed, {"hatch_sess": "abc123", "hatch_vml": "vml456"})

        txt = "\n".join([
            "# 注释行",
            "acc-1 | hatch_sess=s1; hatch_vml=v1",
            "acc-2----hatch_sess=s2",
            "hatch_sess=s3; hatch_gw=g3",
        ])
        entries = app.parse_accounts_document(txt, filename="accounts.txt", default_label="def")
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0][0], "acc-1")
        self.assertEqual(entries[1][0], "acc-2")
        self.assertEqual(entries[1][1]["hatch_sess"], "s2")
        self.assertEqual(entries[2][0], "def-3")
        self.assertEqual(entries[2][1]["hatch_gw"], "g3")

    def test_netscape_cookies_txt(self):
        netscape = "\n".join([
            "# Netscape HTTP Cookie File",
            ".muse.ai\tTRUE\t/\tTRUE\t1799999999\thatch_sess\tns_sess",
            ".other.com\tTRUE\t/\tTRUE\t1799999999\tother\tignored",
            "#HttpOnly_.muse.ai\tTRUE\t/\tTRUE\t1799998888\thatch_vml\tns_vml",
        ])
        entries = app.parse_accounts_document(netscape, filename="cookies.txt", default_label="ns")
        self.assertEqual(len(entries), 1)
        label, cookies, exps = entries[0]
        self.assertEqual(label, "ns")
        self.assertEqual(cookies, {"hatch_sess": "ns_sess", "hatch_vml": "ns_vml"})
        self.assertEqual(exps["hatch_vml"], 1799998888)

    def test_json_accounts_and_browser_cookie_array(self):
        accounts_json = json.dumps([
            {"label": "j1", "cookies": {"hatch_sess": "js1"}},
            {"label": "j2", "cookie_header": "hatch_sess=js2; hatch_vml=jv2"},
        ])
        entries = app.parse_accounts_document(accounts_json, filename="acc.json")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0][1]["hatch_sess"], "js1")
        self.assertEqual(entries[1][1]["hatch_vml"], "jv2")

        browser_json = json.dumps([
            {"name": "hatch_sess", "value": "br1", "domain": ".muse.ai", "expirationDate": 1799111222.5},
            {"name": "unrelated", "value": "x", "domain": ".google.com"},
        ])
        b_entries = app.parse_accounts_document(browser_json, filename="export.json", default_label="browser")
        self.assertEqual(len(b_entries), 1)
        self.assertEqual(b_entries[0][1], {"hatch_sess": "br1"})
        self.assertEqual(b_entries[0][2], {"hatch_sess": 1799111222})

    def test_import_endpoint_csv_gbk_and_templates(self):
        csv_text = "标签,cookie\n测试账号,\"hatch_sess=csv_sess; hatch_vml=csv_vml\"\n"
        csv_bytes = csv_text.encode("gbk")

        async def run():
            async with MultipartClient(app.app, {"Authorization": "Bearer test-only"}) as client:
                r = await client.post_multipart("/admin/accounts/import", "batch.csv", csv_bytes)
                self.assertEqual(r.status_code, 200, r.body)
                data = r.json()
                self.assertEqual(data["count"], 1)
                self.assertEqual(data["added"][0]["label"], "测试账号")
                self.assertEqual(app.store.accounts[0]["cookies"]["hatch_sess"], "csv_sess")

                for fmt in ("txt", "csv", "json"):
                    tr = await client.request("GET", f"/admin/accounts/import-template?fmt={fmt}")
                    self.assertEqual(tr.status_code, 200)
                    self.assertTrue(len(tr.body) > 10)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
