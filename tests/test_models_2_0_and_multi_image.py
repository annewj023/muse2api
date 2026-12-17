"""Offline & isolated Chromium regressions for muse-image-2.0, muse-video-2.0, and multi-image generation return."""
import asyncio
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import zlib
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_async_images import Client


def load_isolated_app(home: str):
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                      MUSE2API_KEY="test-only", MUSE2API_PUBLIC_BASE="")
    spec = importlib.util.spec_from_file_location("muse_v2_test_app", ROOT / "app.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def make_png(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def make_mp4(seconds: float) -> bytes:
    def box(kind: bytes, body: bytes) -> bytes:
        return (8 + len(body)).to_bytes(4, "big") + kind + body

    mvhd = box(b"mvhd", b"\0" * 12 + (1000).to_bytes(4, "big")
               + int(seconds * 1000).to_bytes(4, "big") + b"\0" * 80)
    return box(b"ftyp", b"isom\0\0\2\0isommp41") + box(b"moov", mvhd) + box(b"mdat", b"x" * 16)


WAV_FIXTURE = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\0" * 24
ICO_FIXTURE = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x28\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 40


async def run_api_tests():
    with tempfile.TemporaryDirectory(prefix="muse-v2-api-") as home:
        app = load_isolated_app(home)
        app.store.add_account({"hatch_sess": "fixture"}, "fixture")

        media_paths = []
        for idx, color in enumerate(((210, 40, 40), (40, 210, 40), (40, 40, 210)), 1):
            p = Path(app.CFG.media_dir) / f"multi_{idx}.webp"
            p.write_bytes(f"webp-image-{idx}".encode())
            media_paths.append(p)

        recorded = []

        def fake_gen(prompt, kind, timeout, **kwargs):
            recorded.append((prompt, kind, kwargs))
            if kind == "video":
                vp = Path(app.CFG.media_dir) / "v2.mp4"
                vp.write_bytes(b"mp4-fixture")
                return {"filename": vp.name, "size": vp.stat().st_size, "kind": "video", "path": str(vp)}, "fixture"
            opts = kwargs.get("engine_options") or {}
            cnt = int(opts.get("expected_count") or 1)
            fmt = opts.get("output_format") or "webp"
            items = [{
                "filename": p.name, "size": p.stat().st_size, "kind": "image",
                "path": str(p), "w": 1024, "h": 1024, "output_format": fmt,
            } for p in media_paths[:cnt]]
            return {**items[0], "items": items}, "fixture"

        app._run_generation = fake_gen
        headers = {"Authorization": "Bearer test-only"}

        async with Client(app.app, headers) as client:
            # 1. /v1/models lists both 2.0 models and resolves aliases
            r = await client.get("/v1/models")
            assert r.status_code == 200
            ids = {m["id"] for m in r.json()["data"]}
            assert {"muse-spark", "muse-image", "muse-image-2.0", "muse-video", "muse-video-2.0"} <= ids
            assert app.resolve_model("muse-image-2") == "muse-image-2.0"
            assert app.resolve_model("muse-video-2") == "muse-video-2.0"

            # 2. muse-image-2.0 validation & multi-image sync + async return
            spec_aligned = app._normalize_image_request(
                app.ImageRequest(model="muse-image-2.0", prompt="p", size="1000x1000", format="jpg"))
            assert spec_aligned["size"] == "1008x1008"
            assert spec_aligned["output_format"] == "jpeg"
            assert spec_aligned["max_file_bytes"] == 50_000_000

            for bad_body in [
                {"model": "muse-image-2.0", "prompt": "p", "n": 0},
                {"model": "muse-image-2.0", "prompt": "p", "n": 5},
                {"model": "muse-image-2.0", "prompt": "p", "aspect_ratio": "1:5"},
                {"model": "muse-image-2.0", "prompt": "p", "aspect_ratio": "5:1"},
                {"model": "muse-image-2.0", "prompt": "p", "size": "400x400"},    # 160k < 262,144
                {"model": "muse-image-2.0", "prompt": "p", "size": "2500x2500"},  # > 4,608,000
                {"model": "muse-image-2.0", "prompt": "p", "size": "1280x720", "aspect_ratio": "9:16"},
                {"model": "muse-image-2.0", "prompt": "p", "output_format": "bmp"},
                {"model": "muse-image-2.0", "prompt": "p", "videos": ["data:video/mp4;base64,QQ=="]},
            ]:
                bad_res = await client.post("/v1/images/generations", json=bad_body)
                assert bad_res.status_code == 400, (bad_body, bad_res.status_code, bad_res.body)

            # Sync multi-image return (3 images, url & b64_json)
            sync_multi = await client.post("/v1/images/generations", json={
                "model": "muse-image-2.0", "prompt": "cat variants",
                "n": 3, "size": "1080x1920", "output_format": "png",
                "images": ["data:image/x-icon;base64," + base64.b64encode(ICO_FIXTURE).decode()],
            })
            assert sync_multi.status_code == 200, sync_multi.body
            payload = sync_multi.json()
            assert payload["output_format"] == "png"
            assert len(payload["data"]) == 3
            assert [d["url"] for d in payload["data"]] == [f"/v1/media/multi_{i}.webp" for i in (1, 2, 3)]
            assert all(d["size"] == "1088x1920" for d in payload["data"])
            assert "1088x1920" in recorded[-1][0] and "3 张" in recorded[-1][0]

            sync_b64 = await client.post("/v1/images/generations", json={
                "model": "muse-image-2.0", "prompt": "two b64", "n": 2, "response_format": "b64_json",
            })
            assert sync_b64.status_code == 200
            assert len(sync_b64.json()["data"]) == 2
            assert base64.b64decode(sync_b64.json()["data"][1]["b64_json"]) == b"webp-image-2"

            # Async image task multi-image return via /v1/images/tasks & /v1/images/edits
            task_res = await client.post("/v1/images/tasks", json={
                "model": "muse-image-2.0", "prompt": "async batch", "n": 3, "aspect_ratio": "1:4",
            })
            assert task_res.status_code == 202
            tid = task_res.json()["id"]
            for _ in range(100):
                polled = await client.get(f"/v1/images/tasks/{tid}")
                data = polled.json()
                if data["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert data["status"] == "completed"
            assert len(data["data"]) == 3
            assert len(data["urls"]) == 3
            assert data["result"]["url"] == data["url"] == "/v1/media/multi_1.webp"

            edit_multi = await client.post("/v1/images/edits", data={
                "model": "muse-image-2.0", "prompt": "edit ico", "n": "2", "output_format": "jpeg",
            }, files={"image": ("icon.ico", ICO_FIXTURE, "image/x-icon")})
            assert edit_multi.status_code == 200, edit_multi.body
            assert len(edit_multi.json()["data"]) == 2
            assert edit_multi.json()["output_format"] == "jpeg"

            # Legacy 50MB boundary check on muse-image-2.0 vs muse-image (40 MiB)
            eng = app.MuseEngine(SimpleNamespace(profile_dir=home))
            ok_ico = eng._normalize_image(
                "data:application/octet-stream;base64," + base64.b64encode(ICO_FIXTURE).decode(),
                max_file_bytes=50_000_000, allowed_mimes=app.IMAGE_2_ALLOWED_MIMES,
            )
            assert ok_ico[1] == "image/x-icon"
            over_50m = "data:image/png;base64," + base64.b64encode(b"x" * 50_000_001).decode()
            try:
                eng._normalize_image(over_50m, max_file_bytes=50_000_000, allowed_mimes=app.IMAGE_2_ALLOWED_MIMES)
                raise AssertionError("expected > 50,000,000 bytes rejection")
            except app.MuseGenerationError as exc:
                assert "50,000,000" in str(exc)

            # 3. muse-video-2.0 validation & multi-modal limits
            for bad_vid in [
                {"model": "muse-video-2.0", "prompt": "v", "n": 2},
                {"model": "muse-video-2.0", "prompt": "v", "duration": 3},
                {"model": "muse-video-2.0", "prompt": "v", "duration": 31},
                {"model": "muse-video-2.0", "prompt": "v", "duration": 6.5},
                {"model": "muse-video-2.0", "prompt": "v", "resolution": "1080p"},
                {"model": "muse-video-2.0", "prompt": "v", "aspect_ratio": "2:3"},
                {"model": "muse-video-2.0", "prompt": "v", "size": "1920x1080"},
                {"model": "muse-video-2.0", "prompt": "v", "aspect_ratio": "9:16", "size": "1280x720"},
                {"model": "muse-video-2.0", "prompt": "v", "files": ["data:application/pdf;base64,JVBERi0xLjQK"]},
                {"model": "muse-video-2.0", "prompt": "v", "images": ["data:image/png;base64,eA=="] * 21},
                {"model": "muse-video-2.0", "prompt": "v",
                 "videos": ["data:video/mp4;base64," + base64.b64encode(make_mp4(5)).decode()] * 6},
                {"model": "muse-video-2.0", "prompt": "v",
                 "audios": ["data:audio/wav;base64," + base64.b64encode(WAV_FIXTURE).decode()] * 6},
            ]:
                rv = await client.post("/v1/videos", json=bad_vid)
                assert rv.status_code == 400, (bad_vid, rv.status_code, rv.body)

            # Max valid refs for muse-video-2.0: 20 images + 5 videos + 5 audios = 30
            vid_data_url = "data:video/mp4;base64," + base64.b64encode(make_mp4(6)).decode()
            aud_data_url = "data:audio/wav;base64," + base64.b64encode(WAV_FIXTURE).decode()
            img_data_url = "data:image/png;base64," + base64.b64encode(make_png(4, 4, (10, 20, 30))).decode()
            good_vid = await client.post("/v1/videos", json={
                "model": "muse-video-2.0", "prompt": "max multimodal", "seconds": 30,
                "aspect_ratio": "21:9", "resolution": "720p",
                "images": [img_data_url] * 20,
                "videos": [vid_data_url] * 5,
                "audios": [aud_data_url] * 5,
            })
            assert good_vid.status_code == 200, good_vid.body
            vtid = good_vid.json()["id"]
            for _ in range(100):
                vt = await client.get(f"/v1/videos/{vtid}")
                if vt.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert vt.json()["status"] == "completed"
            assert vt.json()["duration"] == 30
            assert vt.json()["resolution"] == "720p"
            assert vt.json()["aspect_ratio"] == "21:9"
            assert vt.json()["size"] == "1680x720"
            assert "1680x720" in recorded[-1][0] and "30 秒" in recorded[-1][0]

            # 4. Downstream legacy model names (muse-image, dall-e-3, muse-video, sora-2) map directly to 2.0
            assert app.resolve_model("muse-image") == "muse-image-2.0"
            assert app.resolve_model("dall-e-3") == "muse-image-2.0"
            assert app.resolve_model("muse-video") == "muse-video-2.0"
            assert app.resolve_model("sora-2") == "muse-video-2.0"

            legacy_img = await client.post("/v1/images/generations", json={
                "model": "muse-image", "prompt": "legacy alias 2.0", "n": 2, "size": "1000x1000", "output_format": "png",
            })
            assert legacy_img.status_code == 200
            assert len(legacy_img.json()["data"]) == 2
            assert legacy_img.json()["data"][0]["size"] == "1008x1008"
            assert legacy_img.json()["output_format"] == "png"

            legacy_vid = await client.post("/v1/videos", json={
                "model": "muse-video", "prompt": "legacy video 2.0", "duration": 20, "size": "960x720",
                "images": [img_data_url] * 15, "videos": [vid_data_url] * 3, "audios": [aud_data_url] * 2,
            })
            assert legacy_vid.status_code == 200, legacy_vid.body
            lvt = legacy_vid.json()["id"]
            for _ in range(100):
                vt2 = await client.get(f"/v1/videos/{lvt}")
                if vt2.json()["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert vt2.json()["aspect_ratio"] == "4:3"
            assert vt2.json()["size"] == "960x720"
            assert vt2.json()["resolution"] == "720p"
            assert "4:3" in recorded[-1][0] and "20 秒" in recorded[-1][0]

            # 5. Live timeout hot-reload & .env persistence (/admin/timeouts + PUT)
            upd = await client.request("PUT", "/admin/timeouts", json_data={
                "queue_timeout": 1200, "video_timeout": 1800, "image_timeout": 420, "chat_timeout": 500,
            })
            assert upd.status_code == 200, upd.body
            st = (await client.get("/admin/status")).json()
            assert st["generation_queue"]["queue_timeout"] == 1200
            assert st["config"]["video_timeout"] == 1800
            assert st["config"]["image_timeout"] == 420
            assert st["config"]["chat_timeout"] == 500
            env_txt = Path(home, ".env").read_text(encoding="utf-8")
            assert "MUSE2API_VIDEO_TIMEOUT=1800" in env_txt
            assert "MUSE2API_IMAGE_TIMEOUT=420" in env_txt
            assert "MUSE2API_CHAT_TIMEOUT=500" in env_txt

    print("PASS: API 2.0 validation, ICO/50MB limits, 20+5+5 video refs, multi-image sync/async")


def run_browser_multi_image_tests():
    sys.path.insert(0, str(ROOT))
    from engine import MuseEngine

    chromium = os.environ.get("MUSE2API_CHROMIUM")
    if not chromium:
        try:
            from config import Config
            chromium = Config().chromium
        except Exception:
            chromium = None
    if not chromium:
        chromium = next((shutil.which(n) for n in ("chromium", "chromium-browser", "google-chrome", "chrome", "msedge")
                         if shutil.which(n)), None)
    if not chromium:
        raise SystemExit("Chromium required; set MUSE2API_CHROMIUM")

    img1 = "data:image/png;base64," + base64.b64encode(make_png(120, 120, (220, 20, 20))).decode()
    img2 = "data:image/png;base64," + base64.b64encode(make_png(120, 120, (20, 220, 20))).decode()
    img3 = "data:image/png;base64," + base64.b64encode(make_png(120, 120, (20, 20, 220))).decode()
    echo_bytes = make_png(60, 60, (99, 99, 99))
    echo_img = "data:image/png;base64," + base64.b64encode(echo_bytes).decode()
    import hashlib
    echo_hash = hashlib.sha256(echo_bytes).hexdigest()

    with tempfile.TemporaryDirectory(prefix="muse-multi-img-browser-", dir=Path.home(), ignore_cleanup_errors=True) as tmp:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = SimpleNamespace(
            chromium=chromium, cdp_port=port, home_dir=str(Path.home()), extra_path="",
            profile_dir=tmp + "/profile", data_dir=tmp, download_dir=tmp + "/downloads",
            media_dir=tmp + "/media",
        )
        Path(cfg.download_dir).mkdir()
        eng = MuseEngine(cfg)
        try:
            eng.start()
            page = eng._open_page()
            eng.page = page
            eng._scroll_bottom = lambda: None
            eng._agent_count = lambda: 0

            # Case 1: Single turn renders upload echo + 2 images first while Stop is visible,
            # then adds a 3rd image inside a single presentation wrapper and hides Stop.
            def fake_send_delayed(prompt):
                page.js(
                    "document.body.innerHTML=`"
                    "<button data-testid=\"hatch-composer-stop-button\">Stop</button>"
                    "<div data-testid=\"hatch-chat-attachment-presentation-image\">"
                    f"<img src=\"{echo_img}\"><img src=\"{img1}\">"
                    "</div>`;"
                    "setTimeout(function(){"
                    "var w=document.querySelector('[data-testid=\"hatch-chat-attachment-presentation-image\"]');"
                    f"var i2=document.createElement('img');i2.src={json.dumps(img2)};w.appendChild(i2);"
                    f"var w2=document.createElement('div');w2.setAttribute('data-testid','hatch-chat-attachment-presentation-image-2');"
                    f"var i3=document.createElement('img');i3.src={json.dumps(img3)};w2.appendChild(i3);document.body.appendChild(w2);"
                    "var sb=document.querySelector('[data-testid=\"hatch-composer-stop-button\"]');if(sb)sb.remove();"
                    "}, 900);"
                )
                return "clicked"

            eng._send = fake_send_delayed
            res = eng._generate_attached(
                "3 images", "image", time.monotonic() + 30, None, None,
                {echo_hash}, expected_count=3, output_format="jpeg",
            )
            items = res["items"]
            assert len(items) == 3, f"expected 3 generated images, got {len(items)}"
            for it in items:
                raw = Path(it["path"]).read_bytes()
                assert raw.startswith(b"\xff\xd8\xff"), f"expected JPEG output, got {raw[:8]!r}"
                assert it["ext"] == ".jpg" and it["output_format"] == "jpeg"
            print("PASS: Chromium multi-image turn settle + echo filter + single-wrapper grid + JPEG transcode")

            # Case 2: New Muse lazy video card (poster img in button + dialog <video> on click + avatar video ignored)
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                import subprocess
                clip_path = Path(tmp) / "real_tiny.mp4"
                subprocess.run(
                    [ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                     "color=c=red:s=64x64:r=5:d=0.4", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                     "-y", str(clip_path)],
                    check=True,
                )
                clip_bytes = clip_path.read_bytes()
                clip_url = "data:video/mp4;base64," + base64.b64encode(clip_bytes).decode()
                avatar_url = "data:video/mp4;base64," + base64.b64encode(make_mp4(1)).decode()

                def fake_send_lazy_video(prompt):
                    page.js(
                        "document.body.innerHTML=`"
                        "<div data-testid=\"hatch-status-panel-sliding-surface\">"
                        f"<video src=\"{avatar_url}\" data-hatch-avatar-layer=\"ready\" data-hatch-media-owner=\"avatar-layer\"></video>"
                        "</div>"
                        "<div data-testid=\"hatch-chat-attachment-presentation-video\">"
                        "<div role=\"button\" tabindex=\"0\" aria-label=\"打开动画视频ootd.mp4\" data-hatch-video-wrapper=\"true\" data-hatch-video-ready=\"false\">"
                        f"<img src=\"{img1}\">"
                        "</div></div>`;"
                        "window.__vidClicked=0;"
                        "document.querySelector('[data-hatch-video-wrapper]').addEventListener('click',function(){"
                        "  window.__vidClicked++;"
                        "  setTimeout(function(){"
                        f"    document.body.insertAdjacentHTML('beforeend','<div role=\"dialog\" id=\"vmodal\"><video src=\"{clip_url}\" playsinline></video></div>');"
                        "  },300);"
                        "});"
                        "document.addEventListener('keydown',function(e){if(e.key==='Escape'){var d=document.getElementById('vmodal');if(d)d.remove();}});"
                    )
                    return "clicked"

                page.js("document.body.innerHTML='';")
                eng._send = fake_send_lazy_video
                vres = eng._generate_attached("video prompt", "video", time.monotonic() + 30, None, None, set())
                assert vres["kind"] == "video" and vres["ext"] == ".mp4"
                assert Path(vres["path"]).read_bytes() == clip_bytes
                assert page.js("window.__vidClicked") == 1
                assert page.js("document.getElementById('vmodal')") is None
                print("PASS: Chromium lazy-loaded video presentation modal extraction (avatar video excluded)")
        finally:
            eng.stop()


if __name__ == "__main__":
    asyncio.run(run_api_tests())
    run_browser_multi_image_tests()
