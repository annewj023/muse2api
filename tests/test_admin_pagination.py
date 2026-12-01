"""Offline tests for /admin/tasks, /admin/media pagination and /admin/status task_count."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HOME = tempfile.TemporaryDirectory(prefix="muse-page-test-")
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name, MUSE2API_KEY="page-test")

import app  # noqa: E402
from config import Config  # noqa: E402
from store import Store  # noqa: E402
from test_media_delete import Client, Response  # noqa: E402


class QueryClient(Client):
    async def request(self, method, path, body=b"", headers=None):
        parts = urlsplit(path)
        hdr = {**self.headers, **(headers or {})}
        hdr["content-length"] = str(len(body))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": parts.path,
            "raw_path": parts.path.encode(), "query_string": parts.query.encode(), "root_path": "",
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
        return Response(status, b"".join(m.get("body", b"") for m in messages))


class AdminPaginationTests(unittest.TestCase):
    def setUp(self):
        self.orig_store = app.store
        self.orig_cfg = app.CFG
        self.tmp = tempfile.TemporaryDirectory(prefix="muse-page-case-")
        cfg = Config(base_dir=self.tmp.name, profile_root=self.tmp.name)
        media_dir = Path(cfg.media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        app.CFG = cfg
        app.store = Store(cfg)

        base_ts = int(time.time()) - 1000
        for i in range(45):
            t = app.store.create_task("video" if i % 3 == 0 else "image", f"prompt-{i:02d}")
            status = "failed" if i % 5 == 0 else ("processing" if i % 7 == 0 else "completed")
            app.store.update_task(t["id"], status=status, created_at=base_ts + i)

        for i in range(22):
            ext = ".mp4" if i % 4 == 0 else ".png"
            p = media_dir / f"item_{i:02d}{ext}"
            p.write_bytes(b"fixture")
            mtime = base_ts + i * 10
            os.utime(p, (mtime, mtime))

    def tearDown(self):
        app.store = self.orig_store
        app.CFG = self.orig_cfg
        self.tmp.cleanup()

    def test_status_reports_task_and_media_counts(self):
        async def run():
            async with QueryClient(app.app, {"Authorization": "Bearer page-test"}) as client:
                r = await client.request("GET", "/admin/status")
                self.assertEqual(r.status_code, 200)
                data = r.json()
                self.assertEqual(data["task_count"], 45)
                self.assertEqual(data["media_count"], 22)
        asyncio.run(run())

    def test_tasks_pagination_and_status_filter_and_legacy_compat(self):
        async def run():
            async with QueryClient(app.app, {"Authorization": "Bearer page-test"}) as client:
                legacy = await client.request("GET", "/admin/tasks?limit=10")
                self.assertEqual(legacy.status_code, 200)
                self.assertEqual(len(legacy.json()["tasks"]), 10)
                self.assertEqual(legacy.json()["total"], 45)

                p1 = await client.request("GET", "/admin/tasks?page=1&page_size=20&status=all")
                d1 = p1.json()
                self.assertEqual(len(d1["tasks"]), 20)
                self.assertEqual(d1["total"], 45)
                self.assertEqual(d1["all_total"], 45)
                self.assertEqual(d1["total_pages"], 3)
                self.assertEqual(d1["tasks"][0]["prompt"], "prompt-44")

                p3 = await client.request("GET", "/admin/tasks?page=3&page_size=20&status=all")
                self.assertEqual(len(p3.json()["tasks"]), 5)

                clamped = await client.request("GET", "/admin/tasks?page=99&page_size=20&status=all")
                self.assertEqual(clamped.json()["page"], 3)

                failed = await client.request("GET", "/admin/tasks?page=1&page_size=20&status=failed")
                df = failed.json()
                self.assertEqual(df["total"], 9)
                self.assertEqual(df["all_total"], 45)
                self.assertTrue(all(x["status"] == "failed" for x in df["tasks"]))
        asyncio.run(run())

    def test_media_pagination_and_kind_filter_and_legacy_compat(self):
        async def run():
            async with QueryClient(app.app, {"Authorization": "Bearer page-test"}) as client:
                legacy = await client.request("GET", "/admin/media")
                self.assertEqual(legacy.status_code, 200)
                self.assertEqual(len(legacy.json()["media"]), 22)

                p1 = await client.request("GET", "/admin/media?page=1&page_size=15&kind=all")
                d1 = p1.json()
                self.assertEqual(len(d1["media"]), 15)
                self.assertEqual(d1["total"], 22)
                self.assertEqual(d1["all_total"], 22)
                self.assertEqual(d1["total_pages"], 2)
                self.assertEqual(d1["media"][0]["name"], "item_21.png")

                p2 = await client.request("GET", "/admin/media?page=2&page_size=15&kind=all")
                self.assertEqual(len(p2.json()["media"]), 7)

                vid = await client.request("GET", "/admin/media?page=1&page_size=15&kind=video")
                dv = vid.json()
                self.assertEqual(dv["total"], 6)
                self.assertEqual(dv["all_total"], 22)
                self.assertTrue(all(m["kind"] == "video" for m in dv["media"]))
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
