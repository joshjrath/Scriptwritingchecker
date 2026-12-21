"""The real-time daemon: one gateway connection, one small web server.

Discord pushes events, so nothing here polls. A message lands, the affected
thread is re-read, the board is recomputed, and every open browser is updated
over SSE - usually inside a second. A slow periodic resync runs anyway, because
gateway events can be missed during a reconnect and a board that is quietly
wrong is worse than one that is briefly late.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

from .alerts import AlertTracker, format_digest, should_mention
from .audit import render_audit, render_explain
from .engine import is_scrapped
from .overrides import (
    clear_delivery,
    clear_written,
    record_delivery,
    record_written,
    set_archived,
)
from .config import Config
from .dashboard import render_dashboard
from .models import Attachment, Author, Message, Thread
from .dashboard import for_audience
from .state import BoardState

log = logging.getLogger("scriptcheck.live")

#: Coalesce a burst of messages in one thread into a single refresh.
DEBOUNCE_SECONDS = 1.5

#: Where the access token is remembered once supplied as ?k=...
COOKIE = "scriptcheck"


def _require():
    from .sources.discord_bot import _require_discord

    import aiohttp
    from aiohttp import web

    return _require_discord(), web, aiohttp


class LiveBoard:
    def __init__(self, config: Config, token: str, host: str, port: int):
        self.config = config
        self.token = token
        self.host = host
        self.port = port
        self.state = BoardState(config)
        self.tracker = AlertTracker(
            lead_hours=config.reminder_lead_hours, kinds=config.alert_kinds
        )
        # queue -> (owner, board), so every stream gets exactly the payload its
        # reader is allowed: a viewer never an owner's, a feed never the board's
        self.subscribers: dict = {}
        self.access_token = config.access_token or os.environ.get(
            "SCRIPTCHECK_ACCESS_TOKEN", ""
        )
        self.view_token = config.view_token or os.environ.get(
            "SCRIPTCHECK_VIEW_TOKEN", ""
        )
        self._pending: dict[str, asyncio.Task] = {}
        self.dc, self.web, self.aiohttp = _require()
        self.client = None
        self.started_at = datetime.now(timezone.utc)

    # --- Discord -------------------------------------------------------------

    def _watched(self, thread) -> bool:
        parent = getattr(thread, "parent", None)
        name = getattr(parent, "name", "") or ""
        parent_id = str(getattr(thread, "parent_id", "") or "")
        if self.config.guild_ids:
            guild_id = str(getattr(getattr(thread, "guild", None), "id", ""))
            if guild_id not in {str(g) for g in self.config.guild_ids}:
                return False
        return self.config.channel_matches(name, parent_id)

    async def _read_thread(self, thread) -> Optional[Thread]:
        from .sources.discord_bot import _convert_message

        try:
            messages = [
                _convert_message(m)
                async for m in thread.history(
                    limit=self.config.max_messages_per_thread, oldest_first=True
                )
            ]
        except self.dc.Forbidden:
            log.warning("no access to thread %s", thread.id)
            return None
        parent = getattr(thread, "parent", None)
        guild = getattr(thread, "guild", None)
        return Thread(
            id=str(thread.id),
            name=thread.name,
            guild_id=str(getattr(guild, "id", "")),
            guild_name=getattr(guild, "name", ""),
            parent_id=str(getattr(thread, "parent_id", "") or ""),
            parent_name=getattr(parent, "name", ""),
            created_at=thread.created_at,
            archived=bool(getattr(thread, "archived", False)),
            locked=bool(getattr(thread, "locked", False)),
            tags=[t.name for t in getattr(thread, "applied_tags", [])],
            jump_url=thread.jump_url,
            messages=messages,
        )

    def _dropbox_channel(self, obj):
        """The drop-box channel behind a message, if there is one."""

        if obj is None:
            return None
        if isinstance(obj, self.dc.Thread):
            parent = getattr(obj, "parent", None)
            if parent is not None and self.config.dropbox_matches(
                getattr(parent, "name", ""), str(parent.id)
            ):
                return parent
            return None
        name = getattr(obj, "name", "")
        channel_id = str(getattr(obj, "id", "") or "")
        if self.config.dropbox_matches(name, channel_id):
            return obj
        return None

    def schedule_channel_refresh(self, channel) -> None:
        """Debounced re-read of a drop-box channel."""

        from .sources.discord_bot import collect_dropbox

        key = f"channel:{channel.id}"
        existing = self._pending.pop(key, None)
        if existing:
            existing.cancel()

        async def later():
            try:
                await asyncio.sleep(DEBOUNCE_SECONDS)
                found = await collect_dropbox(
                    channel.guild,
                    channel,
                    self.config,
                    create_threads=self.config.auto_thread,
                )
                for thread in found:
                    self.state.upsert(thread)
                if found:
                    await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("drop-box refresh failed for %s", key)
            finally:
                self._pending.pop(key, None)

        self._pending[key] = asyncio.create_task(later())

    def route(self, channel) -> None:
        """Send an event to whichever refresh path owns that channel."""

        dropbox = self._dropbox_channel(channel)
        if dropbox is not None:
            self.schedule_channel_refresh(dropbox)
        elif isinstance(channel, self.dc.Thread):
            self.schedule_refresh(channel)

    def schedule_refresh(self, thread) -> None:
        """Debounced re-read of one thread."""

        if thread is None or not self._watched(thread):
            return
        key = str(thread.id)
        existing = self._pending.pop(key, None)
        if existing:
            existing.cancel()

        async def later():
            try:
                await asyncio.sleep(DEBOUNCE_SECONDS)
                updated = await self._read_thread(thread)
                if updated:
                    self.state.upsert(updated)
                    await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("refresh failed for %s", key)
            finally:
                self._pending.pop(key, None)

        self._pending[key] = asyncio.create_task(later())

    async def full_resync(self) -> None:
        from .sources.discord_bot import _collect_threads

        try:
            threads = await _collect_threads(self.client, self.config)
        except Exception:
            log.exception("full resync failed")
            return
        self.state.replace_all(threads)
        log.info("resynced %d threads", len(threads))
        await self.publish()

    # --- fan-out -------------------------------------------------------------

    async def publish(self) -> None:
        payload = self.state.payload()
        variants = {}
        for audience in {tuple(a) for a in self.subscribers.values()}:
            owner, board = audience
            payload["can_edit"] = owner
            shaped = for_audience(payload, owner=owner, board=board)
            variants[audience] = json.dumps(shaped, ensure_ascii=False)

        dead = []
        for queue, audience in list(self.subscribers.items()):
            try:
                queue.put_nowait(variants[tuple(audience)])
            except asyncio.QueueFull:
                dead.append(queue)
        for queue in dead:
            self.subscribers.pop(queue, None)

    async def send_alerts(self, alerts) -> None:
        body = format_digest(alerts)
        url = self.config.webhook_url or os.environ.get("SCRIPTCHECK_WEBHOOK_URL", "")
        if not body:
            return
        log.info("alerting: %s", body.replace("\n", " | ")[:200])
        if not url:
            return
        from .discord_format import alert_embeds
        from .notify import build_payloads, encode_multipart, without_files

        ping = (
            self.config.mention_target
            if should_mention(alerts, self.config.mention_kinds)
            else None
        )
        embeds = await asyncio.to_thread(
            alert_embeds,
            alerts,
            picture=self.config.post_images,
            tz=self.config.display_timezone,
        )
        payloads = build_payloads(embeds=embeds, mention_user_ids=ping)
        timeout = self.aiohttp.ClientTimeout(total=20)
        try:
            async with self.aiohttp.ClientSession() as session:
                for payload in payloads:
                    if payload.get("_files"):
                        data, kind = encode_multipart(payload)
                        async with session.post(
                            url, data=data, headers={"Content-Type": kind}, timeout=timeout
                        ) as response:
                            if response.status < 400:
                                continue
                            log.warning("webhook refused the picture (%s); sending text", response.status)
                        payload = without_files(payload)
                    async with session.post(url, json=payload, timeout=timeout) as response:
                        if response.status >= 400:
                            log.error("webhook returned %s", response.status)
        except Exception:
            log.exception("webhook post failed")

    async def tick(self) -> None:
        """Once a minute: let deadlines cross, and push the clock forward."""

        while True:
            try:
                await asyncio.sleep(60)
                now = datetime.now(timezone.utc)
                alerts = self.tracker.scan(self.state.assignments(now), now)
                if alerts:
                    await self.send_alerts(alerts)
                await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("tick failed")

    async def resync_loop(self) -> None:
        minutes = max(1, int(self.config.resync_minutes))
        while True:
            try:
                await asyncio.sleep(minutes * 60)
                await self.full_resync()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("resync loop failed")

    # --- HTTP ---------------------------------------------------------------

    async def handle_index(self, request):
        owner = request.get("role", "owner") == "owner"
        html = render_dashboard(
            self.state.assignments(),
            self.config,
            fetched_at=self.state.last_sync.isoformat() if self.state.last_sync else "",
            live=True,
            can_edit=owner,
            archived=self.state.archived() if owner else None,
        )
        return self.web.Response(
            text=html,
            content_type="text/html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )

    async def handle_report(self, request):
        owner, board = self._audience(request)
        payload = self.state.payload()
        payload["can_edit"] = owner
        return self.web.json_response(for_audience(payload, owner=owner, board=board))

    async def handle_audit(self, request):
        """The parse audit as plain text, readable on a phone."""

        text = render_audit(
            self.state.threads, self.state.assignments(), self.config
        )
        return self.web.Response(text=text, content_type="text/plain", charset="utf-8")

    async def handle_explain(self, request):
        """Full parse trace for one thread: /explain?q=<id or part of the title>."""

        needle = (request.query.get("q") or "").strip()
        if not needle:
            names = "\n  ".join(
                f"{t.id}  {t.name}" for t in sorted(self.state.threads, key=lambda t: t.name)
            )
            body = (
                "Add ?q=<thread id or part of the title> to trace one thread.\n\n"
                f"Threads being watched ({len(self.state.threads)}):\n  {names}\n"
            )
            return self.web.Response(text=body, content_type="text/plain", charset="utf-8")

        lowered = needle.lower()
        matches = [
            t for t in self.state.threads if t.id == needle or lowered in t.name.lower()
        ]
        if not matches:
            return self.web.Response(
                text=f"No thread matches {needle!r}. Open /explain for the list.",
                content_type="text/plain",
                charset="utf-8",
                status=404,
            )
        body = "\n\n".join(
            render_explain(thread, self.config) for thread in matches[:5]
        )
        if len(matches) > 5:
            body += f"\n\n({len(matches) - 5} more matched; narrow the search.)"
        return self.web.Response(text=body, content_type="text/plain", charset="utf-8")

    async def handle_mark(self, request):
        """Mark an assignment delivered from the board, or undo it.

        The delivery itself happens in a server this bot cannot see, so in
        drop-box mode there is nothing to detect - you say so once, here, and
        it is written to the overrides file where it survives a restart.
        """

        body, ids, refused = await self._read_targets(request)
        if refused:
            return refused

        undo = bool(body.get("undo"))
        link = str(body.get("link") or "").strip() if len(ids) == 1 else ""
        try:
            for thread_id in ids:
                if undo:
                    clear_delivery(self.config.overrides_file, thread_id)
                else:
                    record_delivery(
                        self.config.overrides_file,
                        thread_id,
                        links=[link] if link else None,
                    )
        except OSError as exc:
            return self._save_failed(exc)

        self.state.reload_overrides()
        await self.publish()

        # Hand the caller the new board. The push above updates every *other*
        # open page; this makes the clicking one correct even where the event
        # stream is blocked or buffered by a proxy.
        return self._board_reply(request, ids, undo)

    async def handle_archive(self, request):
        """Archive scrapped scripts from the board, or bring them back.

        Takes ``thread_id`` or ``thread_ids``. Archived scripts leave the
        board, the digest and every alert; the owner's board lists them so
        one can be restored.
        """

        body, ids, refused = await self._read_targets(request)
        if refused:
            return refused

        undo = bool(body.get("undo"))
        try:
            if undo:
                # Forget the board's archive; one typed in the thread needs an
                # explicit "not archived" to be outvoted.
                typed = [i for i in ids if is_scrapped(self.state.get(i))]
                plain = [i for i in ids if i not in typed]
                if plain:
                    set_archived(self.config.overrides_file, plain, None)
                if typed:
                    set_archived(self.config.overrides_file, typed, False)
            else:
                set_archived(self.config.overrides_file, ids, True)
        except OSError as exc:
            return self._save_failed(exc)

        self.state.reload_overrides()
        await self.publish()
        return self._board_reply(request, ids, undo)

    #: The most scripts one batch request may touch.
    MAX_BATCH = 500

    async def _read_targets(self, request):
        """(body, thread IDs, None), or (None, None, an error response)."""

        web = self.web
        try:
            body = await request.json()
        except Exception:
            return None, None, web.json_response({"error": "expected JSON"}, status=400)
        if not isinstance(body, dict):
            return None, None, web.json_response({"error": "expected JSON"}, status=400)

        raw = body.get("thread_ids")
        if raw is None:
            raw = [body.get("thread_id")]
        if not isinstance(raw, list) or len(raw) > self.MAX_BATCH:
            return None, None, web.json_response(
                {"error": f"thread_ids must be a list of at most {self.MAX_BATCH}"},
                status=400,
            )
        ids = list(dict.fromkeys(str(i or "").strip() for i in raw))
        ids = [i for i in ids if i]
        if not ids:
            return None, None, web.json_response({"error": "thread_id is required"}, status=400)
        if not all(self.state.knows(i) for i in ids):
            return None, None, web.json_response({"error": "unknown thread"}, status=404)
        return body, ids, None

    def _save_failed(self, exc):
        log.exception("could not write overrides")
        return self.web.json_response(
            {
                "error": f"could not save: {exc}. The board needs a writable "
                "path for overrides_file - on Railway that means a volume."
            },
            status=500,
        )

    async def handle_written(self, request):
        """Mark a script written but not yet sent, or undo it.

        Private to the owner's own board: it never changes `status`, and the
        mark itself is only sent back to a board that asks for it (see
        for_audience), so neither a view link nor another dashboard reading
        the feed can tell it is there.
        """

        try:
            body = await request.json()
        except Exception:
            return self.web.json_response({"error": "expected JSON"}, status=400)

        thread_id = str(body.get("thread_id") or "").strip()
        if not thread_id:
            return self.web.json_response({"error": "thread_id is required"}, status=400)
        if not self.state.knows(thread_id):
            return self.web.json_response({"error": "unknown thread"}, status=404)

        undo = bool(body.get("undo"))
        try:
            if undo:
                clear_written(self.config.overrides_file, thread_id)
            else:
                record_written(self.config.overrides_file, thread_id)
        except OSError as exc:
            log.exception("could not write overrides")
            return self.web.json_response(
                {
                    "error": f"could not save: {exc}. The board needs a writable "
                    "path for overrides_file - on Railway that means a volume."
                },
                status=500,
            )

        self.state.reload_overrides()
        await self.publish()
        return self._board_reply(request, thread_id, undo)

    @staticmethod
    def _audience(request) -> tuple:
        """(owner, board) for this request.

        `board` is the board's own page asking - it adds ?view=board to its
        feeds. Anything else reading /report.json or /events is a feed reader,
        and is never handed the owner's private marks even with the owner
        token.
        """

        owner = request.get("role", "owner") == "owner"
        board = request.query.get("view") == "board"
        return owner, board

    def _board_reply(self, request, thread_ids, undo: bool):
        # Hand the caller the new board. The push above updates every *other*
        # open page; this makes the clicking one correct even where the event
        # stream is blocked or buffered by a proxy. Only the board's own page
        # posts here, so it gets the board's shape.
        owner = request.get("role", "owner") == "owner"
        board = self.state.payload()
        board["can_edit"] = owner
        board = for_audience(board, owner=owner, board=True)
        if isinstance(thread_ids, str):
            thread_ids = [thread_ids]
        return self.web.json_response(
            {
                "ok": True,
                "thread_id": thread_ids[0],
                "thread_ids": list(thread_ids),
                "undo": undo,
                "board": board,
            }
        )

    async def handle_favicon(self, request):
        """Browsers ask every page for a tab icon; answer quietly.

        Without this the access log fills with 404s for a file nobody asked
        for, which reads like a broken board when it is nothing of the sort.
        """

        return self.web.Response(status=204)

    async def handle_health(self, request):
        ready = bool(self.client and self.client.is_ready())
        body = {
            "ok": ready and self.state.last_sync is not None,
            "gateway_connected": ready,
            "threads": len(self.state.threads),
            "last_sync": self.state.last_sync.isoformat() if self.state.last_sync else None,
            "last_event": self.state.last_event.isoformat() if self.state.last_event else None,
            "started_at": self.started_at.isoformat(),
            "subscribers": len(self.subscribers),
        }
        return self.web.json_response(body, status=200 if body["ok"] else 503)

    async def handle_events(self, request):
        response = self.web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            }
        )
        await response.prepare(request)
        owner, board = self._audience(request)
        queue: asyncio.Queue = asyncio.Queue(maxsize=8)
        self.subscribers[queue] = (owner, board)
        try:
            opening = self.state.payload()
            opening["can_edit"] = owner
            opening = for_audience(opening, owner=owner, board=board)
            await response.write(
                b"event: board\ndata: "
                + json.dumps(opening, ensure_ascii=False).encode()
                + b"\n\n"
            )
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=25)
                    chunk = b"event: board\ndata: " + data.encode() + b"\n\n"
                except asyncio.TimeoutError:
                    chunk = b": keep-alive\n\n"  # keeps proxies from hanging up
                await response.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        finally:
            self.subscribers.pop(queue, None)
        return response

    #: Paths a read-only viewer never reaches. /audit and /explain quote the
    #: briefs back in full, which is more than a status board should share.
    OWNER_ONLY_PATHS = ("/audit", "/explain")

    def _role_for(self, supplied: str) -> Optional[str]:
        if self.access_token and supplied == self.access_token:
            return "owner"
        if self.view_token and supplied == self.view_token:
            return "viewer"
        return None

    def _auth_middleware(self):
        web = self.web

        @web.middleware
        async def guard(request, handler):
            if not self.access_token and not self.view_token:
                request["role"] = "owner"
                return await handler(request)
            # Health probes must work without the secret, and they expose
            # nothing but liveness.
            if request.path in ("/healthz", "/favicon.ico"):
                return await handler(request)

            supplied = request.query.get("k") or request.cookies.get(COOKIE) or ""
            role = self._role_for(supplied)
            if role is None:
                # Say "not found" rather than "forbidden": an unauthenticated
                # visitor learns nothing about what is here.
                return web.Response(status=404, text="Not found")

            if role == "viewer" and (
                request.method != "GET" or request.path in self.OWNER_ONLY_PATHS
            ):
                return web.Response(status=404, text="Not found")

            request["role"] = role
            response = await handler(request)
            if request.query.get("k") and not response.prepared:
                response.set_cookie(
                    COOKIE,
                    supplied,
                    httponly=True,
                    samesite="Lax",
                    max_age=60 * 60 * 24 * 365,
                )
            return response

        return guard

    def build_app(self):
        app = self.web.Application(middlewares=[self._auth_middleware()])
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/report.json", self.handle_report)
        app.router.add_post("/mark", self.handle_mark)
        app.router.add_post("/written", self.handle_written)
        app.router.add_post("/archive", self.handle_archive)
        app.router.add_get("/audit", self.handle_audit)
        app.router.add_get("/explain", self.handle_explain)
        app.router.add_get("/events", self.handle_events)
        app.router.add_get("/healthz", self.handle_health)
        app.router.add_get("/favicon.ico", self.handle_favicon)
        return app

    # --- wiring --------------------------------------------------------------

    def build_client(self):
        intents = self.dc.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.guild_messages = True
        client = self.dc.Client(intents=intents)

        @client.event
        async def on_ready():
            log.info("connected as %s", client.user)
            await self.full_resync()
            now = datetime.now(timezone.utc)
            self.tracker.prime(self.state.assignments(now), now)

        @client.event
        async def on_message(message):
            self.route(message.channel)

        @client.event
        async def on_message_edit(before, after):
            self.route(after.channel)

        @client.event
        async def on_message_delete(message):
            self.route(message.channel)

        @client.event
        async def on_thread_create(thread):
            self.route(thread)

        @client.event
        async def on_thread_update(before, after):
            self.route(after)

        @client.event
        async def on_thread_delete(thread):
            if self.state.remove(str(thread.id)):
                await self.publish()

        return client

    async def run(self) -> None:
        self.client = self.build_client()
        app = self.build_app()
        runner = self.web.AppRunner(app)
        await runner.setup()
        site = self.web.TCPSite(runner, self.host, self.port)
        await site.start()
        if self.access_token:
            log.info("board on http://%s:%s/?k=<your token>", self.host, self.port)
        else:
            log.warning(
                "board on http://%s:%s - NO ACCESS TOKEN SET, anyone with the URL "
                "can read your assignments. Set SCRIPTCHECK_ACCESS_TOKEN.",
                self.host,
                self.port,
            )

        tasks = [
            asyncio.create_task(self.client.start(self.token)),
            asyncio.create_task(self.tick()),
            asyncio.create_task(self.resync_loop()),
        ]
        try:
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_EXCEPTION
            )
            for task in done:
                task.result()  # re-raise whatever stopped us
        finally:
            for task in tasks:
                task.cancel()
            await self.client.close()
            await runner.cleanup()


def _warn_if_overrides_are_not_durable(config: Config) -> None:
    """Marking something delivered has to survive a redeploy.

    On Railway, Fly and friends the container filesystem is thrown away on
    every deploy, so a writable path is not the same as a durable one. Better
    to say so at boot than to lose the first month of corrections silently.
    """

    from pathlib import Path

    log_ = logging.getLogger("scriptcheck.live")
    path = Path(config.overrides_file)
    directory = path.parent if str(path.parent) else Path(".")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / ".scriptcheck-write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        log_.error(
            "Cannot write %s (%s). Marking assignments delivered from the board "
            "will fail until this path is writable.",
            path,
            exc,
        )
        return

    if not str(path.resolve()).startswith(("/data", "/mnt", "/var/lib")):
        log_.warning(
            "overrides at %s are on the container filesystem, which most hosts "
            "wipe on redeploy. Mount a volume and set overrides_file to a path "
            "on it (e.g. /data/overrides.json) to keep hand corrections.",
            path,
        )


def serve(config: Config, token: Optional[str] = None, host: str = "", port: int = 0) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s"
    )
    token = token or os.environ.get("DISCORD_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("No bot token. Set DISCORD_BOT_TOKEN or pass --token.")
    if (
        not config.channel_ids
        and not config.channel_name_patterns
        and not config.dropbox_channel_patterns
    ):
        logging.getLogger("scriptcheck.live").warning(
            "No channel_ids or channel_name_patterns set, so every channel in "
            "the server will be read. Set channel_name_patterns (e.g. "
            '["assignments", "workflow"]) to keep this fast and quiet.'
        )
    _warn_if_overrides_are_not_durable(config)
    board = LiveBoard(
        config,
        token,
        host or config.serve_host,
        int(port or os.environ.get("PORT") or config.serve_port),
    )
    try:
        asyncio.run(board.run())
    except KeyboardInterrupt:
        return 0
    return 0
