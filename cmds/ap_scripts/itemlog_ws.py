"""Live websocket connection to one Archipelago room (the itemlog's realtime source).

What the room server (the port the webhost reports as ``last_port``) speaks, per the
0.6.8 MultiServer source:

* every frame is a JSON list (or single object) of packets - ``send_msgs`` always
  batches through a list;
* on connect the server sends ``RoomInfo`` unprompted (password flag, games, version,
  datapackage checksums, seed_name, time) - no auth yet;
* the client then sends ``Connect``: ``password`` (None ok, key required), ``name`` (a
  slot name from the room, else ConnectionRefused InvalidSlot), ``version`` as a TYPED
  version object (``{"major":0,"minor":6,"build":8,"class":"Version"}`` - a plain
  [0,6,8] fails the compatibility==0 check), ``tags``, ``items_handling``, ``uuid``,
  ``game`` and ``slot_data``. A non-game tag (Tracker / HintGame / TextOnly) lets
  ``game`` be ``""`` and marks the connection read-only; ``items_handling`` 0 means no
  ReceivedItems; ``slot_data`` False keeps the (big) slot data out of the reply;
* the reply is ``ConnectionRefused`` {"errors": [...]} or ``Connected`` - a snapshot:
  team, slot, players, slot_info, checked_locations, missing_locations, hint_points;
* after that: ``PrintJSON`` (everything the room broadcasts - ItemSend with a structured
  NetworkItem, chat, joins/parts, hints, goals, releases, collects), ``RoomUpdate``
  (checked_locations for the slot we attached to, hints, permissions...), ``Bounced``
  (tag-addressed broadcasts - DeathLink etc. - we get those whose tag is in our
  ``tags``), SetReply, ...

Whether the room is up is the webhost's call: ``/api/room_status/<room>`` gives
``last_port``, ``last_activity`` and ``timeout``; the room is up while
``last_activity + timeout`` is in the future (the webhost rewinds last_activity by
timeout when it spins a room down). ``last_port`` can change on respin, so the status is
re-read before every connection attempt.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

import aiohttp

logger = logging.getLogger("ap_itemlog")

# Tags that let a client connect without a game (MultiServer._non_game_messages). They
# also set no_locations on the server side: LocationChecks and a goal StatusUpdate from
# such a client are refused, which is exactly what a read-only observer wants.
NON_GAME_TAGS = ("Tracker", "HintGame", "TextOnly")

DEFAULT_TAGS = ("Tracker",)
CONNECT_TIMEOUT = 15.0
RECONNECT_DELAY = 5.0
STATUS_INTERVAL = 30.0
HEARTBEAT = 30.0


def decode_packets(data: str) -> list[dict]:
    """Decode one frame: the server sends a JSON list of packets (occasionally a dict)."""
    try:
        decoded = json.loads(data)
    except ValueError:
        logger.warning(f"Websocket frame was not JSON: {data[:120]!r}")
        return []
    if isinstance(decoded, dict):
        return [decoded]
    if isinstance(decoded, list):
        return [p for p in decoded if isinstance(p, dict)]
    return []


def parse_last_activity(value: Any) -> Optional[datetime]:
    """room_status last_activity is an HTTP date ("Sat, 26 Dec 2026 11:41:41 GMT")."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            dt = parsedate_to_datetime(value)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pass
    return None


class RoomWebsocket:
    """Thread that keeps a read-only ("Tracker") websocket attached to one room.

    Packets are handed to ``session.handle_ws_packet(pkt)`` - the session decides what
    to do with them. ``start()`` is non-blocking; ``stop()`` cancels the loop and joins
    the thread; ``status()`` is a small dict for ``/state``.
    """

    def __init__(
        self,
        session,
        hostname: str,
        room_id: str,
        player: Optional[str] = None,
        tags: Iterable[str] = DEFAULT_TAGS,
        password: Optional[str] = None,
        status_url: Optional[str] = None,
        port: Optional[int] = None,
        secure: bool = True,
        reconnect_delay: float = RECONNECT_DELAY,
        status_interval: float = STATUS_INTERVAL,
        heartbeat: float = HEARTBEAT,
        connect_timeout: float = CONNECT_TIMEOUT,
        on_packet: Optional[Callable[[dict], None]] = None,
    ):
        self.session = session
        self.hostname = hostname
        self.room_id = room_id
        self.player = player
        self.tags = list(tags or DEFAULT_TAGS)
        self.password = password
        self.secure = secure
        self.status_url = status_url or f"https://{hostname}/api/room_status/{room_id}"
        # the webhost origin (scheme://host[:port]) for the datapackage API: same origin as
        # the room_status call, which is not the room's websocket port
        _parts = urlsplit(self.status_url)
        self.web_origin = f"{_parts.scheme}://{_parts.netloc}" if _parts.netloc else None
        self.fixed_port = port
        self.reconnect_delay = reconnect_delay
        self.status_interval = status_interval
        self.heartbeat = heartbeat
        self.connect_timeout = connect_timeout
        self.on_packet = on_packet

        self._uuid = str(uuid.uuid4())
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None

        # public state (read by status() and tests)
        self.connected = False
        self.port: Optional[int] = None
        self.team: Optional[int] = None
        self.slot: Optional[int] = None
        self.room_info: Optional[dict] = None
        self.connection_errors: list = []
        self.packets: Counter = Counter()
        self.last_packet_at: Optional[float] = None
        self.last_connect_error: Optional[str] = None
        # in-memory id -> name maps, built from the room's datapackage checksums:
        # {game: {"checksum": str, "items": {int: name}, "locations": {int: name}}}
        self.id_maps: dict = {}
        self._datapackages: dict = {}

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> "RoomWebsocket":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name=f"itemlog-ws-{self.room_id}", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        loop, task = self._loop, self._task
        if loop is not None and task is not None:
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # loop already closed
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def status(self) -> dict:
        return {
            "connected": self.connected,
            "port": self.port,
            "player": self.player,
            "tags": list(self.tags),
            "team": self.team,
            "slot": self.slot,
            "packets": dict(self.packets),
            "last_packet_at": self.last_packet_at,
            "errors": list(self.connection_errors),
        }

    # ------------------------------------------------------------------ thread / loop

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main())
        except asyncio.CancelledError:
            pass
        except Exception:  # pragma: no cover - the loop must never take the bot down
            logger.exception(f"[ws {self.room_id}] websocket thread crashed")
        finally:
            self.connected = False
            try:
                loop.close()
            except Exception:
                pass
            self._loop = None
            self._task = None

    async def _sleep(self, delay: float) -> None:
        """Sleep, but wake up early if stop() was called."""
        end = time.time() + max(0.0, delay)
        while not self._stop.is_set() and time.time() < end:
            await asyncio.sleep(min(0.25, max(0.0, end - time.time())))

    async def _main(self) -> None:
        self._task = asyncio.current_task()
        timeout = aiohttp.ClientTimeout(total=self.connect_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            while not self._stop.is_set():
                port = self.fixed_port
                player = self.player
                if port is None:
                    status = await self._fetch_status(http)
                    if status is None:
                        await self._sleep(self.status_interval)
                        continue
                    if not self.room_is_running(status):
                        logger.info(
                            f"[ws {self.room_id}] room not running "
                            f"(last activity {status.get('last_activity')}); rechecking in "
                            f"{self.status_interval:.0f}s"
                        )
                        await self._sleep(self.status_interval)
                        continue
                    port = status.get("last_port")
                    if player is None:
                        players = status.get("players") or []
                        if players:
                            player = players[0][0]
                if not player:
                    logger.warning(f"[ws {self.room_id}] no player name to connect as")
                    await self._sleep(self.status_interval)
                    continue
                self.player = player
                try:
                    await self._connect(http, port, player)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.last_connect_error = f"{type(e).__name__}: {e}"
                    logger.warning(f"[ws {self.room_id}] connection to port {port} failed: {self.last_connect_error}")
                finally:
                    self.connected = False
                if not self._stop.is_set():
                    await self._sleep(self.reconnect_delay)

    async def _fetch_status(self, http: aiohttp.ClientSession) -> Optional[dict]:
        try:
            async with http.get(self.status_url) as resp:
                if resp.status != 200:
                    logger.debug(f"[ws {self.room_id}] room_status HTTP {resp.status}")
                    return None
                return await resp.json(content_type=None)
        except Exception as e:
            self.last_connect_error = f"room_status: {type(e).__name__}: {e}"
            logger.debug(f"[ws {self.room_id}] room_status failed: {self.last_connect_error}")
            return None

    @staticmethod
    def room_is_running(status: dict) -> bool:
        """True while the webhost considers the room up (last_activity within timeout)."""
        if not status.get("last_port"):
            return False
        last_activity = parse_last_activity(status.get("last_activity"))
        if last_activity is None:
            return True  # can't tell; let the connect attempt decide
        timeout = status.get("timeout") or 7200
        return (datetime.now(timezone.utc) - last_activity).total_seconds() <= timeout

    # ------------------------------------------------------------------ one connection

    async def _connect(self, http: aiohttp.ClientSession, port: int, player: str) -> None:
        scheme = "wss" if self.secure else "ws"
        url = f"{scheme}://{self.hostname}:{port}/"
        logger.info(f"[ws {self.room_id}] connecting to {url}")
        async with http.ws_connect(
            url,
            compress=15,  # permessage-deflate; the server warns clients that skip it
            heartbeat=self.heartbeat or None,
            max_msg_size=0,
        ) as ws:
            self.port = port
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    for pkt in decode_packets(msg.data):
                        await self._handle_packet(ws, pkt, player, http)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.warning(f"[ws {self.room_id}] websocket error: {ws.exception()}")
                    break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    break
        logger.info(f"[ws {self.room_id}] websocket closed (code {ws.close_code})")

    async def _build_id_maps(self, http: aiohttp.ClientSession, room_info: dict) -> None:
        """id -> name maps for the room's games, from each game's datapackage.

        RoomInfo carries datapackage_checksums per game; the same JSON the DB import
        fetches is the authoritative name table for this room (ids are per datapackage,
        and the flat DB columns are ambiguous for worlds that changed since).
        """
        checksums = room_info.get("datapackage_checksums") or {}
        changed = False
        for game, checksum in checksums.items():
            if game in self.id_maps or not checksum:
                continue
            dp = self._datapackages.get(checksum)
            if dp is None:
                origin = self.web_origin or f"{'https' if self.secure else 'http'}://{self.hostname}"
                url = f"{origin}/api/datapackage/{checksum}"
                try:
                    async with http.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                        if resp.status != 200:
                            logger.warning(f"[ws {self.room_id}] datapackage {checksum} for {game}: HTTP {resp.status}")
                            continue
                        dp = await resp.json(content_type=None)
                except Exception as e:
                    logger.warning(f"[ws {self.room_id}] could not fetch datapackage {checksum} for {game}: {e}")
                    continue
                self._datapackages[checksum] = dp
            self.id_maps[game] = {
                "checksum": checksum,
                "items": {int(i): n for n, i in (dp.get("item_name_to_id") or {}).items()},
                "locations": {int(i): n for n, i in (dp.get("location_name_to_id") or {}).items()},
            }
            changed = True
        if changed:
            logger.info(
                f"[ws {self.room_id}] ID maps loaded: "
                + ", ".join(f"{g} ({len(m['items'])} items / {len(m['locations'])} locations)"
                            for g, m in self.id_maps.items())
            )
            if self.session is not None:
                self.session.set_id_maps(self.id_maps)

    async def _handle_packet(self, ws, pkt: dict, player: str, http: aiohttp.ClientSession = None) -> None:
        cmd = pkt.get("cmd", "?")
        self.packets[cmd] += 1
        self.last_packet_at = time.time()

        if cmd == "RoomInfo":
            self.room_info = pkt
            if pkt.get("password") and not self.password:
                logger.warning(
                    f"[ws {self.room_id}] room has a password - add `password` to the itemlog entry"
                )
            await ws.send_str(self.connect_payload(pkt, player))
            if http is not None:
                await self._build_id_maps(http, pkt)
            version = pkt.get("version") or {}
            logger.info(
                f"[ws {self.room_id}] RoomInfo: seed {pkt.get('seed_name')}, "
                f"server {version}, games {pkt.get('games')} - Connect sent as {player!r} tags={self.tags}"
            )
            return

        if cmd == "ConnectionRefused":
            self.connection_errors = list(pkt.get("errors") or [])
            logger.error(f"[ws {self.room_id}] connection refused: {self.connection_errors}")
        elif cmd == "Connected":
            self.connected = True
            self.connection_errors = []
            self.team, self.slot = pkt.get("team"), pkt.get("slot")
            logger.info(
                f"[ws {self.room_id}] connected as {player} (team {self.team}, slot {self.slot}); "
                f"snapshot {len(pkt.get('checked_locations') or [])} checked / "
                f"{len(pkt.get('missing_locations') or [])} missing"
            )

        if self.on_packet is not None:
            try:
                self.on_packet(pkt)
            except Exception:
                logger.exception(f"[ws {self.room_id}] on_packet handler failed for {cmd}")
        if self.session is not None:
            try:
                self.session.handle_ws_packet(pkt)
            except Exception:
                logger.exception(f"[ws {self.room_id}] session handler failed for {cmd}")

    def connect_payload(self, room_info: dict, player: str) -> str:
        """The Connect packet, built the way CommonClient.send_connect does it."""
        version = dict(room_info.get("version") or {})
        if "class" not in version:
            # the server compares this against its own Version tuple; the class marker is
            # how AP's typed JSON says "this dict is a Version"
            version = {"major": version.get("major"), "minor": version.get("minor"),
                       "build": version.get("build"), "class": "Version"}
        non_game = any(tag in NON_GAME_TAGS for tag in self.tags)
        connect = {
            "cmd": "Connect",
            "password": self.password,
            "name": player,
            "version": version,
            "tags": list(self.tags),
            "items_handling": 0,  # no ReceivedItems: we only watch
            "uuid": self._uuid,
            "game": "" if non_game else self.game_name or "",
            "slot_data": False,
        }
        return json.dumps([connect])

    # set by the session when it knows it (only needed without a non-game tag)
    game_name: Optional[str] = None
