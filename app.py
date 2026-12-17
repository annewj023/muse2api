"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API（Windows 本地直连版）。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码对话，支持 stream）
  POST /v1/responses                 （Responses API，支持 stream）
  POST /v1/images/generations        （文生图 / 多图参考）
  POST /v1/images/edits              （图生图 / 图像编辑）
  POST /v1/images/tasks              （异步生图任务）
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET / 或 GET /admin）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts                 （单条 Cookie / 批量文本）
  POST   /admin/accounts/import          （TXT / JSON / CSV 文档批量导入）
  GET    /admin/accounts/import-template （下载批量导入模板）
  PATCH  /admin/accounts/{id}            （改标签、启用/禁用、代理）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test       （真实打开 muse.ai 验证会话是否有效）
  GET    /admin/tasks                    （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
"""
from __future__ import annotations

from typing import Any

import asyncio
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import csv
import io
import hashlib
import json
import logging
import math
import os
import re
import queue
import threading
import time
import uuid

from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import model_validator, BaseModel, Field, SecretStr, field_validator

from config import CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAuthError, MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
from engine import MuseProxyError, MuseServiceBusyError, MuseSessionUnavailable
from store import Store, account_expiry, min_expiry
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from proxy import normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)

import sys
log = logging.getLogger("muse2api")

# Muse media-backend outages ("视频服务过载（503）") are retried; see _run_generation_locked.
BUSY_RETRIES = max(0, int(os.environ.get("MUSE2API_BUSY_RETRIES", "3")))
BUSY_RETRY_DELAY = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_DELAY", "20")))
BUSY_RETRY_MIN_REMAINING = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_MIN_REMAINING", "180")))
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = max(0.0, float(os.environ.get("MUSE2API_VIDEO_HEDGE_WINDOW", "1200")))
VIDEO_HEDGE_LEASE_TIMEOUT = max(0.1, float(os.environ.get("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", "5")))
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "媒体服务暂时不可用" not in text:
            continue
        try:
            newest = max(newest, float(task.get("updated_at") or 0))
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
app = FastAPI(title="muse2api", version="1.7.0")

# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的本地 Web 客户端
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=["*"],
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["*"],
                   max_age=600)

store = Store(CFG)
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: (store.get_account(aid) or {}).get("proxy")


class ConcurrencyLock:
    """多账号并发调度锁。
    由 CFG.max_concurrency 限制最大并发槽位；
    同时提供与标准 Lock 兼容的 acquire / release / locked 接口，
    确保向下兼容历史单锁断言与管理端操作。"""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """账号并发冲突管理器：确保同一账号不会同时被两个并发任务操作，多账号则并行执行。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待空闲账号超时，当前所有账号均处于繁忙中")

                if account_id:
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True):
                        raise MuseAuthError(f"指定账号 {account_id} 不存在或已禁用")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        return acc
                else:
                    pref = preferred_id if preferred_id not in self.busy_accounts else None
                    acc = self.store.pick_account(
                        preferred_id=pref,
                        rotate=rotate,
                        force_rotate=force_rotate,
                        exclude_ids=self.busy_accounts,
                        record_use=record_use,
                    )
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        return acc

                live = [a for a in self.store.accounts if a.get("enabled", True) and a.get("cookies")]
                if not live:
                    raise MuseAuthError("没有可用账号，请先在管理页面导入 cookie")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's route for the whole operation, including retries."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(account.get("proxy")) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return account.get("proxy")


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark —— 文本 / 代码对话（网页免费额度，支持流式与多模态理解）"},
    {"id": "muse-image-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Image 2.0 —— 文生图 / 图像编辑（1-4张输出、精确像素尺寸、WebP/PNG/JPEG、最高10张/50MB参考图）"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image（自动路由至 Muse Image 2.0 全量能力）"},
    {"id": "muse-video-2.0", "object": "model", "owned_by": "muse",
     "description": "Muse Video 2.0 —— 多模态生视频（720p、6种比例、4-30秒、最高20图/5视频/5音频参考）"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video（自动路由至 Muse Video 2.0 全量能力）"},
]

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image 2.0（生图）、Muse Video 2.0（生视频）。别名全部对齐到对应 2.0 能力。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image-2.0（含旧版 muse-image 与 OpenAI/第三方别名） ----
    "muse-image": "muse-image-2.0", "muse-img": "muse-image-2.0",
    "muse-image-2": "muse-image-2.0", "muse-img-2": "muse-image-2.0", "muse-image2": "muse-image-2.0",
    "dall-e": "muse-image-2.0", "dall-e-3": "muse-image-2.0",
    "gpt-image-1": "muse-image-2.0", "flux": "muse-image-2.0", "midjourney": "muse-image-2.0",
    # ---- 生视频 → muse-video-2.0（含旧版 muse-video 与 Sora/Veo 等别名） ----
    "muse-video": "muse-video-2.0", "muse-vid": "muse-video-2.0", "muse-videos": "muse-video-2.0",
    "muse-video-2": "muse-video-2.0", "muse-vid-2": "muse-video-2.0", "muse-video2": "muse-video-2.0",
    "sora": "muse-video-2.0", "sora-2": "muse-video-2.0", "veo": "muse-video-2.0",
    "veo-3": "muse-video-2.0", "kling": "muse-video-2.0", "runway": "muse-video-2.0",
}


def resolve_model(name: str | None, default: str = "muse-image-2.0") -> str:
    n = (name or "").strip().lower()
    if not n:
        return MODEL_ALIASES.get(default, default)
    return MODEL_ALIASES.get(n, n)


# ------------------------- 鉴权 -------------------------
def auth(authorization: str | None = Header(default=None)):
    if not CFG.api_key:
        return True
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "缺少 Authorization: Bearer <key>")
    parts = authorization.split(None, 1)
    token = parts[1].strip() if len(parts) > 1 else ""
    if not token or token != CFG.api_key:
        raise HTTPException(401, "API key 无效")
    return True


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged = {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}}
    exps = {**(acc.get("cookies_exp") or {}),
            **{k: v for k, v in (cookies_exp or {}).items() if v}}
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False) -> dict | None:
    """调用 /api/session 续签账号 cookie 并写回 store，返回最新账号 dict。
    近期（10分钟内）已续签且状态正常的账号直接复用，避免每次请求阻塞 2~3 秒 HTTP 往返。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if not force and acc.get("ok") is True and (now - last_sync) < 600:
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            store.touch_keepalive(acc_id, True, f"会话正常 (VM: {res.get('vm_state') or 'RUNNING'})")
    except MuseAuthError as exc:
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError:
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
    except Exception as exc:
        log.warning("HTTP 预续签账号 %s 异常: %s", acc_id, exc)
    return store.get_account(acc_id)


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     reference_images: list[str] | None = None):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = threading.Event()

    def worker():
        cur_id = account_id
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        try:
            slot_acquired = GEN_LOCK.acquire(timeout=timeout)
            if not slot_acquired:
                q.put(("error", MuseGenerationError("等待对话并发槽位超时")))
                return
            for attempt in range(2):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    try:
                        alt = ACCOUNT_POOL.acquire(rotate=True, force_rotate=True, timeout=timeout)
                    except Exception:
                        break
                    if not alt or alt["id"] == cur_id:
                        if alt:
                            leased_id = alt["id"]
                        break
                    cur_id = alt["id"]
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    log.info("【对话自动切号】切换到备用账号 %s (%s) 重试...", alt.get("label"), cur_id)
                elif cur_id:
                    ACCOUNT_POOL.acquire(account_id=cur_id, timeout=timeout)
                    leased_id = cur_id

                yielded = False
                try:
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=(attempt > 0))
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return
                    engine.start()
                    chat_kw = {"account_id": cur_id, "stop_event": stop_event}
                    if reference_images:
                        chat_kw["reference_images"] = reference_images
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, timeout, **chat_kw
                    ):
                        yielded = True
                        q.put(("data", chunk))
                        if stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    if yielded:
                        break
            if last_exc is not None:
                q.put(("error", last_exc))
        except Exception as exc:
            q.put(("error", exc))
        finally:
            try:
                if leased_id:
                    ACCOUNT_POOL.release(leased_id)
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话清理失败: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if slot_acquired:
                        GEN_LOCK.release()
                    q.put(("done", None))

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            kind, val = q.get()
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    output_format: str | None = None  # webp | png | jpeg
    format: str | None = None
    timeout: int | None = Field(default=None, ge=1, le=86400)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    n: int | None = None
    duration: Any = None
    seconds: Any = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = None
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    attachments: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = None
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    # 多模态附件字段（支持标准及常见兼容别名）
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    media: list | None = None
    attachments: list | None = None
    image: Any = None
    image_url: Any = None
    video: Any = None
    video_url: Any = None
    audio: Any = None
    file: Any = None
    reference_image: str | None = None
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    media: list | None = None
    attachments: list | None = None
    image: Any = None
    image_url: Any = None
    video: Any = None
    video_url: Any = None
    audio: Any = None
    file: Any = None
    reference_image: str | None = None
    tools: list | None = None
    store: bool | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        return {"server": self.server, "username": self.username, "password": password}


class AccountRequest(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: AccountProxy | None = None


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("media_url")
                     or value.get("image") or value.get("video") or value.get("audio")
                     or value.get("file") or value.get("url") or value.get("uri")
                     or value.get("src") or value.get("file_data")
                     or value.get("b64_json") or value.get("data"))
        if isinstance(candidate, dict):
            candidate = (candidate.get("url") or candidate.get("uri")
                         or candidate.get("file_data") or candidate.get("data"))
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


IMAGE_2_MODEL = "muse-image-2.0"
VIDEO_2_MODEL = "muse-video-2.0"

IMAGE_2_MAX_REFS = 10
IMAGE_2_MAX_FILE_BYTES = 50_000_000
IMAGE_2_MAX_TOTAL_BYTES = 10 * IMAGE_2_MAX_FILE_BYTES
IMAGE_2_ALLOWED_MIMES = {
    "image/jpeg", "image/png", "image/gif", "image/webp",
    "image/x-icon", "image/vnd.microsoft.icon",
}
IMAGE_2_OUTPUT_FORMATS = {"webp", "png", "jpeg"}
IMAGE_2_MIN_PIXELS = 262_144
IMAGE_2_MAX_PIXELS = 4_608_000
IMAGE_2_MIN_RATIO = 0.25
IMAGE_2_MAX_RATIO = 4.0

VIDEO_2_MAX_IMAGE_REFS = 20
VIDEO_2_MAX_VIDEO_REFS = 5
VIDEO_2_MAX_AUDIO_REFS = 5
VIDEO_2_MAX_TOTAL_REFS = VIDEO_2_MAX_IMAGE_REFS + VIDEO_2_MAX_VIDEO_REFS + VIDEO_2_MAX_AUDIO_REFS
VIDEO_2_MAX_TOTAL_BYTES = 500 * 1024 * 1024
VIDEO_2_MIN_DURATION = 4
VIDEO_2_MAX_DURATION = 30
VIDEO_2_ASPECT_SPECS = {
    "16:9": ("1280x720", "16:9 宽屏横屏画幅（16:9 widescreen landscape, 1280x720, 720p）"),
    "9:16": ("720x1280", "严格 9:16 竖屏满屏画幅（9:16 vertical portrait, 720x1280, 720p，高大于宽，严禁横屏或黑边）"),
    "4:3":  ("960x720",  "4:3 横向画幅（4:3 aspect ratio, 960x720, 720p）"),
    "3:4":  ("720x960",  "3:4 竖向画幅（3:4 portrait aspect ratio, 720x960, 720p）"),
    "1:1":  ("720x720",  "1:1 正方形画幅（1:1 square aspect ratio, 720x720, 720p）"),
    "21:9": ("1680x720", "21:9 超宽电影画幅（21:9 ultrawide aspect ratio, 1680x720, 720p）"),
}
_VIDEO_2_DIM_TO_RATIO = {dim: ratio for ratio, (dim, _) in VIDEO_2_ASPECT_SPECS.items()}
_NAMED_RATIOS = {"landscape": "16:9", "横屏": "16:9", "portrait": "9:16", "竖屏": "9:16", "square": "1:1", "正方形": "1:1"}


def _is_bool_or_non_int(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    if isinstance(val, int):
        return False
    if isinstance(val, float):
        return not val.is_integer()
    if isinstance(val, str):
        s = val.strip()
        return not bool(re.fullmatch(r"[+-]?\d+", s))
    return True


def _parse_int_duration(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else None
    if isinstance(val, str):
        m = re.fullmatch(r"\s*([+-]?\d+)\s*(?:s|sec|secs|second|seconds|秒)?\s*", val, re.I)
        if m:
            return int(m.group(1))
    return None


def _parse_ratio_expr(val: str) -> tuple[str, float] | None:
    s = (val or "").strip().lower().replace("：", ":")
    if not s or s == "auto":
        return None
    s = _NAMED_RATIOS.get(s, s)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    w, h = float(m.group(1)), float(m.group(2))
    if not (math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0):
        return None
    norm = f"{m.group(1)}:{m.group(2)}"
    return norm, w / h


def _parse_pixel_expr(val: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d+)\s*[x×\*]\s*(\d+)\s*", val or "", re.I)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    return (w, h) if (w > 0 and h > 0) else None


def _align16(n: int) -> int:
    return ((n + 15) // 16) * 16


def _canonical_output_format(fmt: str | None) -> str | None:
    if fmt is None or not str(fmt).strip():
        return None
    f = str(fmt).strip().lower()
    if f.startswith("image/"):
        f = f.split("/", 1)[1]
    if f == "jpg":
        f = "jpeg"
    if f not in IMAGE_2_OUTPUT_FORMATS:
        raise HTTPException(400, f"output_format 不受支持（{fmt}），仅支持 webp、png、jpeg")
    return f


def _normalize_image_request(req: ImageRequest) -> dict:
    model = resolve_model(req.model, default="muse-image")
    is_v2 = model == IMAGE_2_MODEL
    n_val = req.n
    if _is_bool_or_non_int(n_val) or int(n_val) < 1:
        raise HTTPException(400, "n 必须是大于 0 的整数")
    n = int(n_val)
    if is_v2 and n > 4:
        raise HTTPException(400, f"muse-image-2.0 每次请求输出数量仅支持 1–4 张（当前 {n}）")

    raw_fmt = req.output_format if req.output_format is not None else req.format
    out_fmt = _canonical_output_format(raw_fmt)
    if is_v2 and out_fmt is None:
        out_fmt = "webp"

    if is_v2 and any(getattr(req, k) for k in ("videos", "audios", "files")):
        raise HTTPException(400, "muse-image-2.0 仅支持图片参考（JPEG/PNG/GIF/WebP/ICO）")

    raw_ar = (req.aspect_ratio or "").strip()
    raw_sz = (req.size or "").strip()
    resolved_size = req.size or "auto"
    resolved_ar = req.aspect_ratio

    if is_v2:
        ar_parsed = None
        if raw_ar and raw_ar.lower() != "auto":
            ar_parsed = _parse_ratio_expr(raw_ar)
            if not ar_parsed:
                raise HTTPException(400, f"muse-image-2.0 aspect_ratio 格式无效：{raw_ar}")
            if not (IMAGE_2_MIN_RATIO <= ar_parsed[1] <= IMAGE_2_MAX_RATIO):
                raise HTTPException(400, f"muse-image-2.0 输出比例须在 1:4 到 4:1 之间（当前 {raw_ar}）")
            resolved_ar = ar_parsed[0]

        if raw_sz and raw_sz.lower() != "auto":
            sz_as_ratio = _parse_ratio_expr(raw_sz)
            sz_as_px = _parse_pixel_expr(raw_sz)
            if sz_as_ratio:
                if not (IMAGE_2_MIN_RATIO <= sz_as_ratio[1] <= IMAGE_2_MAX_RATIO):
                    raise HTTPException(400, f"muse-image-2.0 输出比例须在 1:4 到 4:1 之间（当前 {raw_sz}）")
                if ar_parsed and abs(sz_as_ratio[1] - ar_parsed[1]) / ar_parsed[1] > 0.02:
                    raise HTTPException(400, f"size ({raw_sz}) 与 aspect_ratio ({raw_ar}) 冲突")
                resolved_ar = sz_as_ratio[0]
                resolved_size = "auto"
            elif sz_as_px:
                w = _align16(sz_as_px[0])
                h = _align16(sz_as_px[1])
                ratio_val = w / h
                pixels = w * h
                if not (IMAGE_2_MIN_RATIO <= ratio_val <= IMAGE_2_MAX_RATIO):
                    raise HTTPException(
                        400, f"muse-image-2.0 输出比例须在 1:4 到 4:1 之间（16 像素对齐后为 {w}x{h}）")
                if not (IMAGE_2_MIN_PIXELS <= pixels <= IMAGE_2_MAX_PIXELS):
                    raise HTTPException(
                        400,
                        f"muse-image-2.0 总像素须在 {IMAGE_2_MIN_PIXELS:,}–{IMAGE_2_MAX_PIXELS:,} 之间"
                        f"（向上取整到 16 倍数后为 {w}x{h} = {pixels:,} 像素）")
                if ar_parsed and abs(ratio_val - ar_parsed[1]) / ar_parsed[1] > 0.15:
                    raise HTTPException(
                        400, f"size ({w}x{h}) 与 aspect_ratio ({resolved_ar}) 比例冲突")
                resolved_size = f"{w}x{h}"
            else:
                raise HTTPException(400, f"muse-image-2.0 size 格式无效（需为 宽x高 或 auto）：{raw_sz}")
        else:
            resolved_size = "auto"

    return {
        "model": model,
        "is_v2": is_v2,
        "n": n,
        "output_format": out_fmt,
        "size": resolved_size,
        "aspect_ratio": resolved_ar,
        "max_files": IMAGE_2_MAX_REFS if is_v2 else MAX_REFERENCE_IMAGES,
        "max_file_bytes": IMAGE_2_MAX_FILE_BYTES if is_v2 else MAX_REFERENCE_IMAGE_BYTES,
        "max_total_bytes": IMAGE_2_MAX_TOTAL_BYTES if is_v2 else MAX_REFERENCE_TOTAL_BYTES,
        "allowed_mimes": IMAGE_2_ALLOWED_MIMES if is_v2 else None,
    }


def _normalize_video_request(req: VideoRequest, kinds: list[str] | None = None) -> dict:
    model = resolve_model(req.model, default="muse-video")
    is_v2 = model == VIDEO_2_MODEL

    if is_v2 and req.n is not None:
        if _is_bool_or_non_int(req.n) or int(req.n) != 1:
            raise HTTPException(400, "muse-video-2.0 每次请求仅支持输出 1 段视频（n=1）")

    raw_dur = req.duration if req.duration is not None else req.seconds
    if raw_dur is None:
        dur = 6
    else:
        parsed_dur = _parse_int_duration(raw_dur)
        if parsed_dur is None:
            raise HTTPException(400, f"视频时长 duration 必须是整数秒（当前 {raw_dur}）")
        dur = parsed_dur
        if is_v2 and not (VIDEO_2_MIN_DURATION <= dur <= VIDEO_2_MAX_DURATION):
            raise HTTPException(
                400, f"muse-video-2.0 时长须为 {VIDEO_2_MIN_DURATION}–{VIDEO_2_MAX_DURATION} 秒整数（当前 {dur} 秒）")

    def _pick_v2_ratio(raw: str | None) -> str | None:
        s = (raw or "").strip().lower().replace("：", ":").replace("×", "x").replace("*", "x").replace("/", ":")
        if not s or s == "auto":
            return None
        s = _NAMED_RATIOS.get(s, s)
        if s in VIDEO_2_ASPECT_SPECS:
            return s
        return _VIDEO_2_DIM_TO_RATIO.get(s)

    ar_raw = (req.aspect_ratio or "").strip()
    sz_raw = (req.size or "").strip()
    resolved_ar = None
    if is_v2:
        r_ar = _pick_v2_ratio(ar_raw)
        r_sz = _pick_v2_ratio(sz_raw)
        if ar_raw and ar_raw.lower() != "auto" and not r_ar:
            raise HTTPException(
                400, f"muse-video-2.0 不支持的输出比例 {ar_raw}；仅支持 16:9、9:16、4:3、3:4、1:1、21:9")
        if sz_raw and sz_raw.lower() != "auto" and not r_sz:
            raise HTTPException(
                400,
                f"muse-video-2.0 不支持的尺寸 {sz_raw}；仅支持 720p 对应规格："
                "1280x720(16:9)、720x1280(9:16)、960x720(4:3)、720x960(3:4)、720x720(1:1)、1680x720(21:9)")
        if r_ar and r_sz and r_ar != r_sz:
            raise HTTPException(400, f"size ({sz_raw}) 与 aspect_ratio ({ar_raw}) 比例冲突")
        resolved_ar = r_ar or r_sz or "16:9"
        resolved_size = VIDEO_2_ASPECT_SPECS[resolved_ar][0]
    else:
        resolved_ar = req.aspect_ratio
        resolved_size = req.size

    res_raw = (req.resolution or "").strip().lower().replace("×", "x")
    if is_v2:
        allowed_res = {"", "auto", "720p", "720"}
        if resolved_size:
            allowed_res.add(resolved_size)
        if res_raw not in allowed_res:
            raise HTTPException(400, f"muse-video-2.0 分辨率仅支持 720p（当前 {req.resolution}）")
        resolved_res = "720p"
    else:
        resolved_res = req.resolution

    if is_v2 and kinds is not None:
        counts = collections.Counter(kinds)
        if counts["document"]:
            raise HTTPException(400, "muse-video-2.0 仅支持参考图片、参考视频与参考音频，不支持文档")
        if counts["image"] > VIDEO_2_MAX_IMAGE_REFS:
            raise HTTPException(400, f"muse-video-2.0 参考图片最多 {VIDEO_2_MAX_IMAGE_REFS} 张（当前 {counts['image']} 张）")
        if counts["video"] > VIDEO_2_MAX_VIDEO_REFS:
            raise HTTPException(400, f"muse-video-2.0 参考视频最多 {VIDEO_2_MAX_VIDEO_REFS} 段（当前 {counts['video']} 段）")
        if counts["audio"] > VIDEO_2_MAX_AUDIO_REFS:
            raise HTTPException(400, f"muse-video-2.0 参考音频最多 {VIDEO_2_MAX_AUDIO_REFS} 段（当前 {counts['audio']} 段）")

    return {
        "model": model,
        "is_v2": is_v2,
        "duration": dur,
        "aspect_ratio": resolved_ar,
        "size": resolved_size,
        "resolution": resolved_res,
        "max_files": VIDEO_2_MAX_TOTAL_REFS if is_v2 else MAX_REFERENCE_IMAGES,
        "max_total_bytes": VIDEO_2_MAX_TOTAL_BYTES if is_v2 else MAX_REFERENCE_TOTAL_BYTES,
    }


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None,
                    max_files: int = MAX_REFERENCE_IMAGES) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > max_files:
        raise HTTPException(400, f"参考素材最多 {max_files} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest, max_files: int | None = None) -> list[str]:
    limit = max_files if max_files is not None else MAX_REFERENCE_IMAGES
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req), max_files=limit)


def _video_references(req: VideoRequest, max_files: int | None = None) -> list[str]:
    limit = max_files if max_files is not None else (
        VIDEO_2_MAX_TOTAL_REFS if resolve_model(req.model, default="muse-video") == VIDEO_2_MODEL
        else MAX_REFERENCE_IMAGES
    )
    return _reference_list(
        req.images, [req.reference_image, req.image_url, req.image], "images",
        _extra_media(req), max_files=limit)


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("张", "图片"), "video": ("段", "视频"),
                "audio": ("段", "音频"), "document": ("份", "文档")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# 工作台提示词用 [图N] / [视频N] / [音频N] 指代素材，按同类顺序编号（与上传顺序一致）。
# muse 不认识这些标记，所以把「标记 -> 第几个附件」写进提示词。
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]")


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        parts.append(f"[{_KIND_TOKENS[kind]}{seen[kind]}] 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None, spec: dict | None = None) -> str:
    spec = spec or _normalize_image_request(r)
    _image_references(r, max_files=spec["max_files"])
    user_prompt = (r.prompt or "").strip()
    param_parts: list[str] = []
    n = spec["n"]
    if n > 1:
        param_parts.append(f"数量 {n} 张")
    ar = ((spec.get("aspect_ratio") if spec["is_v2"] else r.aspect_ratio) or "").strip()
    sz = ((spec.get("size") if spec["is_v2"] else r.size) or "").strip()
    if ar and ar.lower() != "auto":
        param_parts.append(f"比例 {ar}")
    if sz and sz.lower() != "auto":
        param_parts.append(f"尺寸 {sz}")
    explicit_fmt = r.output_format if r.output_format is not None else r.format
    if explicit_fmt and spec.get("output_format"):
        param_parts.append(f"格式 {spec['output_format'].upper()}")
    if r.extra and r.extra.strip():
        param_parts.append(r.extra.strip())
    if not param_parts:
        return user_prompt
    param_line = "参数：" + "，".join(param_parts)
    return f"{user_prompt}\n{param_line}" if user_prompt else param_line


_AUDIO_FORMAT_MIME = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "ogg": "audio/ogg", "flac": "audio/flac", "aac": "audio/aac", "opus": "audio/opus",
}


def _extract_item_media_ref(item: dict) -> tuple[str | None, str]:
    """从 OpenAI/常见多模态 content 数组项提取单个参考素材引用及提示标签。"""
    t = (item.get("type") or "").strip().lower()
    if t in ("image_url", "input_image", "image"):
        ref = _image_value(item.get("image_url") if "image_url" in item else item)
        return ref, "图片"
    if t in ("video_url", "input_video", "video"):
        ref = _image_value(item.get("video_url") if "video_url" in item else item)
        return ref, "视频"
    if t in ("input_audio", "audio_url", "audio"):
        src = item.get("input_audio") if isinstance(item.get("input_audio"), dict) else (
            item.get("audio_url") if "audio_url" in item else item
        )
        if isinstance(src, dict) and src.get("data") and not str(src.get("data")).startswith(("data:", "http://", "https://")):
            fmt = str(src.get("format") or "").strip().lower()
            mime = _AUDIO_FORMAT_MIME.get(fmt)
            data_str = str(src["data"]).strip()
            ref = f"data:{mime};base64,{data_str}" if mime else data_str
            return ref, "音频"
        return _image_value(src), "音频"
    if t == "inline_data" and isinstance(item.get("inline_data"), dict):
        inl = item["inline_data"]
        data_str = str(inl.get("data") or "").strip()
        if data_str:
            mime = str(inl.get("mime_type") or "").strip().lower()
            ref = data_str if data_str.startswith("data:") else (f"data:{mime};base64,{data_str}" if mime else data_str)
            kind = "视频" if mime.startswith("video/") else "音频" if mime.startswith("audio/") else "图片" if mime.startswith("image/") else "文档"
            return ref, kind
    if t == "document" and isinstance(item.get("source"), dict):
        src = item["source"]
        if src.get("type") == "base64" and src.get("data"):
            mime = str(src.get("media_type") or "application/pdf").strip().lower()
            return f"data:{mime};base64,{str(src['data']).strip()}", "文档"
        return _image_value(src), "文档"
    if t in ("file", "input_file", "file_url", "media", "media_url", "attachment"):
        src = item.get("file") if isinstance(item.get("file"), dict) else (
            item.get("media") if isinstance(item.get("media"), dict) else item
        )
        ref = _image_value(src)
        return ref, ("媒体" if t in ("media", "media_url") else "文档")
    return None, ""


def _content_text(content, refs: list[str] | None = None) -> str:
    """把 OpenAI 的 content 归一成纯文本，并在提供 refs 时收集内联多模态素材。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = (item.get("type") or "").strip().lower()
                if t in ("", "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                else:
                    ref, label = _extract_item_media_ref(item)
                    if ref is not None:
                        if refs is not None:
                            refs.append(ref)
                            parts.append(f"[附件{len(refs)}:{label}]")
                        else:
                            parts.append(f"[{label}]")
                    elif label:
                        parts.append(f"[{label}]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def _append_ref_group(refs: list[str], values: Any, field: str, labels: list[str] | None = None, tag: str = "附件") -> None:
    if values is None:
        return
    if not isinstance(values, list):
        raise HTTPException(400, f"{field} 必须是数组")
    for index, value in enumerate(values):
        ref = _image_value(value)
        if not ref:
            raise HTTPException(400, f"{field}[{index}] 不是有效素材引用")
        refs.append(ref)
        if labels is not None:
            labels.append(f"[附件{len(refs)}:{tag}]")


def _extract_chat_inputs(messages: list[ChatMessage], req) -> tuple[list[ChatMessage], list[str]]:
    """从对话消息与顶层媒体字段中提取标准化文本消息与有序参考素材列表。"""
    refs: list[str] = []
    normalized: list[ChatMessage] = []
    for m in messages:
        text = _content_text(m.content, refs=refs) if isinstance(m.content, list) else (
            str(m.content) if m.content is not None else ""
        )
        msg_tags: list[str] = []
        for field, tag in (("images", "图片"), ("videos", "视频"), ("audios", "音频"),
                           ("files", "文档"), ("attachments", "附件")):
            _append_ref_group(refs, getattr(m, field, None), field, msg_tags, tag)
        if msg_tags:
            text = (text + "\n" + " ".join(msg_tags)).strip() if text else " ".join(msg_tags)
        normalized.append(ChatMessage(
            role=m.role, content=text, name=m.name,
            tool_call_id=m.tool_call_id, tool_calls=m.tool_calls,
        ))

    for field in ("reference_image", "image_url", "image", "video_url", "video", "audio", "file"):
        val = getattr(req, field, None)
        if val is not None:
            ref = _image_value(val)
            if ref:
                refs.append(ref)
    for field in ("images", "videos", "audios", "files", "media", "attachments"):
        _append_ref_group(refs, getattr(req, field, None), field)

    if len(refs) > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(refs)} 个）")
    return normalized, refs


def _build_multimodal_chat_prompt(messages: list[ChatMessage], raw_prompt: str | None,
                                  prepared_refs: list[str]) -> str:
    prompt = build_chat_prompt(messages) or (raw_prompt or "").strip()
    if prepared_refs:
        kinds = _reference_kinds(prepared_refs)
        legend = _reference_legend(kinds)
        if not prompt:
            prompt = "请结合我上传的参考附件进行理解、分析并回答。"
        at_hint = "；提示词中的 @图N/@图片N/@视频N/@音频N/@文档N 与上述编号一致" if re.search(r"@(?:图片?|视频|音频|文档)\d+", prompt) else ""
        prompt = f"（本次附带了 {_describe_kinds(kinds)}；{legend}{at_hint}）\n{prompt}"
    return prompt


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # 部分客户端的 assistant 消息只带 tool_calls、没有正文
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "【请求调用工具】" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"背景与任务设定：\n{sys_text}")
    for role, text in turns:
        label = "助手" if role == "assistant" else "用户"
        parts.append(f"{label}：\n{text}")
    return "\n\n".join(parts)


# ------------------------- 工具调用（function calling）适配 -------------------------
# muse.ai 的网页模型**不会**返回结构化的 tool_calls，所以这里做一层协议适配：
#   1) 请求带 tools 时，把工具定义翻译成提示词里的【工具调用协议】；
#   2) 模型按协议输出 ```json {"tool": "...", "arguments": {...}} ```；
#   3) 我们把这段解析回 OpenAI 的 tool_calls 交给下游 agent。
#
# 注意：这是"尽力适配"而非保证 —— 目标模型是通用对话模型，没有针对
# function calling 做微调，遵守协议的程度需要实测观察。
_TOOL_PROTOCOL_HEAD = """你可以根据需要调用以下工具来协助用户完成任务。
若需调用工具，请直接输出如下格式的 JSON 代码块（不要包含其他多余解释）：
```json
{"name": "<工具名>", "arguments": {<参数>}}
```
如果需要调用多个工具，请输出包含多个对象的 JSON 数组。
如果无需调用工具，请直接用自然语言回答。

可用工具列表：
"""


def _describe_params(params) -> str:
    """把 JSON Schema 的参数描述成易读的多行文本。"""
    if not isinstance(params, dict):
        return "      （无参数）"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      （无参数）"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "必填" if name in required else "可选",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """把 tools 定义翻译成提示词片段（没有工具时返回空串）。

    同时兼容 Chat Completions 的 `{"type":"function","function":{...}}`
    和 Responses API 的 `{"type":"function","name":...,"parameters":...}`。
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   参数：\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """把解析出的 JSON 转成 OpenAI tool_calls；不像工具调用就返回 None。"""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """从模型输出里抽出工具调用。

    返回 (tool_calls, 剩余文本)；抽不到就返回 (None, 原文)。
    支持多种形态：
    1) ```json ... ``` 代码块；
    2) 裸 JSON（或带有前导 json/JSON 关键字）；
    3) 文本中内嵌的完整 JSON 对象或数组。
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None, spec: dict | None = None) -> str:
    spec = spec or _normalize_video_request(r, kinds=kinds)
    _video_references(r, max_files=spec["max_files"])
    user_prompt = (r.prompt or "").strip()
    ar = ((spec.get("aspect_ratio") if spec["is_v2"] else r.aspect_ratio) or "").strip()
    sz = ((spec.get("size") if spec["is_v2"] else r.size) or "").strip()
    dur = spec["duration"]

    param_parts: list[str] = []
    if ar and sz:
        param_parts.append(f"比例 {ar}（{sz}）")
    elif ar:
        param_parts.append(f"比例 {ar}")
    elif sz:
        param_parts.append(f"尺寸 {sz}")
    param_parts.append(f"时长 {dur} 秒")
    if spec.get("resolution"):
        param_parts.append(f"分辨率 {spec['resolution']}")
    if r.extra and r.extra.strip():
        param_parts.append(r.extra.strip())

    param_line = "参数：" + "，".join(param_parts)
    return f"{user_prompt}\n{param_line}" if user_prompt else param_line


def media_url(name: str) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。public_base 为空时退回相对路径。
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- cookie 与文档解析 -------------------------
def _strip_cookie_prefix(text: str) -> str:
    """兼容从浏览器请求头整行复制的 `cookie: ...` 前缀。"""
    s = (text or "").strip()
    if s.lower().startswith("cookie:"):
        s = s.split(":", 1)[1].strip()
    return s


def _extract_browser_cookie_list(items: list) -> tuple[dict[str, str], dict[str, int]]:
    """从浏览器 Cookie 插件导出的 JSON 数组（含 name/value/domain）提取 muse.ai cookie。"""
    cookies: dict[str, str] = {}
    exps: dict[str, int] = {}
    has_domain = any(isinstance(it, dict) and it.get("domain") for it in items)
    for it in items:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        value = it.get("value")
        if not name or value is None:
            continue
        domain = str(it.get("domain") or "").lower()
        if has_domain and domain and "muse.ai" not in domain:
            continue
        cookies[name] = str(value)
        raw_exp = it.get("expirationDate") if it.get("expirationDate") is not None else it.get("expires")
        try:
            exp_ts = int(float(raw_exp))
            if exp_ts > 0:
                exps[name] = exp_ts
        except (TypeError, ValueError):
            pass
    return cookies, exps


def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / 浏览器导出的 Cookie JSON 数组 / Set-Cookie 行解析成 dict。"""
    text = _strip_cookie_prefix(text)
    if not text:
        return {}
    if text.startswith("{") or text.startswith("["):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                if isinstance(obj.get("cookies"), dict):
                    return {str(k): str(v) for k, v in obj["cookies"].items() if v is not None}
                return {str(k): str(v) for k, v in obj.items() if v is not None and isinstance(v, (str, int, float))}
            if isinstance(obj, list):
                ck, _ = _extract_browser_cookie_list(obj)
                if ck:
                    return ck
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def _split_labeled_line(line: str) -> tuple[str, str]:
    """拆分单行 `标签 | cookie串` / `标签----cookie串` / `标签\\tcookie串`。"""
    for sep in ("|", "----", "\t"):
        if sep in line:
            head, tail = line.split(sep, 1)
            if "=" not in head and tail.strip():
                return head.strip(), tail.strip()
    return "", line


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """批量导入：每行 `标签 | cookie串` 或 `标签----cookie串`，标签可省略。"""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label, body = _split_labeled_line(line)
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


def _decode_document_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise HTTPException(400, "无法识别文件编码，请将文档保存为 UTF-8 或 GBK 编码")


def _parse_netscape_cookies(lines: list[str], default_label: str = "") -> list[tuple[str, dict[str, str], dict[str, int]]]:
    """解析 Netscape cookies.txt 格式，提取 muse.ai 域名的 Cookie。"""
    cookies: dict[str, str] = {}
    exps: dict[str, int] = {}
    for raw in lines:
        s = raw.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        if s.startswith("#HttpOnly_"):
            s = s[len("#HttpOnly_"):]
        parts = s.split("\t")
        if len(parts) < 7:
            continue
        domain, _, _, _, expiry_str, name, value = parts[:7]
        if "muse.ai" not in domain.lower():
            continue
        name = name.strip()
        if name:
            cookies[name] = value.strip()
            try:
                exp_ts = int(float(expiry_str))
                if exp_ts > 0:
                    exps[name] = exp_ts
            except (TypeError, ValueError):
                pass
    return [(default_label, cookies, exps)] if cookies else []


def _parse_json_accounts(obj: Any, default_label: str = "") -> list[tuple[str, dict[str, str], dict[str, int]]]:
    """解析多种 JSON 结构：accounts.json、单账号对象、浏览器 Cookie 数组、字符串列表等。"""
    out: list[tuple[str, dict[str, str], dict[str, int]]] = []
    if isinstance(obj, dict):
        if isinstance(obj.get("accounts"), list):
            return _parse_json_accounts(obj["accounts"], default_label=default_label)
        raw_ck = obj.get("cookies")
        if isinstance(raw_ck, dict) or isinstance(raw_ck, str):
            ck = {str(k): str(v) for k, v in raw_ck.items() if v} if isinstance(raw_ck, dict) else parse_cookie_text(raw_ck)
            exp_src = obj.get("cookies_exp") or obj.get("expires") or {}
            exps = {str(k): int(v) for k, v in exp_src.items() if _pos(v)} if isinstance(exp_src, dict) else {}
            if ck:
                out.append((str(obj.get("label") or default_label).strip(), ck, exps))
            return out
        ck = {str(k): str(v) for k, v in obj.items() if v is not None and isinstance(v, (str, int, float))}
        if ck:
            out.append((default_label, ck, {}))
        return out

    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) and "name" in x and "value" in x for x in obj):
            ck, exps = _extract_browser_cookie_list(obj)
            if ck:
                out.append((default_label, ck, exps))
            return out
        for idx, item in enumerate(obj, 1):
            fallback = f"{default_label}-{idx}" if default_label else ""
            if isinstance(item, str):
                label, body = _split_labeled_line(item.strip())
                ck = parse_cookie_text(body)
                if ck:
                    out.append((label or fallback, ck, {}))
            elif isinstance(item, dict):
                label = str(item.get("label") or item.get("name") or item.get("id") or fallback).strip()
                raw_ck = item.get("cookies") if item.get("cookies") is not None else (
                    item.get("cookie_header") or item.get("cookie")
                )
                if isinstance(raw_ck, dict):
                    ck = {str(k): str(v) for k, v in raw_ck.items() if v}
                elif isinstance(raw_ck, str):
                    ck = parse_cookie_text(raw_ck)
                elif isinstance(raw_ck, list):
                    ck, _ = _extract_browser_cookie_list(raw_ck)
                else:
                    ck = {str(k): str(v) for k, v in item.items()
                          if k not in ("label", "name", "id", "expires", "cookies_exp", "proxy")
                          and v is not None and isinstance(v, (str, int, float))}
                exp_src = item.get("cookies_exp") or item.get("expires") or {}
                exps = {str(k): int(v) for k, v in exp_src.items() if _pos(v)} if isinstance(exp_src, dict) else {}
                if ck:
                    out.append((label, ck, exps))
    return out


def _parse_csv_accounts(text: str, default_label: str = "") -> list[tuple[str, dict[str, str], dict[str, int]]]:
    """解析 CSV 账号文档（支持带表头 label,cookie 或无表头 1~2 列）。"""
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        return []
    label_idx, cookie_idx = 0, 1
    start = 0
    header = [c.strip().lower() for c in rows[0]]
    label_headers = {"label", "name", "account", "账号", "标签", "备注"}
    cookie_headers = {"cookie", "cookies", "cookie_header", "token"}
    if any(h in label_headers or h in cookie_headers for h in header):
        start = 1
        label_idx = next((i for i, h in enumerate(header) if h in label_headers), -1)
        cookie_idx = next((i for i, h in enumerate(header) if h in cookie_headers), -1)
        if cookie_idx < 0:
            cookie_idx = 1 if len(header) > 1 and label_idx == 0 else 0

    out: list[tuple[str, dict[str, str], dict[str, int]]] = []
    for idx, row in enumerate(rows[start:], 1):
        if row[0].strip().startswith("#"):
            continue
        if len(row) == 1:
            label, body = _split_labeled_line(row[0].strip())
        elif start == 1:
            label = row[label_idx].strip() if 0 <= label_idx < len(row) else ""
            body = row[cookie_idx].strip() if 0 <= cookie_idx < len(row) else ""
        else:
            c0, c1 = row[0].strip(), row[1].strip()
            if "=" in c0 and "=" not in c1:
                label, body = c1, c0
            elif "=" in c0 and not c1:
                label, body = "", c0
            else:
                label, body = c0, c1
        ck = parse_cookie_text(body)
        if ck:
            lbl = label or (f"{default_label}-{idx}" if default_label and len(rows[start:]) > 1 else default_label)
            out.append((lbl, ck, {}))
    return out


def parse_accounts_document(text: str, filename: str = "",
                            default_label: str = "") -> list[tuple[str, dict[str, str], dict[str, int]]]:
    """统一解析批量导入文档（JSON / CSV / Netscape cookies.txt / TXT 多行）。"""
    raw = (text or "").strip()
    if not raw:
        return []
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".json" or raw.startswith("{") or raw.startswith("["):
        try:
            return _parse_json_accounts(json.loads(raw), default_label=default_label)
        except Exception as exc:
            if ext == ".json":
                raise HTTPException(400, f"JSON 文档格式错误: {exc}") from exc

    lines = raw.splitlines()
    if any(ln.lstrip().startswith("# Netscape HTTP Cookie File") for ln in lines[:5]) or any(
        len(ln.split("\t")) >= 7 and ln.split("\t")[3].upper() in ("TRUE", "FALSE")
        for ln in lines[:20] if ln.strip() and not ln.lstrip().startswith("#")
    ):
        parsed = _parse_netscape_cookies(lines, default_label=default_label)
        if parsed:
            return parsed

    if ext == ".csv":
        return _parse_csv_accounts(raw, default_label=default_label)

    out: list[tuple[str, dict[str, str], dict[str, int]]] = []
    valid_lines = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
    for idx, line in enumerate(valid_lines, 1):
        label, body = _split_labeled_line(line)
        ck = parse_cookie_text(body)
        if ck:
            lbl = label or (f"{default_label}-{idx}" if default_label and len(valid_lines) > 1 else default_label)
            out.append((lbl, ck, {}))
    return out


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items() if v.get("value")}
        # 有效期要「合并」而不是「覆盖」：会话 cookie 读回的 expires 是 -1，
        # 若整体覆盖会把原有有效期记录清空（实测踩过这个坑）。
        exps = dict(acc.get("cookies_exp") or {})
        exps.update({k: v["expires"] for k, v in live.items()
                     if _pos(v.get("expires"))})
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        store.update_account(acc_id, cookies={**cur, **new_vals},
                             cookies_exp=exps, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None,
                    engine_options: dict | None = None) -> tuple[dict, str | None]:
    if not any(a.get("enabled", True) and a.get("cookies") for a in store.accounts):
        raise MuseGenerationError("没有可用的生成账号，请检查账号池")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    if (kind == "video" and not account_id and VIDEO_HEDGE and _overload_recent()
            and _idle_account_count() >= 2 and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout,
                                      engine_options=engine_options)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout,
                                      engine_options=engine_options)
    finally:
        GEN_LOCK.release()


def _idle_account_count() -> int:
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in store.accounts
               if a.get("enabled", True) and a.get("cookies") and a.get("id") not in busy)


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout,
                           engine_options: dict | None = None):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index], engine_options=engine_options)
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            GEN_LOCK.release()

    log.warning("【并行生成】muse.ai 近 %.0f 分钟内出现过载，本次视频同时在 2 个账号上生成，先出片者为准",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("【并行生成】第 %d 路先出片（账号 %s），已取消另一路", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None,
                    engine_options: dict | None = None) -> tuple[dict, str | None]:
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    cur_acc = lease(account_id=account_id, preferred_id=None, rotate=True)
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; a temporary Muse media outage
        # (MuseServiceBusyError) earns up to BUSY_RETRIES extra attempts after a pause.
        attempt_limit, busy_used, attempt, first_busy = 2, 0, -1, None
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if cancelled():
                raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
            # Preserve the original failure, including a refusal at the deadline boundary.
            if isinstance(last_exc, MuseModelRefusalError) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("生成时限已到（不含排队时间），已停止等待")
            if busy:
                # Each Muse turn already retries internally for minutes; only start
                # another one when it can still finish inside the generation budget.
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse 媒体服务暂时不可用，%.0f 秒后第 %d 次重试", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if old_id:
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    alt = lease(rotate=True, force_rotate=True)
                except (MuseAuthError, MuseGenerationError):
                    raise last_exc
                cur_acc = alt
                # An outage is not tied to the account, so the same one may retry it.
                if not alt or (old_id and alt["id"] == old_id and not busy):
                    break
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            try:
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=(attempt > 0))
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = dict(engine_options or {})
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    # Stopped on purpose: not an account fault and never retried.
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                last_exc = _record_generation_failure(cur_acc, exc)
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            ACCOUNT_POOL.release(cur_acc.get("id"))
        engine.close_current_page()
        _clear_account_proxy()


def _record_generation_failure(cur_acc: dict, exc: Exception) -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"代理异常: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseGenerationError):
        store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"生成失败: {exc}")


_ORIG_RUN_GEN = _run_generation
_ORIG_RUN_GEN_LOCKED = _run_generation_locked
_STOP_BACKGROUND = threading.Event()
_DECOUPLED_LOCK = threading.Lock()
_ACTIVE_DECOUPLED_IDS: set[str] = set()


def _can_use_decoupled() -> bool:
    return (
        _run_generation is _ORIG_RUN_GEN
        and _run_generation_locked is _ORIG_RUN_GEN_LOCKED
        and type(engine).generate is MuseEngine.generate
        and "generate" not in engine.__dict__
    )


def _complete_task_record(tid: str, kind: str, res: dict, acc_id: str | None,
                          timing_fields: dict, spec: dict):
    if kind == "video":
        vurl = media_url(res["filename"])
        store.update_task(
            tid, status="completed", progress=100, account=acc_id,
            **timing_fields,
            url=vurl,
            video={"url": vurl},
            result={"url": vurl,
                    "filename": res["filename"],
                    "bytes": res.get("size", res.get("bytes", 0)),
                    "kind": res.get("kind", kind),
                    "duration": spec.get("duration"),
                    "resolution": spec.get("resolution"),
                    "aspect_ratio": spec.get("aspect_ratio"),
                    "size": spec.get("size")},
        )
        return
    raw_items = res.get("items") if isinstance(res.get("items"), list) and res.get("items") else [res]
    stored_items = [
        {
            **{k: entry[k] for k in ("filename", "size", "kind", "w", "h", "output_format")
               if k in entry and entry[k] is not None},
            "url": media_url(entry["filename"]),
        }
        for entry in raw_items
    ]
    first = stored_items[0]
    store.update_task(
        tid, status="completed", progress=100, account=acc_id,
        **timing_fields,
        url=first["url"],
        urls=[x["url"] for x in stored_items],
        result={**first, "items": stored_items},
    )


def _run_decoupled_async_task(tid: str, kind: str, prompt: str, timeout: int,
                              spec: dict, engine_opts: dict,
                              ref_images: list[str] | None = None,
                              resume: bool = False):
    """提交与轮询解耦执行器：提交拿到 thread_url 后立即释放并发槽与账号锁，按周期轻巡检并支持重启续询。"""
    with _DECOUPLED_LOCK:
        if tid in _ACTIVE_DECOUPLED_IDS:
            return
        _ACTIVE_DECOUPLED_IDS.add(tid)

    snap = store.get_task(tid) or {}
    timing = TaskTiming(store, tid)
    if resume:
        timing.started = bool(snap.get("started_at"))
        timing.queue_elapsed = float(snap.get("queue_elapsed") or 0.0)

    def _finish_fields() -> dict:
        if resume:
            total = round(max(0.0, time.time() - float(snap.get("created_at") or time.time())), 1)
            q_el = round(float(snap.get("queue_elapsed") or 0.0), 1)
            return {"elapsed": round(max(0.0, total - q_el), 1), "queue_elapsed": q_el, "total_elapsed": total}
        return timing.finish()

    deadline_ts = float(snap.get("deadline_ts") or (time.time() + max(1, int(timeout))))
    store.update_task(tid, deadline_ts=deadline_ts, expect=kind)
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    queued_so_far = float(snap.get("queue_elapsed") or 0.0)

    def _with_browser_lease(account_id=None, force_rotate=False, fn=None):
        nonlocal queued_so_far, deadline_ts
        if not any(a.get("enabled", True) and a.get("cookies") for a in store.accounts):
            raise MuseGenerationError("没有可用的生成账号，请检查账号池")
        t_q0 = time.monotonic()
        rem_q = max(0.001, queue_timeout - queued_so_far) if queue_timeout else None
        if not GEN_LOCK.acquire(timeout=rem_q):
            raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
        cur_acc = None
        try:
            wait_acc = max(0.001, queue_timeout - (queued_so_far + time.monotonic() - t_q0)) if queue_timeout else None
            cur_acc = ACCOUNT_POOL.acquire(
                account_id=account_id, preferred_id=None,
                rotate=(account_id is None), force_rotate=force_rotate, timeout=wait_acc,
            )
            waited = time.monotonic() - t_q0
            cur_lease = store.get_task(tid) or snap
            if not cur_lease.get("started_at"):
                queued_so_far += waited
                timing.queued(queued_so_far)
                if not resume:
                    # 排队等待时间不侵占提交/生成超时预算
                    deadline_ts += waited
                    store.update_task(tid, deadline_ts=deadline_ts)
            _bind_account_proxy(cur_acc)
            refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=force_rotate)
            if refreshed:
                cur_acc = refreshed
            engine.start()
            return fn(cur_acc), cur_acc["id"]
        finally:
            if cur_acc:
                try:
                    engine.close_current_page()
                finally:
                    _clear_account_proxy()
                    ACCOUNT_POOL.release(cur_acc.get("id"))
            GEN_LOCK.release()

    try:
        attempt = 0
        busy_used = 0
        attempt_limit = 2
        last_exc: Exception | None = None
        poll_interval = float(CFG.video_poll_interval if kind == "video" else CFG.image_poll_interval)
        first_poll_delay = float(CFG.video_poll_delay if kind == "video" else CFG.image_poll_delay)
        refresh_every = int(CFG.poll_refresh_every)
        max_poll_errors = int(CFG.poll_max_errors)

        while time.time() < deadline_ts and not _STOP_BACKGROUND.is_set():
            cur = store.get_task(tid)
            if not cur or cur.get("status") in ("completed", "failed"):
                return
            turl = cur.get("thread_url") or ""
            if not turl:
                if attempt >= attempt_limit:
                    raise (last_exc or MuseGenerationError("任务提交失败"))
                attempt += 1
                try:
                    def _do_submit(acc):
                        timing.acquired()
                        timing.account(acc["id"], attempt)
                        store.update_task(tid, progress=15, account=acc["id"])
                        rem = max(5.0, deadline_ts - time.time())
                        return engine.submit_task(
                            acc["cookies"], prompt, expect=kind, timeout=rem,
                            expires=acc.get("cookies_exp"), account_id=acc["id"],
                            on_progress=lambda p: store.update_task(tid, progress=p),
                            reference_images=ref_images,
                            initial_wait=CFG.submit_wait,
                            on_thread=lambda u: store.update_task(tid, thread_url=u, account=acc["id"]),
                            **engine_opts,
                        )

                    sub, used_id = _with_browser_lease(force_rotate=(attempt > 1), fn=_do_submit)
                    store.mark(used_id, True, "")
                    _sync_cookies(used_id)
                    if sub.get("done"):
                        _complete_task_record(tid, kind, sub["result"], used_id, _finish_fields(), spec)
                        return
                    turl = sub.get("thread_url") or ""
                    store.update_task(
                        tid, thread_url=turl, account=used_id, progress=45,
                        upload_hashes=sub.get("upload_hashes") or [],
                        baseline_sources=sub.get("baseline_sources") or [],
                    )
                    log.info("【解耦提交】任务 %s 已建线程并释放锁，进入轻轮询 -> %s", tid, turl)
                    last_exc = None
                except MuseModelRefusalError:
                    raise
                except MuseServiceBusyError as exc:
                    _note_overload()
                    last_exc = exc
                    if busy_used < BUSY_RETRIES and (deadline_ts - time.time()) > BUSY_RETRY_DELAY + 30:
                        busy_used += 1
                        attempt_limit += 1
                        timing.error(str(exc))
                        if _STOP_BACKGROUND.wait(BUSY_RETRY_DELAY):
                            return
                        continue
                    raise
                except (MuseAuthError, MuseGenerationError, MuseProxyError) as exc:
                    last_exc = exc
                    timing.error(str(exc))
                    cur_after = store.get_task(tid) or cur
                    if cur_after.get("account") and isinstance(exc, MuseAuthError):
                        store.mark(cur_after["account"], False, str(exc))
                    if attempt >= attempt_limit:
                        raise
                    continue

            # Phase 2: 轻轮询已建立的 thread_url（每轮仅占用 1~2 秒）
            poll_idx = 0
            consec_poll_err = 0
            if resume:
                wait_first = 0.2
            else:
                wait_first = first_poll_delay if first_poll_delay > 0 else poll_interval
                rem_budget = max(0.0, deadline_ts - time.time())
                if rem_budget > 1.0 and wait_first >= rem_budget:
                    wait_first = max(0.5, rem_budget * 0.5)
            while time.time() < deadline_ts and not _STOP_BACKGROUND.is_set():
                step_wait = min(wait_first, max(0.05, deadline_ts - time.time()))
                if step_wait > 0 and _STOP_BACKGROUND.wait(step_wait):
                    return
                if time.time() >= deadline_ts:
                    break
                wait_first = poll_interval
                cur = store.get_task(tid)
                if not cur or cur.get("status") in ("completed", "failed"):
                    return
                turl = cur.get("thread_url") or ""
                if not turl:
                    break
                aid = cur.get("account")
                try:
                    def _do_poll(acc):
                        return engine.poll_thread(
                            acc["cookies"], turl, expect=kind,
                            expires=acc.get("cookies_exp"), account_id=acc["id"],
                            upload_hashes=cur.get("upload_hashes"),
                            baseline_sources=cur.get("baseline_sources"),
                            expected_count=engine_opts.get("expected_count", 1),
                            output_format=engine_opts.get("output_format"),
                            refresh=(refresh_every > 0 and poll_idx > 0 and poll_idx % refresh_every == 0),
                            on_progress=lambda p: store.update_task(tid, progress=p),
                        )

                    polled, used_id = _with_browser_lease(account_id=aid, fn=_do_poll)
                    consec_poll_err = 0
                    store.mark(used_id, True, "")
                    _sync_cookies(used_id)
                    if polled.get("done"):
                        _complete_task_record(tid, kind, polled["result"], used_id, _finish_fields(), spec)
                        return
                    poll_idx += 1
                except MuseModelRefusalError:
                    raise
                except MuseServiceBusyError as exc:
                    _note_overload()
                    last_exc = exc
                    if not resume and busy_used < BUSY_RETRIES and (deadline_ts - time.time()) > BUSY_RETRY_DELAY + 30:
                        busy_used += 1
                        attempt_limit += 1
                        store.update_task(tid, thread_url="", error=None, last_error=str(exc))
                        if _STOP_BACKGROUND.wait(BUSY_RETRY_DELAY):
                            return
                        break
                    raise
                except MuseAuthError as exc:
                    if aid:
                        store.mark(aid, False, str(exc))
                    raise
                except Exception as exc:  # noqa: BLE001
                    consec_poll_err += 1
                    timing.error(str(exc))
                    log.warning("巡检任务 %s 线程异常（第 %d 次）: %s", tid, consec_poll_err, exc)
                    if consec_poll_err >= max_poll_errors:
                        raise MuseGenerationError(f"连续巡检线程失败: {exc}") from exc
                    poll_idx += 1

        if _STOP_BACKGROUND.is_set():
            return
        raise MuseGenerationError("等待生成超时，未出现新的生成结果")
    except Exception as exc:  # noqa: BLE001
        if not _STOP_BACKGROUND.is_set():
            store.update_task(tid, status="failed", error=str(exc), **_finish_fields())
    finally:
        with _DECOUPLED_LOCK:
            _ACTIVE_DECOUPLED_IDS.discard(tid)


def _resume_decoupled_task(task: dict):
    tid = task["id"]
    kind = task.get("kind") or "video"
    timeout = int(CFG.video_timeout if kind == "video" else CFG.image_timeout)
    spec = {
        "model": task.get("model") or (VIDEO_2_MODEL if kind == "video" else IMAGE_2_MODEL),
        "n": task.get("n") or 1,
        "size": task.get("size"),
        "aspect_ratio": task.get("aspect_ratio"),
        "output_format": task.get("output_format"),
        "duration": task.get("duration"),
        "resolution": task.get("resolution"),
    }
    engine_opts = {
        "expected_count": int(task.get("n") or 1),
        "output_format": task.get("output_format"),
    }
    threading.Thread(
        target=_run_decoupled_async_task,
        args=(tid, kind, task.get("api_prompt") or task.get("prompt") or "", timeout, spec, engine_opts),
        kwargs={"resume": True},
        daemon=True,
        name=f"muse-resume-{tid[:8]}",
    ).start()


# ------------------------- 基础接口 -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": MODELS}


# ------------------------- 生图 -------------------------
def _image_response(req: ImageRequest, res: dict, spec: dict | None = None) -> dict:
    raw_items = res.get("items") if isinstance(res.get("items"), list) and res.get("items") else [res]
    data_items = []
    for entry in raw_items:
        item = {
            "revised_prompt": req.prompt,
            "url": media_url(entry["filename"]),
            "size": (spec or {}).get("size") or req.size or "auto",
            "kind": entry.get("kind", "image"),
            "bytes": entry["size"],
        }
        fmt = entry.get("output_format") or (spec or {}).get("output_format")
        if fmt:
            item["output_format"] = fmt
        if entry.get("w") and entry.get("h"):
            item["width"] = entry["w"]
            item["height"] = entry["h"]
        if req.response_format == "b64_json":
            fpath = entry.get("path") or os.path.join(CFG.media_dir, entry["filename"])
            with open(fpath, "rb") as f:
                item["b64_json"] = base64.b64encode(f.read()).decode()
            item.pop("url", None)
        data_items.append(item)
    payload = {"created": int(time.time()), "data": data_items}
    out_fmt = (spec or {}).get("output_format") or (raw_items[0].get("output_format") if raw_items else None)
    if out_fmt:
        payload["output_format"] = out_fmt
    return payload


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "image/ico", "image/icon", "application/ico",
        "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str], *,
                              max_file_bytes: int = MAX_REFERENCE_IMAGE_BYTES,
                              max_total_bytes: int = MAX_REFERENCE_TOTAL_BYTES,
                              allowed_mimes: set[str] | None = None) -> list[str]:
    """Validate and snapshot all sources before a task is accepted."""
    prepared = []
    total_bytes = 0
    total_label = (f"{max_total_bytes // (1024 * 1024)} MiB"
                   if max_total_bytes % (1024 * 1024) == 0 else f"{max_total_bytes:,} 字节")
    for index, image in enumerate(images):
        try:
            norm_kw = {}
            if max_file_bytes != MAX_REFERENCE_IMAGE_BYTES:
                norm_kw["max_file_bytes"] = max_file_bytes
            if allowed_mimes is not None:
                norm_kw["allowed_mimes"] = allowed_mimes
            b64, mime = engine._normalize_image(image, **norm_kw)
            data = base64.b64decode(b64, validate=True)
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > max_total_bytes:
            raise HTTPException(
                400, f"参考素材总大小超过 {total_label} 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _image_engine_options(spec: dict) -> dict:
    opts = {
        "expected_count": spec["n"],
        "max_reference_files": spec["max_files"],
        "max_reference_file_bytes": spec["max_file_bytes"],
        "max_reference_total_bytes": spec["max_total_bytes"],
    }
    if spec.get("output_format"):
        opts["output_format"] = spec["output_format"]
    if spec.get("allowed_mimes") is not None:
        opts["allowed_reference_mimes"] = spec["allowed_mimes"]
    return opts


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None, spec: dict | None = None):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    spec = spec or _normalize_image_request(req)
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = list(store.tasks.values())
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, api_prompt=prompt, model=spec["model"], n=spec["n"],
                          size=spec["size"], aspect_ratio=spec.get("aspect_ratio"),
                          output_format=spec.get("output_format"),
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    engine_opts = _image_engine_options(spec)

    if _can_use_decoupled():
        threading.Thread(
            target=_run_decoupled_async_task,
            args=(tid, "image", prompt, req.timeout or CFG.image_timeout, spec, engine_opts),
            kwargs={"ref_images": reference_images},
            daemon=True,
        ).start()
        return JSONResponse(status_code=202, content={
            "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
            "progress": 0, "created_at": task["created_at"]})

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                reference_images=reference_images,
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error,
                engine_options=engine_opts)
            _complete_task_record(tid, "image", res, acc_id, timing.finish(), spec)
        except Exception as exc:  # noqa: BLE001
            store.update_task(tid, status="failed", error=str(exc),
                              **timing.finish())

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(auth)):
    spec = _normalize_image_request(req)
    raw_refs = _image_references(req, max_files=spec["max_files"])
    refs = _prepare_reference_images(
        raw_refs,
        max_file_bytes=spec["max_file_bytes"],
        max_total_bytes=spec["max_total_bytes"],
        allowed_mimes=spec["allowed_mimes"],
    )
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs), spec=spec),
                        refs, idempotency_key, spec=spec)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(
            prompt=out["prompt"],
            model=out.get("model") or "muse-image",
            n=out.get("n") or 1,
            size=out.get("size"),
            aspect_ratio=out.get("aspect_ratio"),
            output_format=out.get("output_format"),
            response_format=out.get("response_format") or "url",
        )
        spec = {"size": out.get("size") or "auto", "output_format": out.get("output_format")}
        out.update(_image_response(req, out["result"], spec=spec))
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, _=Depends(auth)):
    spec = _normalize_image_request(req)
    raw_refs = _image_references(req, max_files=spec["max_files"])
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, raw_refs,
        max_file_bytes=spec["max_file_bytes"],
        max_total_bytes=spec["max_total_bytes"],
        allowed_mimes=spec["allowed_mimes"])

    prompt = build_image_prompt(req, _reference_kinds(ref_images), spec=spec)
    timeout = req.timeout or CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images, spec=spec)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout, reference_images=ref_images,
            engine_options=_image_engine_options(spec))
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    return _image_response(req, res, spec=spec)


@app.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(auth)):
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    n_val: Any = 1
    size = None
    aspect_ratio = None
    response_format = "url"
    output_format = None
    extra = None
    timeout = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        n_val = form.get("n") or 1
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        output_format = form.get("output_format") or form.get("format")
        extra = form.get("extra")
        timeout_val = form.get("timeout")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except ValueError:
                pass
        resolved_model = resolve_model(model, default="muse-image")
        is_v2 = resolved_model == IMAGE_2_MODEL
        max_file_bytes = IMAGE_2_MAX_FILE_BYTES if is_v2 else MAX_REFERENCE_IMAGE_BYTES
        max_total_bytes = IMAGE_2_MAX_TOTAL_BYTES if is_v2 else MAX_REFERENCE_TOTAL_BYTES
        allowed_mimes = IMAGE_2_ALLOWED_MIMES if is_v2 else REFERENCE_MIME_EXT
        mib = 1024 * 1024
        file_limit_label = (f"{max_file_bytes // mib} MiB" if max_file_bytes % mib == 0
                            else f"{max_file_bytes:,} 字节")
        total_limit_label = (f"{max_total_bytes // mib} MiB" if max_total_bytes % mib == 0
                             else f"{max_total_bytes:,} 字节")
        # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
        field_names = ("image", "image[]") if is_v2 else ("image", "image[]", "video", "audio", "file")
        if is_v2 and any(form.getlist(k) for k in ("video", "audio", "file")):
            raise HTTPException(400, "muse-image-2.0 仅支持图片参考（JPEG/PNG/GIF/WebP/ICO）")
        img_fields = [(name, value) for name in field_names for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in allowed_mimes and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(max_file_bytes + 1)
                if len(content) > max_file_bytes:
                    raise HTTPException(400, f"{name}[{index}] 超过 {file_limit_label} 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > max_total_bytes:
                    raise HTTPException(400, f"参考素材总大小超过 {total_limit_label} 限制")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
    else:
        body = await request.json()
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        n_val = body.get("n") if body.get("n") is not None else 1
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        output_format = body.get("output_format") or body.get("format")
        extra = body.get("extra")
        timeout = body.get("timeout")
        resolved_model = resolve_model(model, default="muse-image")
        if resolved_model == IMAGE_2_MODEL and any(body.get(k) for k in ("videos", "audios", "files")):
            raise HTTPException(400, "muse-image-2.0 仅支持图片参考（JPEG/PNG/GIF/WebP/ICO）")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if _is_bool_or_non_int(n_val) or int(n_val) < 1:
        raise HTTPException(400, "n 必须是大于 0 的整数")
    if not prompt:
        prompt = "参考此图片并进行生图创作"

    req_obj = ImageRequest(
        prompt=prompt,
        model=model,
        n=int(n_val),
        size=size,
        aspect_ratio=aspect_ratio,
        response_format=response_format,
        output_format=output_format,
        extra=extra,
        timeout=timeout,
        images=ref_image_data,
        **{"async": async_mode}
    )
    spec = _normalize_image_request(req_obj)
    ref_image_data = await asyncio.to_thread(
        _prepare_reference_images, ref_image_data,
        max_file_bytes=spec["max_file_bytes"],
        max_total_bytes=spec["max_total_bytes"],
        allowed_mimes=spec["allowed_mimes"])
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data), spec=spec)
    gen_timeout = timeout or CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data, spec=spec)
    try:
        res, _acc = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout,
            reference_images=ref_image_data,
            engine_options=_image_engine_options(spec))
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc

    return _image_response(req_obj, res, spec=spec)


# ------------------------- 生视频（异步任务） -------------------------
@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video(req: VideoRequest, _=Depends(auth)):
    spec = _normalize_video_request(req)
    raw_refs = _video_references(req, max_files=spec["max_files"])
    ref_images = await asyncio.to_thread(
        _prepare_reference_images, raw_refs,
        max_total_bytes=spec["max_total_bytes"])
    kinds = _reference_kinds(ref_images)
    spec = _normalize_video_request(req, kinds=kinds)

    prompt = build_video_prompt(req, kinds, spec=spec)
    timeout = req.timeout or CFG.video_timeout
    task = store.create_task("video", req.prompt)
    store.update_task(
        task["id"], api_prompt=prompt, model=spec["model"],
        duration=spec["duration"], aspect_ratio=spec.get("aspect_ratio"),
        size=spec.get("size"), resolution=spec.get("resolution"),
        queue_elapsed=0.0,
    )

    store.update_task(task["id"], progress=10)
    engine_opts = {
        "max_reference_files": spec["max_files"],
        "max_reference_total_bytes": spec["max_total_bytes"],
    }

    if _can_use_decoupled():
        threading.Thread(
            target=_run_decoupled_async_task,
            args=(task["id"], "video", prompt, timeout, spec, engine_opts),
            kwargs={"ref_images": ref_images},
            daemon=True,
        ).start()
        return {"id": task["id"], "task_id": task["id"], "object": "video.task", "status": "queued",
                "progress": 10, "created_at": task["created_at"]}

    def worker():
        timing = TaskTiming(store, task["id"])
        def _on_acquired():
            timing.acquired()
            store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                store.update_task(task["id"], progress=p)
            res, acc_id = _run_generation(
                prompt, "video", timeout, on_progress=prog_cb,
                reference_images=ref_images, on_acquired=_on_acquired,
                on_account=timing.account, on_queue=timing.queued,
                on_error=timing.error, engine_options=engine_opts)
            _complete_task_record(task["id"], "video", res, acc_id, timing.finish(), spec)
        except Exception as exc:  # noqa: BLE001
            store.update_task(task["id"], status="failed",
                              **timing.finish(), error=str(exc))

    threading.Thread(target=worker, daemon=True).start()
    return {"id": task["id"], "task_id": task["id"], "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(auth)):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.012):
    """把大块文本平滑切分为仿原生 LLM 打字机的微流式 Token。
    若传入文本本身微小（<= 3 字），直接秒级放行，零延迟；
    若传入文本是大块（如 DOM 批量刷新），按每 chunk_size 字间隔 delay 平滑输出。
    """
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


async def _prepare_chat_turn(messages: list[ChatMessage], req,
                             raw_prompt: str | None = None) -> tuple[str, list[str]]:
    """统一提取并校验对话请求中的文本与多模态参考素材。"""
    normalized_msgs, raw_refs = _extract_chat_inputs(messages, req)
    prepared_refs = (
        await asyncio.to_thread(_prepare_reference_images, raw_refs)
        if raw_refs else []
    )
    kinds = _reference_kinds(prepared_refs) if prepared_refs else []
    log.info("对话预处理 model=%s 附件=%d%s", getattr(req, "model", ""),
             len(prepared_refs), f" ({','.join(kinds)})" if kinds else "")
    prompt = _build_multimodal_chat_prompt(normalized_msgs, raw_prompt, prepared_refs)
    return prompt, prepared_refs


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, _=Depends(auth)):
    """OpenAI 兼容的对话接口 —— 支持纯文本及图片/视频/音频/文档多模态输入。"""
    prompt, ref_images = await _prepare_chat_turn(req.messages, req, req.prompt)
    if not prompt:
        raise HTTPException(400, "messages 为空")

    # 工具调用协议默认不注入 —— 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"，
    # 注入反而污染正常回答；详见 config.py 的 tool_protocol 注释。
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id = acc["id"]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")
    stream_kw = {"account_id": acc_id}
    if ref_images:
        stream_kw["reference_images"] = ref_images

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """按 OpenAI 习惯分两片发：先 id/name，再 arguments 全文。"""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        def sync_stream():
            try:
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw))
                if not tool_note:
                    for chunk in stream_gen:
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    for chunk in stream_gen:
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 2:
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, "".join(raw_out))})
                yield "data: [DONE]\n\n"
                store.mark(acc_id, True, "")
            except MuseAuthError as exc:
                store.mark(acc_id, False, str(exc))
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                store.mark(acc_id, True, f"助手超时: {str(exc)[:60]}")
                try:
                    engine.reset_thread()
                except Exception:
                    pass
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"内部错误: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers())
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages（支持多模态内容项）。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = (item.get("type") or "").strip().lower()
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype in ("input_image", "image_url", "image", "input_audio", "audio_url",
                           "audio", "video_url", "input_video", "video", "file",
                           "input_file", "file_url"):
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, _=Depends(auth)):
    """OpenAI Responses API —— 支持纯文本及图片/视频/音频/文档多模态输入。"""
    prompt, ref_images = await _prepare_chat_turn(_responses_messages(req), req)
    if not prompt:
        raise HTTPException(400, "input 为空")

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号，请先在管理页面导入 cookie")

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    stream_kw = {"account_id": acc_id}
    if ref_images:
        stream_kw["reference_images"] = ref_images

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        def sync_stream():
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                for chunk in safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw):
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
            except Exception as exc:  # noqa: BLE001
                log.warning("responses 流式失败: %s", exc)
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers(_SSE_HEADERS))

    def run() -> str:
        return "".join(safe_chat_stream(cookies, prompt, expires, timeout, **stream_kw))

    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc))

    if response is not None:
        response.headers.update(_usage_headers())
    return envelope("completed", text)


@app.get("/v1/media/{name}")
def get_media(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    return FileResponse(p)


class TimeoutSettings(BaseModel):
    queue_timeout: int | None = Field(default=None, ge=0, le=86400)
    image_timeout: int | None = Field(default=None, ge=1, le=86400)
    video_timeout: int | None = Field(default=None, ge=1, le=86400)
    chat_timeout: int | None = Field(default=None, ge=1, le=86400)


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    return QUEUE_POLICY.settings()


@app.get("/admin/timeouts")
def get_timeouts(_=Depends(auth)):
    return {
        **QUEUE_POLICY.settings(),
        "image_timeout": CFG.image_timeout,
        "video_timeout": CFG.video_timeout,
        "chat_timeout": CFG.chat_timeout,
    }


@app.put("/admin/timeouts")
def save_timeouts(req: TimeoutSettings, _=Depends(auth)):
    """热更新排队与各类型生成超时，同时持久化写回 .env。"""
    if req.queue_timeout is not None:
        QUEUE_POLICY.save(QueueSettings(queue_timeout=req.queue_timeout))
    for attr, env_key in (
        ("image_timeout", "MUSE2API_IMAGE_TIMEOUT"),
        ("video_timeout", "MUSE2API_VIDEO_TIMEOUT"),
        ("chat_timeout", "MUSE2API_CHAT_TIMEOUT"),
    ):
        val = getattr(req, attr)
        if val is not None:
            setattr(CFG, attr, int(val))
            os.environ[env_key] = str(int(val))
            _persist_env(env_key, str(int(val)))
    return {
        "ok": True,
        **QUEUE_POLICY.settings(),
        "image_timeout": CFG.image_timeout,
        "video_timeout": CFG.video_timeout,
        "chat_timeout": CFG.chat_timeout,
    }

@app.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 管理：总览 -------------------------
@app.get("/admin/status")
def admin_status(_=Depends(auth)):
    base = _public_base()
    return {
        "version": _read_local_version().get("version", "1.7.0"),
        "accounts": store.list_accounts(),
        "stats": store.stats(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "task_count": len(store.tasks),
        "media_count": len(os.listdir(CFG.media_dir))
        if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "chat_timeout": CFG.chat_timeout,
                   "submit_wait": CFG.submit_wait,
                   "image_poll_delay": CFG.image_poll_delay,
                   "image_poll_interval": CFG.image_poll_interval,
                   "video_poll_delay": CFG.video_poll_delay,
                   "video_poll_interval": CFG.video_poll_interval,
                   "poll_refresh_every": CFG.poll_refresh_every,
                   "poll_max_errors": CFG.poll_max_errors,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }


def _save_parsed_accounts(entries: list[tuple[str, dict[str, str], dict[str, int]]],
                          proxy: dict | None = None) -> dict:
    """将解析出的 (label, cookies, cookies_exp) 批量写入账号池，并检查核心 Cookie。"""
    added: list[dict] = []
    seen: list[dict] = []
    for label, cookies, exps in entries:
        if not cookies:
            continue
        acc = store.add_account(cookies, label, cookies_exp=exps or None)
        if proxy:
            store.update_account(acc["id"], proxy=proxy)
        seen.append(cookies)
        added.append({
            "id": acc["id"],
            "label": acc["label"],
            "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at"),
        })
    if not added:
        raise HTTPException(400, "未解析到任何有效 cookie，请检查内容或文档格式")
    missing = [n for n in ESSENTIAL_COOKIES if not any(n in c for c in seen)]
    return {
        "added": added,
        "count": len(added),
        "essential_missing": missing,
        "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                    if missing else ""),
    }


# ------------------------- 管理：账号池 -------------------------
@app.get("/admin/accounts")
def list_accounts(_=Depends(auth)):
    return {"accounts": store.list_accounts(), "stats": store.stats()}


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    entries: list[tuple[str, dict[str, str], dict[str, int]]] = []

    if req.batch:
        entries.extend(parse_accounts_document(req.batch, default_label=req.label))

    cookies = dict(req.cookies)
    exps = dict(req.expires or {})
    if req.cookie_header:
        header_text = req.cookie_header.strip()
        if header_text.startswith("["):
            parsed = parse_accounts_document(header_text, default_label=req.label)
            if parsed:
                entries.extend(parsed)
                cookies = {}
        if cookies or not entries:
            cookies.update(parse_cookie_text(header_text))
    if cookies:
        entries.append((req.label, cookies, exps))

    return _save_parsed_accounts(entries, proxy=proxy)


_MAX_IMPORT_FILE_BYTES = 10 * 1024 * 1024


@app.post("/admin/accounts/import")
async def import_accounts_document(
    file: UploadFile = File(...),
    default_label: str = Form(""),
    proxy: str = Form(""),
    _=Depends(auth),
):
    """通过上传文档批量导入 Muse 账号（支持 .txt / .json / .csv / Netscape cookies.txt）。"""
    raw = await file.read(_MAX_IMPORT_FILE_BYTES + 1)
    if len(raw) > _MAX_IMPORT_FILE_BYTES:
        raise HTTPException(413, "导入文档不能超过 10 MiB")
    if not raw.strip():
        raise HTTPException(400, "上传的文档内容为空")
    text = _decode_document_bytes(raw)
    proxy_cfg = None
    if proxy.strip():
        try:
            proxy_obj = AccountProxy.model_validate(json.loads(proxy))
            proxy_cfg = proxy_obj.configuration()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(400, f"代理配置格式错误: {exc}") from exc
    fallback_label = default_label.strip()
    entries = parse_accounts_document(text, filename=file.filename or "", default_label=fallback_label)
    return _save_parsed_accounts(entries, proxy=proxy_cfg)


@app.get("/admin/accounts/import-template")
def download_import_template(fmt: str = "txt"):
    """下载批量导入模板（txt / csv / json）。"""
    fmt = (fmt or "txt").strip().lower()
    if fmt == "csv":
        content = (
            "\ufefflabel,cookie\n"
            "muse-01,\"hatch_sess=你的hatch_sess值; hatch_vml=可选工作区令牌\"\n"
            "muse-02,\"hatch_sess=你的hatch_sess值; hatch_vml=可选工作区令牌\"\n"
        )
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="muse-accounts-template.csv"'},
        )
    if fmt == "json":
        sample = [
            {
                "label": "muse-01",
                "cookies": {
                    "hatch_sess": "你的hatch_sess值",
                    "hatch_vml": "可选工作区令牌",
                },
            },
            {
                "label": "muse-02",
                "cookie_header": "hatch_sess=你的hatch_sess值; hatch_vml=可选工作区令牌",
            },
        ]
        return Response(
            content=json.dumps(sample, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="muse-accounts-template.json"'},
        )
    content = (
        "# 每行一个账号，支持以下格式：\n"
        "# 1) 标签 | Cookie字符串\n"
        "# 2) 标签----Cookie字符串\n"
        "# 3) 纯 Cookie 字符串（自动生成标签）\n"
        "muse-01 | hatch_sess=你的hatch_sess值; hatch_vml=可选工作区令牌\n"
        "muse-02 | hatch_sess=你的hatch_sess值; hatch_vml=可选工作区令牌\n"
    )
    return Response(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="muse-accounts-template.txt"'},
    )


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        changes = {"label": req.label, "enabled": req.enabled}
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="代理已修改，请重新测试")
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else _account_proxy(acc)
        if not proxy:
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        identity = _proxy_test_identity(proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "session_ok": None, "workspace_status": None}
        try:
            # Fixed HTTPS endpoint receives no Muse cookies or proxy credentials.
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                response = session.get("https://api.ipify.org?format=json",
                                       timeout=(5, 10), allow_redirects=False,
                                       **proxy_options)
            if response.status_code != 200:
                raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
            result["exit_ip"] = str(ipaddress.ip_address(response.json()["ip"]))
            result["proxy_reachable"] = True
            checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                wake_vm=False, proxy=proxy)
            result.update(ok=True, session_ok=True, workspace_status=checked.get("status"),
                          message="代理出口与 Muse 会话检查通过；生成能力请使用账号测试和实际任务验证")
        except MuseAuthError:
            result.update(session_ok=False, message="代理可连接，但 Muse 会话认证失败，请重新导入 Cookie")
        except MuseProxyError as exc:
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = proxy == _account_proxy(current)
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, _=Depends(auth)):
    ok = store.delete_account(aid)
    if not ok:
        raise HTTPException(404, "账号不存在")
    with ACCOUNT_POOL.cond:
        _PROXY_TEST_RECEIPTS.pop(aid, None)
    return {"deleted": True, "id": aid}


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    acc = store.update_account(aid, cookies=cookies, ok=None,
                               note="已更新 cookie",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：额度 -------------------------
@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"Free plan","weekly_reset":"Sep 30",
             "weekly_used_pct":1,"extra_left":"2B tokens left",
             "extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            engine.start()
            q = engine.quota(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
            if not q.get("found"):
                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
            q["checked_at"] = int(time.time())
            store.update_account(aid, quota=q)
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """生成新的 API Key，写入 .env 并立即生效（不用重启）。"""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = CFG.api_key
    CFG.api_key = new_key
    _persist_env("MUSE2API_KEY", new_key)
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


def _persist_env(key: str, value: str):
    """把配置写回 .env（保留其它行，原子替换）。"""
    path = os.path.join(CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    found = False
    for i, ln in enumerate(lines):
        if ln.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            found = True
    if not found:
        lines.append(f"{key}={value}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).strip() + "\n")
    os.replace(tmp, path)


# ------------------------- 管理：任务 / 媒体 -------------------------
@app.get("/admin/tasks")
def admin_tasks(
    limit: int = 50,
    page: int | None = Query(default=None, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    status: str = "all",
    _=Depends(auth),
):
    if page is not None:
        return store.list_tasks_page(page=page, page_size=page_size, status=status)
    return {"tasks": store.list_tasks(limit), "total": len(store.tasks)}


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    if not store.delete_task(tid):
        raise HTTPException(404, "任务不存在")
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0))}


@app.get("/admin/media")
def admin_media(
    page: int | None = Query(default=None, ge=1),
    page_size: int = Query(default=15, ge=1, le=200),
    kind: str = "all",
    _=Depends(auth),
):
    d = CFG.media_dir
    items = []
    all_total = 0
    kind_norm = (kind or "all").strip().lower()
    if os.path.isdir(d):
        from urllib.parse import quote
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            all_total += 1
            ext = os.path.splitext(name)[1].lower()
            is_video = ext in VIDEO_FORMATS
            media_kind = "video" if is_video else "image"
            if kind_norm in ("image", "video") and media_kind != kind_norm:
                continue
            stat = os.stat(p)
            item = {"name": name, "url": media_url(name), "bytes": stat.st_size,
                    "mtime": int(stat.st_mtime), "kind": media_kind}
            if is_video:
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    if page is not None:
        total = len(items)
        total_pages = max(1, (total + page_size - 1) // page_size)
        cur_page = min(max(1, page), total_pages)
        start = (cur_page - 1) * page_size
        paged = items[start:start + page_size]
        return {
            "media": paged,
            "count": len(paged),
            "total": total,
            "all_total": all_total,
            "page": cur_page,
            "page_size": page_size,
            "total_pages": total_pages,
        }
    return {"media": items, "count": len(items), "total": len(items), "all_total": all_total}


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
            errors.append(f"非法文件名: {name}")
            continue
        p = os.path.join(d, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")


# ------------------------- 前端页面 -------------------------
def _admin_html() -> str:
    p = os.path.join(BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
                "color:#e6e8ee;font-family:system-ui;padding:40px'>"
                "<h2>muse2api</h2><p>管理页面文件 admin.html 缺失。</p>"
                "<p>接口可用：<code>/v1/images/generations</code>、"
                "<code>/v1/videos</code></p></body>")


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})



# ------------------------- 账号自动保活与静默续期 -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=True,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=True if res.get("ok") else False,
                synced_at=int(time.time()),
            )
            vm_state = res.get("vm_state") or "RUNNING"
            store.touch_keepalive(aid, True, f"会话有效 · 自动保活 (VM: {vm_state})")
            quota = acc.get("quota")
            if check_quota and GEN_LOCK.acquire(blocking=False):
                try:
                    engine.start()
                    quota = engine.quota(res["cookies"], res["cookies_exp"],
                                         account_id=aid)
                    if not quota.get("found"):
                        raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                    quota["checked_at"] = int(time.time())
                    store.update_account(aid, quota=quota)
                except Exception as qe:  # noqa: BLE001
                    log.warning("读取账号 %s 额度失败: %s", aid, qe)
                finally:
                    GEN_LOCK.release()
            updated = store.get_account(aid) or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "expires_at": updated.get("expires_at"),
                "quota": quota,
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """执行账号保活：force=True 时强制刷新所有启用账号，否则刷新临期/未检账号并保持 VM 热备。"""
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            accounts = [a for a in store.list_accounts() if include_disabled or a.get("enabled", True)]
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0

                needs_run = (
                    force
                    or not last_ka
                    or ((now - last_ka) > 6 * 3600 and
                        (not exp_at or exp_at - now < 36 * 3600 or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "会话充足且近期已保活"})
                    continue

                log.info("【自动保活】正在为账号 %s (%s) 执行静默续期与 VM 唤醒...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "skipped_count": len(skipped),
                "skipped": skipped,
            }
            KEEPALIVE_STATE["last_result"] = summary
            KEEPALIVE_STATE["next_run"] = now + 900
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """后台静默预热浏览器与首个可用账号的 WebSocket 隧道，使重启后首条请求也秒回。"""
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


async def _keepalive_loop():
    """后台常驻守护任务：每 15 分钟轮询一次账号健康状态并保持 VM 热备。"""
    log.info("【自动保活守护进程】已启动，检测周期: 15 分钟")
    await asyncio.sleep(1)
    try:
        await asyncio.to_thread(_warmup_browser_sync)
    except Exception as e:  # noqa: BLE001
        log.warning("【浏览器预热】异常: %s", e)
    while True:
        try:
            await run_keepalive_all(force=False)
        except Exception as e:  # noqa: BLE001
            log.error("【自动保活守护进程】轮询异常: %s", e)
        await asyncio.sleep(900)


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


def _read_local_version() -> dict:
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.7.0", "highlights": []}


@app.on_event("startup")
async def _startup():
    _STOP_BACKGROUND.clear()
    now_ts = time.time()
    for task in list(store.tasks.values()):
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            turl = task.get("thread_url") or ""
            aid = task.get("account")
            acc = store.get_account(aid) if aid else None
            dline = float(task.get("deadline_ts") or (
                float(task.get("created_at") or now_ts)
                + (CFG.video_timeout if task.get("kind") == "video" else CFG.image_timeout)
            ))
            if turl and acc and acc.get("enabled", True) and acc.get("cookies") and now_ts < dline and _can_use_decoupled():
                log.info("【断点续询】服务重启后恢复轮询任务 %s -> %s", task["id"], turl)
                _resume_decoupled_task(task)
            else:
                reason = (
                    "服务重启时任务已超过生成时限" if turl and now_ts >= dline
                    else ("服务重启中断了任务，请重新提交" if not turl
                          else "服务重启后原账号不可用，无法恢复续询")
                )
                store.update_task(task["id"], status="failed", error=reason)
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("【并行生成】最近的任务遇到过 muse.ai 过载，视频将先按并行模式生成")
    if not CFG.api_key:
        import secrets
        new_key = "m2a_" + secrets.token_hex(24)
        CFG.api_key = new_key
        _persist_env("MUSE2API_KEY", new_key)
        log.info("🔑 未检测到 MUSE2API_KEY，已自动生成初始密钥: %s", new_key)
    asyncio.create_task(_keepalive_loop())


@app.on_event("shutdown")
def _shutdown():
    _STOP_BACKGROUND.set()
    engine.stop()


if __name__ == "__main__":
    import uvicorn

    log.info("muse2api 本地服务启动中 -> http://%s:%s/admin", CFG.host, CFG.port)
    uvicorn.run(app, host=CFG.host, port=CFG.port, log_level="info")
