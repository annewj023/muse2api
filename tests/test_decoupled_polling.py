"""Regression tests for decoupled submit/poll, neutral reply wait, and restart recovery."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_fresh_app(home: str, name: str, concurrency: str = "1"):
    os.environ["MUSE2API_HOME"] = home
    os.environ["MUSE2API_PROFILE_ROOT"] = home
    os.environ["MUSE2API_KEY"] = "test-decoupled-key"
    os.environ["MUSE2API_CONCURRENCY"] = concurrency
    os.environ["MUSE2API_IMAGE_TIMEOUT"] = "120"
    os.environ["MUSE2API_VIDEO_TIMEOUT"] = "300"
    os.environ["MUSE2API_BUSY_RETRIES"] = "1"
    os.environ["MUSE2API_BUSY_RETRY_DELAY"] = "1"
    os.environ["MUSE2API_VIDEO_HEDGE"] = "0"
    os.environ["MUSE2API_SUBMIT_WAIT"] = "0.5"
    os.environ["MUSE2API_IMAGE_POLL_DELAY"] = "0.2"
    os.environ["MUSE2API_IMAGE_POLL_INTERVAL"] = "0.3"
    os.environ["MUSE2API_VIDEO_POLL_DELAY"] = "0.2"
    os.environ["MUSE2API_VIDEO_POLL_INTERVAL"] = "0.3"
    os.environ["MUSE2API_POLL_REFRESH_EVERY"] = "2"
    os.environ["MUSE2API_POLL_MAX_ERRORS"] = "4"
    for mname in ("config", "store", "generation_timing"):
        sys.modules.pop(mname, None)
    spec = importlib.util.spec_from_file_location(name, str(ROOT / "app.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_poll_wait_state_neutral_vs_explicit_refusal():
    import engine as engine_mod

    with tempfile.TemporaryDirectory() as td:
        eng = engine_mod.MuseEngine(SimpleNamespace(profile_dir=td))
        t_now = time.time()
        # Neutral prose on video must not false-fail even after repeated stable checks (> 10s).
        eng._inspect_page_state = lambda: {
            "cnt": 1,
            "txt": "好的，我已经收到要求并开始排期渲染，请耐心等我一会。",
            "stop": False,
            "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        captured_threads = []
        box = {
            "t_start": t_now - 20.0,
            "seen_stop": True,
            "previous_state": None,
            "last_activity": t_now,
            "progress_sent": 0,
            "resent": False,
            "refusal_last": "",
            "refusal_stable": 0,
            "last_txt": "",
            "txt_stable": 0,
        }
        for _ in range(12):
            eng._poll_wait_state(
                "video", None, base_agent_cnt=0, base_att_cnt=0, att_count=0,
                state_box=box, on_thread=captured_threads.append,
            )
        assert captured_threads == ["https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab"]

        # Image with neutral prose also survives moderate waits (< 150 ticks).
        for _ in range(12):
            eng._poll_wait_state(
                "image", None, base_agent_cnt=0, base_att_cnt=0, att_count=0,
                state_box={**box, "txt_stable": 0, "last_txt": ""},
            )

        # Explicit refusal still fast-fails via MuseModelRefusalError.
        eng._inspect_page_state = lambda: {
            "cnt": 1,
            "txt": "抱歉，我无法生成包含该受限内容的视频。",
            "stop": False,
            "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        ref_box = {
            "t_start": t_now - 10.0,
            "seen_stop": True,
            "previous_state": None,
            "last_activity": t_now,
            "progress_sent": 0,
            "resent": False,
            "refusal_last": "",
            "refusal_stable": 0,
            "last_txt": "",
            "txt_stable": 0,
        }
        raised_refusal = False
        try:
            for _ in range(8):
                eng._poll_wait_state("video", None, 0, 0, 0, ref_box)
        except engine_mod.MuseModelRefusalError:
            raised_refusal = True
        assert raised_refusal, "explicit refusal should still raise MuseModelRefusalError"

        # 503 overload still fast-fails via MuseServiceBusyError.
        eng._inspect_page_state = lambda: {
            "cnt": 1,
            "txt": "upstream error: 503 Service Unavailable",
            "stop": False,
            "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        busy_box = {
            "t_start": t_now - 10.0,
            "seen_stop": True,
            "previous_state": None,
            "last_activity": t_now,
            "progress_sent": 0,
            "resent": False,
            "refusal_last": "",
            "refusal_stable": 0,
            "last_txt": "",
            "txt_stable": 0,
        }
        raised_busy = False
        try:
            for _ in range(8):
                eng._poll_wait_state("video", None, 0, 0, 0, busy_box)
        except engine_mod.MuseServiceBusyError:
            raised_busy = True
        assert raised_busy, "503 busy text should still raise MuseServiceBusyError"

    # Safety & interception detection: catches "安全"/"拦截" cleanly without false-killing healthy pending acks.
    with tempfile.TemporaryDirectory() as td_safe:
        eng_safe = engine_mod.MuseEngine(SimpleNamespace(profile_dir=td_safe, media_dir=td_safe))
        assert eng_safe._explicit_text_refusal("由于安全拦截，无法生成该内容") is True
        assert eng_safe._explicit_text_refusal("触发内容安全机制，请修改提示词") is True
        assert eng_safe._explicit_text_refusal("当前请求已被拦截") is True
        assert eng_safe._explicit_text_refusal("存在安全风险") is True
        # Even if wrapped in generation phrasing, explicit safety block still fails instead of pending-waiting.
        assert eng_safe._media_status_pending("正在生成时触发安全拦截") is False
        assert eng_safe._explicit_text_refusal("正在生成时触发安全拦截") is True
        # Legitimate creative prompt with "安全" echoed inside async pending ack must still wait calmly.
        healthy_ack = "正在按参考图生成：工地安全帽佩戴教程视频，生成好我直接发你。"
        assert eng_safe._media_status_pending(healthy_ack) is True
        assert eng_safe._explicit_text_refusal(healthy_ack) is False

        # _poll_wait_state raises MuseModelRefusalError cleanly on safety/interception bubble and alert toast.
        eng_safe._inspect_page_state = lambda: {
            "cnt": 1, "txt": "请求触发安全拦截，未能生成", "stop": False, "alerts": "", "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        s_box = {
            "t_start": t_now - 10.0, "seen_stop": True, "previous_state": None,
            "last_activity": t_now, "progress_sent": 0, "resent": False,
            "refusal_last": "", "refusal_stable": 0, "last_txt": "", "txt_stable": 0,
        }
        raised_safe = False
        try:
            for _ in range(8):
                eng_safe._poll_wait_state("video", None, 0, 0, 0, s_box)
        except engine_mod.MuseModelRefusalError as exc:
            raised_safe = ("安全拦截" in str(exc))
        assert raised_safe

        # Toast/alert banner with "安全" or "拦截" triggers immediately even before agent bubble exists.
        eng_safe._inspect_page_state = lambda: {
            "cnt": 0, "txt": "", "stop": False, "alerts": "系统提示：内容安全拦截", "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        raised_alert = False
        try:
            eng_safe._poll_wait_state("image", None, 0, 0, 0, {**s_box, "txt_stable": 0})
        except engine_mod.MuseModelRefusalError as exc:
            raised_alert = ("安全拦截" in str(exc))
        assert raised_alert

        # poll_thread immediately fails on safety/interception reply without waiting for deadline.
        eng_safe.ensure_page = lambda *a, **k: None
        eng_safe._scroll_bottom = lambda: None
        eng_safe.attachments = lambda: []
        raised_poll_safe = False
        eng_safe._inspect_page_state = lambda: {
            "cnt": 1, "txt": "已被拦截，无法提供该画面", "stop": False, "alerts": "", "tail": "",
            "path": "/thread/12345678-1234-1234-1234-1234567890ab",
            "href": "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab",
        }
        try:
            eng_safe.poll_thread({"hatch_sess": "s"}, "https://muse.ai/thread/12345678-1234-1234-1234-1234567890ab")
        except engine_mod.MuseModelRefusalError as exc:
            raised_poll_safe = ("安全拦截" in str(exc))
        assert raised_poll_safe


async def test_interleaved_decoupled_concurrency(tmp_root: str):
    mod = _load_fresh_app(tmp_root, "app_decoupled_interleave", concurrency="1")
    acc = mod.store.add_account({"hatch_sess": "s1"}, label="acc1")
    mod.store.mark(acc["id"], True, "ok")
    mod.engine.start = lambda: None
    mod.engine.close_current_page = lambda: None
    mod._renew_and_persist = lambda aid, **kw: mod.store.get_account(aid)
    async def _noop_keepalive():
        return None
    mod._keepalive_loop = _noop_keepalive
    assert mod._can_use_decoupled(), "test must exercise the decoupled path"

    events = []
    orig_submit = mod.MuseEngine.submit_task
    orig_poll = mod.MuseEngine.poll_thread
    counter = {"n": 0}

    def fake_submit(self, cookies, prompt, expect="video", on_thread=None, **kw):
        counter["n"] += 1
        idx = counter["n"]
        turl = f"https://muse.ai/thread/00000000-0000-0000-0000-{idx:012d}"
        events.append(("submit", turl))
        if on_thread:
            on_thread(turl)
        return {"done": False, "thread_url": turl, "upload_hashes": [], "baseline_sources": []}

    def fake_poll(self, cookies, thread_url, expect="video", **kw):
        events.append(("poll", thread_url))
        name = f"dec_{thread_url[-4:]}.png"
        Path(mod.CFG.media_dir, name).write_bytes(b"PNGDATA")
        return {
            "done": True,
            "result": {
                "filename": name,
                "url": f"/v1/media/{name}",
                "size": 7,
                "bytes": 7,
                "mime": "image/png",
                "w": 512,
                "h": 512,
                "kind": "image",
                "items": [{
                    "filename": name,
                    "url": f"/v1/media/{name}",
                    "bytes": 7,
                    "mime": "image/png",
                    "w": 512,
                    "h": 512,
                    "kind": "image",
                    "output_format": "png",
                }],
            },
        }

    mod.MuseEngine.submit_task = fake_submit
    mod.MuseEngine.poll_thread = fake_poll
    try:
        r1 = mod.create_image_task(mod.ImageRequest(prompt="first task", model="muse-image-2.0"), idempotency_key=None)
        r2 = mod.create_image_task(mod.ImageRequest(prompt="second task", model="muse-image-2.0"), idempotency_key=None)
        tid1 = json.loads(r1.body)["id"]
        tid2 = json.loads(r2.body)["id"]
        deadline = time.time() + 10.0
        while time.time() < deadline:
            t1 = mod.store.get_task(tid1)
            t2 = mod.store.get_task(tid2)
            if t1["status"] == "completed" and t2["status"] == "completed":
                break
            await asyncio.sleep(0.1)

        t1 = mod.store.get_task(tid1)
        t2 = mod.store.get_task(tid2)
        assert t1["status"] == "completed", t1
        assert t2["status"] == "completed", t2
        assert t1.get("thread_url") and t2.get("thread_url")
        # Both submissions happened before polling completed (lock was released after submit).
        submit_positions = [i for i, e in enumerate(events) if e[0] == "submit"]
        poll_positions = [i for i, e in enumerate(events) if e[0] == "poll"]
        assert len(submit_positions) == 2 and len(poll_positions) == 2, events
        assert max(submit_positions) < min(poll_positions), f"expected interleaved submit before poll: {events}"
    finally:
        mod._shutdown()
        mod.MuseEngine.submit_task = orig_submit
        mod.MuseEngine.poll_thread = orig_poll


async def test_startup_restart_recovery(tmp_root: str):
    data_dir = Path(tmp_root) / "data"
    (data_dir / "media").mkdir(parents=True, exist_ok=True)
    now = time.time()
    accounts_payload = [
        {"id": "acc_ok", "label": "ok-acc", "cookies": {"hatch_sess": "v1"}, "enabled": True, "ok": True},
        {"id": "acc_off", "label": "off-acc", "cookies": {"hatch_sess": "v2"}, "enabled": False, "ok": False},
    ]
    (data_dir / "accounts.json").write_text(json.dumps(accounts_payload), encoding="utf-8")
    tasks_payload = [
        {
            "id": "task_resume_ok",
            "kind": "video",
            "model": "muse-video-2.0",
            "prompt": "resume video",
            "api_prompt": "resume video",
            "status": "processing",
            "progress": 45,
            "created_at": int(now - 20),
            "started_at": now - 19,
            "account": "acc_ok",
            "attempt": 1,
            "thread_url": "https://muse.ai/thread/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "deadline_ts": now + 180,
            "n": 1,
        },
        {
            "id": "task_no_thread",
            "kind": "video",
            "model": "muse-video-2.0",
            "prompt": "never submitted",
            "status": "processing",
            "progress": 10,
            "created_at": int(now - 10),
            "account": "acc_ok",
            "deadline_ts": now + 180,
        },
        {
            "id": "task_expired",
            "kind": "video",
            "model": "muse-video-2.0",
            "prompt": "expired video",
            "status": "processing",
            "progress": 45,
            "created_at": int(now - 900),
            "account": "acc_ok",
            "thread_url": "https://muse.ai/thread/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "deadline_ts": now - 5,
        },
        {
            "id": "task_disabled_acc",
            "kind": "image",
            "model": "muse-image-2.0",
            "prompt": "disabled acc image",
            "status": "processing",
            "progress": 45,
            "created_at": int(now - 20),
            "account": "acc_off",
            "thread_url": "https://muse.ai/thread/cccccccc-cccc-cccc-cccc-cccccccccccc",
            "deadline_ts": now + 180,
        },
    ]
    (data_dir / "tasks.json").write_text(
        json.dumps({t["id"]: t for t in tasks_payload}), encoding="utf-8"
    )

    mod = _load_fresh_app(tmp_root, "app_decoupled_recovery", concurrency="1")
    mod.engine.start = lambda: None
    mod.engine.close_current_page = lambda: None
    mod._renew_and_persist = lambda aid, **kw: mod.store.get_account(aid)
    async def _noop_keepalive():
        return None
    mod._keepalive_loop = _noop_keepalive
    resumed_urls = []
    orig_poll = mod.MuseEngine.poll_thread

    def fake_poll(self, cookies, thread_url, expect="video", **kw):
        resumed_urls.append(thread_url)
        vid_name = "resumed_vid.mp4"
        Path(mod.CFG.media_dir, vid_name).write_bytes(b"MP4DATA")
        return {
            "done": True,
            "result": {
                "filename": vid_name,
                "url": f"/v1/media/{vid_name}",
                "size": 7,
                "bytes": 7,
                "mime": "video/mp4",
                "w": 720,
                "h": 1280,
                "kind": "video",
            },
        }

    mod.MuseEngine.poll_thread = fake_poll
    try:
        await mod._startup()
        assert mod.store.get_task("task_no_thread")["status"] == "failed"
        assert "服务重启中断" in mod.store.get_task("task_no_thread")["error"]
        assert mod.store.get_task("task_expired")["status"] == "failed"
        assert "超过生成时限" in mod.store.get_task("task_expired")["error"]
        assert mod.store.get_task("task_disabled_acc")["status"] == "failed"
        assert "原账号不可用" in mod.store.get_task("task_disabled_acc")["error"]

        deadline = time.time() + 5.0
        while time.time() < deadline:
            tk = mod.store.get_task("task_resume_ok")
            if tk["status"] == "completed":
                break
            await asyncio.sleep(0.05)

        resumed = mod.store.get_task("task_resume_ok")
        assert resumed["status"] == "completed", resumed
        assert resumed["result"]["url"] == "/v1/media/resumed_vid.mp4"
        assert resumed_urls == ["https://muse.ai/thread/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]
    finally:
        mod._shutdown()
        mod.MuseEngine.poll_thread = orig_poll


def test_poll_config_defaults_and_dotenv(tmp_root: str):
    poll_keys = (
        "MUSE2API_SUBMIT_WAIT",
        "MUSE2API_IMAGE_POLL_DELAY",
        "MUSE2API_IMAGE_POLL_INTERVAL",
        "MUSE2API_VIDEO_POLL_DELAY",
        "MUSE2API_VIDEO_POLL_INTERVAL",
        "MUSE2API_POLL_REFRESH_EVERY",
        "MUSE2API_POLL_MAX_ERRORS",
    )
    saved = {k: os.environ.pop(k, None) for k in poll_keys}
    old_home = os.environ.get("MUSE2API_HOME")
    try:
        os.environ["MUSE2API_HOME"] = tmp_root
        sys.modules.pop("config", None)
        import config as cfg_default
        assert cfg_default.CFG.submit_wait == 8.0
        assert cfg_default.CFG.image_poll_delay == 25.0
        assert cfg_default.CFG.image_poll_interval == 10.0
        assert cfg_default.CFG.video_poll_delay == 60.0
        assert cfg_default.CFG.video_poll_interval == 15.0
        assert cfg_default.CFG.poll_refresh_every == 3
        assert cfg_default.CFG.poll_max_errors == 8

        # Write a custom .env and verify fresh config load honors it.
        (Path(tmp_root) / ".env").write_text(
            "MUSE2API_SUBMIT_WAIT=12\n"
            "MUSE2API_IMAGE_POLL_DELAY=18\n"
            "MUSE2API_IMAGE_POLL_INTERVAL=9\n"
            "MUSE2API_VIDEO_POLL_DELAY=45\n"
            "MUSE2API_VIDEO_POLL_INTERVAL=12\n"
            "MUSE2API_POLL_REFRESH_EVERY=4\n"
            "MUSE2API_POLL_MAX_ERRORS=6\n",
            encoding="utf-8",
        )
        for k in poll_keys:
            os.environ.pop(k, None)
        sys.modules.pop("config", None)
        import config as cfg_dotenv
        assert cfg_dotenv.CFG.submit_wait == 12.0
        assert cfg_dotenv.CFG.image_poll_delay == 18.0
        assert cfg_dotenv.CFG.image_poll_interval == 9.0
        assert cfg_dotenv.CFG.video_poll_delay == 45.0
        assert cfg_dotenv.CFG.video_poll_interval == 12.0
        assert cfg_dotenv.CFG.poll_refresh_every == 4
        assert cfg_dotenv.CFG.poll_max_errors == 6
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if old_home is None:
            os.environ.pop("MUSE2API_HOME", None)
        else:
            os.environ["MUSE2API_HOME"] = old_home


async def test_same_account_concurrent_video_submissions(tmp_root: str):
    """Single account can accept task B while task A is already submitted and polling."""
    mod = _load_fresh_app(tmp_root, "app_same_acc_multi", concurrency="2")
    acc = mod.store.add_account({"hatch_sess": "single-acc"}, label="only-one")
    mod.store.mark(acc["id"], True, "ok")
    mod.engine.start = lambda: None
    mod.engine.close_current_page = lambda: None
    mod._renew_and_persist = lambda aid, **kw: mod.store.get_account(aid)
    async def _noop_keepalive():
        return None
    mod._keepalive_loop = _noop_keepalive

    orig_submit = mod.MuseEngine.submit_task
    orig_poll = mod.MuseEngine.poll_thread
    sub_count = {"n": 0}
    poll_counts: dict[str, int] = {}
    poll_refreshes: list[tuple[str, bool]] = []
    submitted_initial_waits = []

    def fake_submit(self, cookies, prompt, expect="video", initial_wait=None, on_thread=None, **kw):
        sub_count["n"] += 1
        submitted_initial_waits.append(initial_wait)
        turl = f"https://muse.ai/thread/11111111-1111-1111-1111-{sub_count['n']:012d}"
        if on_thread:
            on_thread(turl)
        return {"done": False, "thread_url": turl, "upload_hashes": [], "baseline_sources": []}

    def fake_poll(self, cookies, thread_url, expect="video", refresh=False, **kw):
        poll_counts[thread_url] = poll_counts.get(thread_url, 0) + 1
        poll_refreshes.append((thread_url, bool(refresh)))
        # Keep polling for 3 cycles (refresh_every=2 -> 3rd call hits refresh=True when poll_idx=2)
        if poll_counts[thread_url] < 3:
            return {"done": False}
        name = f"same_{thread_url[-4:]}.mp4"
        Path(mod.CFG.media_dir, name).write_bytes(b"VIDDATA")
        return {
            "done": True,
            "result": {
                "filename": name,
                "url": f"/v1/media/{name}",
                "size": 7,
                "bytes": 7,
                "mime": "video/mp4",
                "w": 1280,
                "h": 720,
                "kind": "video",
            },
        }

    mod.MuseEngine.submit_task = fake_submit
    mod.MuseEngine.poll_thread = fake_poll
    try:
        r1 = await mod.create_video(mod.VideoRequest(prompt="video A", model="muse-video-2.0"))
        # Wait just briefly so Task 1 enters Phase 2 polling wait, then submit Task 2 on SAME account
        for _ in range(30):
            if mod.store.get_task(r1["id"]).get("thread_url"):
                break
            await asyncio.sleep(0.05)
        assert mod.store.get_task(r1["id"])["status"] == "processing"

        r2 = await mod.create_video(mod.VideoRequest(prompt="video B", model="muse-video-2.0"))
        deadline = time.time() + 10.0
        while time.time() < deadline:
            t1 = mod.store.get_task(r1["id"])
            t2 = mod.store.get_task(r2["id"])
            if t1["status"] == "completed" and t2["status"] == "completed":
                break
            await asyncio.sleep(0.05)

        t1 = mod.store.get_task(r1["id"])
        t2 = mod.store.get_task(r2["id"])
        assert t1["status"] == "completed" and t2["status"] == "completed", (t1, t2)
        assert t1["account"] == acc["id"] and t2["account"] == acc["id"]
        assert t1["thread_url"] != t2["thread_url"]
        assert submitted_initial_waits == [0.5, 0.5]
        # Poll wait must NOT corrupt queue_elapsed after started_at is set
        assert (t1.get("queue_elapsed") or 0.0) < 0.5, t1
        assert any(ref for _, ref in poll_refreshes), poll_refreshes
    finally:
        mod._shutdown()
        mod.MuseEngine.submit_task = orig_submit
        mod.MuseEngine.poll_thread = orig_poll


async def main():
    test_poll_wait_state_neutral_vs_explicit_refusal()
    with tempfile.TemporaryDirectory() as td0:
        test_poll_config_defaults_and_dotenv(td0)
    with tempfile.TemporaryDirectory() as td1:
        await test_interleaved_decoupled_concurrency(td1)
    with tempfile.TemporaryDirectory() as td2:
        await test_startup_restart_recovery(td2)
    with tempfile.TemporaryDirectory() as td3:
        await test_same_account_concurrent_video_submissions(td3)
    print("ALL DECOUPLED POLLING & RECOVERY CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
