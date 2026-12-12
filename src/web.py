"""Mini App: static files plus a small JSON API, served from the bot process."""
import asyncio
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

import feeds
from cache import get_history, remove_history
from delivery import (HEIGHTS, MAX_CLIP_SECONDS, TIKTOK_ENABLED, TooBig, deliver, is_supported,
                      platform_of, send_saved)
from enums import VideoStatusMessages
from utils import extract_youtube_id, fetch_instagram_info, fetch_youtube_info, title_of

STATIC = Path(__file__).resolve().parent / "webapp"
# initData is a bearer credential; Telegram issues a fresh one on every launch
INIT_DATA_TTL = timedelta(hours=24)
USER_JOBS = 2
# Keep in step with delivery.DOWNLOAD_CONCURRENCY (env DOWNLOAD_CONCURRENCY) — this just
# queues Mini App jobs earlier/with nicer UI; the real cap lives in delivery.deliver().
TOTAL_JOBS = int(os.getenv("DOWNLOAD_CONCURRENCY", "6"))
JOB_TTL = 15 * 60
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' https://telegram.org; "
        "style-src 'self' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "img-src 'self' https: data:; connect-src 'self'; base-uri 'none'; object-src 'none'; "
        "frame-ancestors https://web.telegram.org"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class Job:
    """One download the Mini App is watching. utils.report() feeds it progress."""

    def __init__(self, user: int, url: str, choice: str, clip):
        self.id = secrets.token_hex(8)
        self.user, self.url, self.choice, self.clip = user, url, choice, clip
        self.status = "running"
        self.stage = "queued"
        self.percent = 0
        self.speed = self.eta = self.error = None
        self.finished = None
        self.task = None

    def report(self, state, progress=0, speed=None, eta=None):
        self.stage, self.percent, self.speed, self.eta = state.name.lower(), round(progress), speed, eta

    def json(self) -> dict:
        return {
            "id": self.id, "url": self.url, "platform": platform_of(self.url), "choice": self.choice,
            "clip": self.clip, "title": title_of(extract_youtube_id(self.url)), "status": self.status,
            "stage": self.stage, "percent": self.percent, "speed": self.speed, "eta": self.eta,
            "error": self.error,
        }


BOT = web.AppKey("bot", Bot)
# shortcut: jobs live in this process; move them to Redis if the bot ever runs as several replicas
JOBS = web.AppKey("jobs", dict)
SLOTS = web.AppKey("slots", asyncio.Semaphore)
LOOKUPS = web.AppKey("lookups", set)


def error(status: int, code: str) -> web.Response:
    return web.json_response({"error": code}, status=status)


@web.middleware
async def headers(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    response.headers.update(SECURITY_HEADERS)
    response.headers.setdefault("Cache-Control", "no-store" if request.path.startswith("/api/") else "no-cache")
    return response


@web.middleware
async def auth(request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    if scheme != "tma" or not init_data:
        return error(401, "unauthorized")
    try:
        data = safe_parse_webapp_init_data(request.app[BOT].token, init_data)
    except ValueError:
        return error(401, "unauthorized")
    if data.user is None or datetime.now(timezone.utc) - data.auth_date > INIT_DATA_TTL:
        return error(401, "expired")
    request["user"] = data.user
    return await handler(request)


async def _body(request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _check_url(raw):
    """-> (url, youtube_id, None) or (None, None, error response)."""
    if not isinstance(raw, str) or not is_supported(raw):
        return None, None, error(400, "unsupported")
    platform = platform_of(raw)
    if platform == "tiktok":
        return None, None, error(409, "chat_only" if TIKTOK_ENABLED else "tiktok_off")
    if platform != "youtube":
        return raw, None, None
    vid = extract_youtube_id(raw)
    if not vid:
        return None, None, error(400, "unsupported")
    # the same address the chat buttons use, so both share one file_id cache
    return f"https://www.youtube.com/watch?v={vid}", vid, None


async def me(request):
    bot_user = await request.app[BOT].me()
    return web.json_response({"bot": bot_user.username, "max_clip": MAX_CLIP_SECONDS})


async def info(request):
    url, vid, failure = _check_url((await _body(request)).get("url"))
    if failure:
        return failure
    if not vid:
        platform = platform_of(url)
        if platform == "instagram":
            user, lookups = request["user"].id, request.app[LOOKUPS]
            if user in lookups:
                return error(429, "busy")
            lookups.add(user)
            try:
                data = await asyncio.wait_for(fetch_instagram_info(url), timeout=30)
                return web.json_response({
                    "url": url, "platform": "instagram", "kind": "instagram",
                    "title": data["title"], "channel": data.get("author"),
                    "duration": data["duration"], "thumb": data.get("thumbnail"),
                })
            except Exception:
                logging.warning("Instagram info fetch failed for %s", url, exc_info=True)
                return web.json_response({"url": url, "platform": "instagram", "kind": "direct"})
            finally:
                lookups.discard(user)
        return web.json_response({"url": url, "platform": platform, "kind": "direct"})
    user, lookups = request["user"].id, request.app[LOOKUPS]
    if user in lookups:
        return error(429, "busy")
    lookups.add(user)
    try:
        data = await asyncio.wait_for(fetch_youtube_info(url), timeout=60)
    except Exception:
        logging.warning("Info fetch failed for %s", url, exc_info=True)
        return error(502, "fetch_failed")
    finally:
        lookups.discard(user)
    return web.json_response({
        "url": url, "platform": "youtube", "kind": "youtube", "id": vid,
        "title": data["title"], "channel": data["channel"], "duration": data["duration"],
        "views": data["views"], "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "channel_id": data.get("channel_id"),
        "qualities": [{"height": h, "size": s} for h, s in data["sizes"].items() if str(h) in HEIGHTS],
        "audio_size": data["audio_size"],
    })


def _clip(raw):
    if (isinstance(raw, list) and len(raw) == 2 and all(type(v) is int for v in raw)
            and 0 <= raw[0] < raw[1] <= raw[0] + MAX_CLIP_SECONDS):
        return raw
    return False


async def _run(app: web.Application, job: Job):
    try:
        async with app[SLOTS]:
            job.stage = "preparing"
            clip = tuple(job.clip) if job.clip else None
            await deliver(app[BOT], job.user, job.user, job.url, job.choice, job, clip=clip)
        job.status = "done"
    except Exception as e:
        logging.error("Mini App download failed: %s", job.url, exc_info=True)
        job.status = "error"
        if isinstance(e, TooBig):
            job.error = "too_big"
        elif isinstance(e, TelegramForbiddenError) or (
                isinstance(e, TelegramBadRequest) and "chat not found" in str(e).lower()):
            job.error = "blocked"
        else:
            job.error = "failed"
    finally:
        job.finished = time.monotonic()


def _jobs_of(app, user: int) -> list[Job]:
    jobs = app[JOBS]
    for key, job in list(jobs.items()):
        if job.finished and time.monotonic() - job.finished > JOB_TTL:
            del jobs[key]
    return [j for j in reversed(jobs.values()) if j.user == user]


async def download(request):
    body = await _body(request)
    url, vid, failure = _check_url(body.get("url"))
    if failure:
        return failure
    choice, clip = body.get("choice"), body.get("clip")
    allowed = (*HEIGHTS, "audio", "cover") if vid else (
        ("video", "audio") if platform_of(url) == "instagram" else ("video",))
    if choice not in allowed:
        return error(400, "invalid")
    if clip is not None:
        clip = _clip(clip)
        if not clip or choice not in HEIGHTS:
            return error(400, "bad_clip")
    user = request["user"].id
    running = [j for j in _jobs_of(request.app, user) if j.status == "running"]
    for job in running:
        if (job.url, job.choice, job.clip) == (url, choice, clip):
            return web.json_response(job.json())
    if len(running) >= USER_JOBS:
        return error(429, "busy")
    job = Job(user, url, choice, clip)
    request.app[JOBS][job.id] = job
    job.task = asyncio.create_task(_run(request.app, job))
    return web.json_response(job.json(), status=202)


async def jobs(request):
    return web.json_response({"items": [j.json() for j in _jobs_of(request.app, request["user"].id)]})


async def history(request):
    items = await get_history(request["user"].id)
    return web.json_response({"items": [{k: v for k, v in i.items() if k != "file_id"} for i in items]})


async def resend(request):
    user = request["user"].id
    item = next((i for i in await get_history(user) if i["id"] == request.match_info["id"]), None)
    if item is None:
        return error(404, "not_found")
    try:
        await send_saved(request.app[BOT], user, item, VideoStatusMessages.Caption.value.format(url=item["url"]))
    except TelegramForbiddenError:
        return error(409, "blocked")
    except TelegramAPIError:
        logging.warning("Could not resend to %s", user, exc_info=True)
        return error(502, "send_failed")
    return web.json_response({"ok": True})


async def forget(request):
    if not await remove_history(request["user"].id, request.match_info["id"]):
        return error(404, "not_found")
    return web.json_response({"ok": True})


async def subs(request):
    return web.json_response({"items": await feeds.subscriptions(request["user"].id)})


async def follow(request):
    url = (await _body(request)).get("url")
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return error(400, "unsupported")
    user, lookups = request["user"].id, request.app[LOOKUPS]
    if user in lookups:
        return error(429, "busy")
    lookups.add(user)
    try:
        return web.json_response(await feeds.subscribe(user, url.strip()))
    except feeds.FeedError as e:
        return error(400, e.code)
    finally:
        lookups.discard(user)


async def unfollow(request):
    if not await feeds.unsubscribe(request["user"].id, request.match_info["id"]):
        return error(404, "not_found")
    return web.json_response({"ok": True})


def make_app(bot: Bot) -> web.Application:
    app = web.Application(middlewares=[headers, auth], client_max_size=16 * 1024)
    app[BOT] = bot
    app[JOBS] = {}
    app[SLOTS] = asyncio.Semaphore(TOTAL_JOBS)
    app[LOOKUPS] = set()

    async def index(_request):
        return web.FileResponse(STATIC / "index.html")

    app.router.add_get("/", index)
    app.router.add_static("/static", STATIC / "static")
    app.router.add_get("/api/me", me)
    app.router.add_post("/api/info", info)
    app.router.add_post("/api/download", download)
    app.router.add_get("/api/jobs", jobs)
    app.router.add_get("/api/history", history)
    app.router.add_post("/api/history/{id}/send", resend)
    app.router.add_delete("/api/history/{id}", forget)
    app.router.add_get("/api/subs", subs)
    app.router.add_post("/api/subs", follow)
    app.router.add_delete("/api/subs/{id}", unfollow)
    return app


async def start_web(bot: Bot, port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(bot), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logging.info("Mini App listening on :%s", port)
    return runner
