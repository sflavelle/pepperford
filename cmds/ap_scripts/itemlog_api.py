"""aiohttp HTTP API for an ItemLogSession.

This replaces the Flask webview that ``ap_itemlog.py`` used to serve. It keeps the
same route names and payloads, and adds:

* ``GET /state`` - a compact snapshot (progress, spheres, hints, goal flags) with
  no spoiler data and no inventories, for polling.
* ``?spoilers=0`` on ``/inspectgame`` - drops ``spoiler_log`` and each player's
  ``spoilers`` from the full payload.
* Optional bearer-token auth: set ``session.api_token`` (config
  ``bot.archipelago.itemlog_api_token`` or env ``ITEMLOG_API_TOKEN``) and every
  request needs ``Authorization: Bearer <token>``. Without a token the API serves
  openly, exactly as before, and logs a warning about who can reach it and how
  to fix it.

aiohttp is already installed as a discord.py dependency, so this costs no new
package; it is also the library the WebSocket source for live room updates will
use.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import socket
import threading
from typing import Any, Optional

from aiohttp import web

logger = logging.getLogger("ap_itemlog")

NO_TOKEN_WARNING = (
    "ItemLog API for room %s is serving on %s:%s WITHOUT a token - anyone who can reach "
    "that address can read the room state, including the spoiler log. Set "
    "bot.archipelago.itemlog_api_token in config.yaml (or ITEMLOG_API_TOKEN in the "
    "environment) to require 'Authorization: Bearer <token>', and consider binding to a "
    "tailnet address or putting it behind TLS."
)


def _dumps(obj: Any) -> str:
    # Flask's jsonify tolerated datetime/date etc.; keep that tolerance here.
    return json.dumps(obj, default=str)


def json_response(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=_dumps)


def choose_port(session, start: int = 42069) -> int:
    """Find a free port starting at 42069, skipping ports another active room owns in the DB."""
    port = start
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                s.close()

                if session.sqlcon:
                    with session.sqlcon.cursor() as cursor:
                        cursor.execute(
                            "SELECT COUNT(*) FROM archipelago.ap_all_rooms WHERE flask_port = %s AND room_id != %s AND active = 'true'",
                            (port, session.room_id),
                        )
                        if cursor.fetchone()[0] != 0:
                            raise ValueError(
                                f"Port {port} is already in use by another seed in the database."
                            )
                return port
            except (OSError, ValueError):
                port += 1


class ItemLogApi:
    """Owns the aiohttp Application and its lifecycle for one ItemLogSession."""

    def __init__(
        self,
        session,
        *,
        token: Optional[str] = None,
        host: str = "0.0.0.0",
        port: Optional[int] = None,
        cors_origin: Optional[str] = None,
    ):
        self.session = session
        self.token = token or None
        self.host = host
        self.port = port
        self.cors_origin = cors_origin

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._runner: Optional[web.AppRunner] = None

    # ------------------------------------------------------------------ auth / CORS

    @web.middleware
    async def _middleware(self, request: web.Request, handler):
        if self.cors_origin:
            if request.method == "OPTIONS":
                return web.Response(status=204, headers=self._cors_headers())
        if self.token and request.path != "/health":
            header = request.headers.get("Authorization", "")
            scheme, _, value = header.partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(
                value.strip().encode(), self.token.encode()
            ):
                response = json_response(
                    {"error": "unauthorised", "detail": "expected Authorization: Bearer <token>"},
                    status=401,
                )
                response.headers["WWW-Authenticate"] = "Bearer"
            else:
                response = await handler(request)
        else:
            response = await handler(request)
        if self.cors_origin:
            response.headers.update(self._cors_headers())
        return response

    def _cors_headers(self) -> dict:
        return {
            "Access-Control-Allow-Origin": self.cors_origin,
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        }

    # ------------------------------------------------------------------ routes

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._middleware])
        r = app.router
        r.add_get("/inspect", self._inspect)
        r.add_get("/inspectgame", self._inspectgame)
        r.add_get("/spoilitem/{player_name}/{item}", self._spoil_item)
        r.add_get("/refreshclassifications", self._refresh_classifications)
        r.add_post("/upload_data/{slotname}", self._upload_data)
        r.add_get("/progress", self._progress)
        r.add_get("/progress/{player_name}", self._player_progress)
        r.add_get("/locations/checkable", self._checkable)
        r.add_get("/locations/checkable/", self._checkable)
        r.add_get("/locations/checkable/found", self._checkable_found)
        r.add_get("/state", self._state)
        r.add_get("/health", self._health)
        return app

    async def _inspect(self, request: web.Request) -> web.Response:
        text = await asyncio.to_thread(self.session.inspect)
        return web.Response(text=text, content_type="text/plain")

    async def _inspectgame(self, request: web.Request) -> web.Response:
        data = await asyncio.to_thread(self.session.get_game)
        if request.query.get("spoilers", "1") in ("0", "false", "no"):
            data.pop("spoiler_log", None)
            for player in (data.get("players") or {}).values():
                player.pop("spoilers", None)
        return json_response(data)

    async def _spoil_item(self, request: web.Request) -> web.Response:
        data, status = await asyncio.to_thread(
            self.session.spoil_item, request.match_info["player_name"], request.match_info["item"]
        )
        return json_response(data, status=status)

    async def _refresh_classifications(self, request: web.Request) -> web.Response:
        msg, status = await asyncio.to_thread(
            self.session.refresh_classifications,
            request.query.get("game"),
            request.query.get("item"),
        )
        return web.Response(text=str(msg), status=status)

    async def _upload_data(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception as e:
            return json_response({"error": f"Invalid JSON: {e}"}, status=400)
        data, status = await asyncio.to_thread(
            self.session.upload_data, request.match_info["slotname"], payload
        )
        return json_response(data, status=status)

    async def _progress(self, request: web.Request) -> web.Response:
        data, status = await asyncio.to_thread(self.session.get_progress)
        return json_response(data, status=status)

    async def _player_progress(self, request: web.Request) -> web.Response:
        data, status = await asyncio.to_thread(
            self.session.get_player_progress, request.match_info["player_name"]
        )
        return json_response(data, status=status)

    async def _checkable(self, request: web.Request) -> web.Response:
        data = await asyncio.to_thread(self.session.get_checkable_locations, False)
        return json_response(data)

    async def _checkable_found(self, request: web.Request) -> web.Response:
        data = await asyncio.to_thread(self.session.get_checkable_locations, True)
        return json_response(data)

    async def _state(self, request: web.Request) -> web.Response:
        data = await asyncio.to_thread(self.session.get_state)
        return json_response(data)

    async def _health(self, request: web.Request) -> web.Response:
        return json_response({"ok": True, "room_id": self.session.room_id})

    # ------------------------------------------------------------------ lifecycle

    async def _serve(self, ready: threading.Event, port: int) -> None:
        app = self.build_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, port)
        await site.start()
        self._runner = runner
        self._stop_event = asyncio.Event()
        ready.set()
        logger.info(
            f"ItemLog API listening on http://{self.host}:{port} "
            f"(room {self.session.room_id}, token={'yes' if self.token else 'NO'})"
        )
        if not self.token:
            logger.warning(NO_TOKEN_WARNING % (self.session.room_id, self.host, port))
        await self._stop_event.wait()
        await runner.cleanup()

    def start_in_thread(self) -> int:
        """Serve in a dedicated thread with its own event loop; returns the port."""
        if self._thread and self._thread.is_alive() and self.port is not None:
            return self.port
        port = self.port if self.port is not None else choose_port(self.session)
        self.port = port
        ready = threading.Event()

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(self._serve(ready, port))
            finally:
                loop.close()

        self._thread = threading.Thread(
            target=_run, name=f"itemlog-api-{self.session.room_id}", daemon=True
        )
        self._thread.start()
        ready.wait(timeout=15)
        return port

    def stop(self, timeout: float = 5.0) -> None:
        if self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None
