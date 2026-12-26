"""ItemLogSession: the Archipelago item log as an instantiable object.

Extracted from ``ap_itemlog.py``, which kept its state in module globals and did
its configuration (and ``sys.exit(1)``) at import time - so it could only ever
run as one process-wide script, launched as a subprocess by the Discord bot
(``cmds/archipelago.py``).

Everything that used to be a module global now lives on :class:`ItemLogSession`,
one instance per room:

* ``session.start()`` spawns the watcher / release / collect threads, so the bot
  can hold the session and keep running its own event loop.
* outbound Discord messages go through ``session.sink`` (see
  :meth:`_emit`) - unset means the old webhook POSTs, set means they land in
  ``session.outbox`` for the bot to send.
* ``python ap_itemlog.py`` still works: it is a thin wrapper around
  ``ItemLogSession.from_env()``.

The conversion from the old module-level functions is deliberately mechanical:
function bodies are unchanged except that state names are ``self.``-prefixed.
"""
from __future__ import annotations

import ast
import fnmatch
import json
import logging
import os
import pathlib
import queue
import random
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

import dateparser
import graphviz
import psycopg2 as psql
import regex as re
import requests
import yaml

from cmds.ap_scripts.itemlog_api import ItemLogApi
from cmds.ap_scripts.itemlog_ws import RoomWebsocket
from cmds.ap_scripts.emitter import event_emitter
from cmds.ap_scripts.game_handlers import (
    HandlerContext,
    SendEvent,
    dispatch,
    dispatch_announcements,
    get_handler_fuzzy,
)
from cmds.ap_scripts.requirements import format_requirements
from cmds.ap_scripts.utils import (
    Game,
    Item,
    Location,
    Player,
    PlayerSettings,
    handle_item_tracking,
    handle_location_hinting,
    handle_location_tracking,
)

DEBUG = (
    os.getenv("DEBUG_MODE", "").lower() if os.getenv("DEBUG_MODE", "") != "" else False
)
if DEBUG in ["1", "true", "yes", "on"]:
    DEBUG = True
else:
    DEBUG = False

logger = logging.getLogger("ap_itemlog")

# Time interval between checks (in seconds)
INTERVAL = 60
# Maximum Discord message length in characters
MAX_MSG_LENGTH = 2000
# How long to wait for items in a release/collect buffer
RELEASE_DELTA = timedelta(seconds=2)
# How long websocket item-send lines are batched before being processed (and posted as one)
WS_ITEM_BATCH_INTERVAL = 3.0

# Timezones for timestamp parsing
timezones = {
    "archipelago.gg": "Etc/UTC",
    "rando.thegeneral.chat": "America/Chicago",
    "neurario.com": "Australia/Melbourne",
}

# Get the timezone from the machine this is running on
local_timezone = time.tzname[time.daylight]


@dataclass
class Outbound:
    """A message the session wants to send. Consumed by the bot, or posted to webhooks."""

    kind: str  # "log" | "chat" | "meta"
    content: str
    username: Optional[str] = None


def load_config(path: str | pathlib.Path = "config.yaml") -> dict:
    with open(path, "r", encoding="UTF-8") as file:
        return yaml.safe_load(file)


def connect_db(cfg: dict):
    """The same connection the script used to open at import time; False if it fails."""
    sqlcfg = cfg["bot"]["psql"]
    try:
        return psql.connect(
            dbname=sqlcfg["database"],
            user=sqlcfg["user"],
            password=sqlcfg["password"] if "password" in sqlcfg else None,
            host=sqlcfg["host"],
            port=sqlcfg["port"],
        )
    except psql.OperationalError:
        logger.warning(
            "Could not connect to the database, some features will be unavailable. "
            "Check your configuration and database status."
        )
        return False


def configure_logging(session: "ItemLogSession") -> None:
    """Console + per-room file handler, as the script used to set up at import time."""
    if not getattr(configure_logging, "_console_done", False):
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("[%(name)s %(process)d][%(levelname)s] %(message)s")
        )
        logger.setLevel(logging.DEBUG if session.debug else logging.INFO)
        logger.addHandler(handler)
        configure_logging._console_done = True
    os.makedirs("logs", exist_ok=True)
    logfile = logging.FileHandler(f"logs/room_{session.room_id}.log", encoding="UTF-8")
    logfile.setFormatter(
        logging.Formatter("[%(asctime)s][%(levelname)s] %(message)s")
    )
    logger.addHandler(logfile)
    session.logfile = logfile


class ItemLogSession:
    """One room's item log: watcher, buffers and outbound messages.

    Construct with explicit values, or use :meth:`from_env` for the old script's
    behaviour (LOG_URL / SESSION_COOKIE / SPOILER_URL / WEBHOOK_URL / MSGHOOK_URL /
    METAHOOK_URL, plus config.yaml for extra webhooks and the database).
    """

    def __init__(
        self,
        *,
        log_url: str,
        session_cookie: Optional[str] = None,
        spoiler_url: Optional[str] = None,
        webhook_urls: Optional[Iterable[str]] = None,
        msg_webhooks: Optional[Iterable[str]] = None,
        meta_webhook: Optional[str] = None,
        cfg: Optional[dict] = None,
        sqlcon=None,
        interval: int = INTERVAL,
        debug: bool = DEBUG,
        serve_http: bool = True,
        api_token: Optional[str] = None,
        api_cors_origin: Optional[str] = None,
        websocket: bool = True,
        ws_player: Optional[str] = None,
        ws_tags: Optional[Iterable[str]] = None,
        ws_password: Optional[str] = None,
    ):
        if not log_url:
            raise ValueError("ItemLogSession needs a log_url (https://<host>/log/<room_id>)")
        self.cfg = cfg
        self.sqlcon = sqlcon
        self.interval = interval
        self.debug = debug
        self.serve_http = serve_http

        parts = log_url.split("/")
        self.hostname = parts[2]
        self.room_id = parts[-1]
        self.log_url = f"https://{self.hostname}/log/{self.room_id}"
        self.api_url = f"https://{self.hostname}/api/room_status/{self.room_id}"

        self.session_cookie = session_cookie
        self.seed_url = spoiler_url
        self.seed_id = None
        self.spoiler_url = None
        if spoiler_url:
            self.seed_id = spoiler_url.split("/")[-1]
            self.spoiler_url = f"https://{self.hostname}/dl_spoiler/{self.seed_id}"
        self.seed_address = None

        self.webhook_urls = [w for w in (webhook_urls or []) if w]
        self.msg_webhooks = [w for w in (msg_webhooks or []) if w]
        self.meta_webhook = [meta_webhook] if meta_webhook else []

        self.start_time = None
        self.release_buffer = {}
        self.collect_buffer = {}
        self.message_buffer = []

        self.game = Game()
        self.game.hostname = self.hostname
        self.game.room_id = self.room_id
        self.game.seed_id = self.seed_id

        # outbound: sink=None posts to webhooks exactly as before; set it (e.g. to
        # self.outbox.put) to have the bot deliver the messages instead.
        self.sink = None
        self.outbox: "queue.Queue[Outbound]" = queue.Queue()
        self.logfile = None

        # aiohttp API (was the Flask webview). Token is optional but recommended;
        # without one the API serves openly and logs a warning (see itemlog_api).
        self.api_token = api_token or None
        self.api_cors_origin = api_cors_origin or None
        self.http: Optional[ItemLogApi] = None
        self.api_port: Optional[int] = None
        self._port_pushed = False

        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._subscribed = False

        # live room websocket (cmds/ap_scripts/itemlog_ws.py). Opt-out with websocket=False.
        self.websocket = websocket
        self.ws_player = ws_player
        self.ws_tags = list(ws_tags or ["Tracker"])
        self.ws_password = ws_password
        self.ws: Optional[RoomWebsocket] = None
        self.ws_snapshot: Optional[dict] = None
        self.ws_json_types: dict = {}
        self.ws_bounces = 0
        self._last_deathlink_time = None
        self.ws_checked: dict = {}  # player name -> set of location ids the WS says are checked
        self._ws_players: dict = {}  # slot -> player name (from the Connected packet)
        self._ws_me: Optional[str] = None  # the player we are attached to (our slot)
        self._ws_team: Optional[int] = None
        self._chat_seen: dict = {}  # (sender, message) -> when sent via the websocket
        self._ws_item_lines: list[str] = []  # ItemSend lines waiting for the batch window
        self._ws_item_since: Optional[float] = None
        self._ws_line_lock = threading.Lock()
        self._ws_process_lock = threading.RLock()
        # id -> name maps from the room's datapackage (filled by the websocket, or by
        # set_id_maps); {game: {"checksum", "items": {id: name}, "locations": {id: name}}}
        self.id_maps: dict = {}

    # ------------------------------------------------------------------ classmethod

    @classmethod
    def from_env(cls, cfg: Optional[dict] = None, config_path: str = "config.yaml") -> "ItemLogSession":
        """Build a session the way ``python ap_itemlog.py`` always did. Exits if unconfigured."""
        log_url = os.getenv("LOG_URL")
        session_cookie = os.getenv("SESSION_COOKIE")
        seed_url = os.getenv("SPOILER_URL")
        webhook_urls = [os.getenv("WEBHOOK_URL")]
        msg_webhooks = [os.getenv("MSGHOOK_URL")]
        meta_webhook = [os.getenv("METAHOOK_URL")]

        if cfg is None:
            cfg = load_config(config_path)

        ws_player = ws_tags = ws_password = None
        # extra webhooks for this room, from config.yaml
        if (
            cfg is not None
            and "bot" in cfg
            and "archipelago" in cfg["bot"]
            and "itemlogs" in cfg["bot"]["archipelago"]
        ):
            for log in cfg["bot"]["archipelago"]["itemlogs"]:
                if log["log_url"] == log_url:
                    if "webhooks" in log and len(log["webhooks"]) > 1:
                        webhook_urls.extend(log["webhooks"][1:])
                    if "msghooks" in log and len(log["msghooks"]) > 1:
                        msg_webhooks.extend(log["msghooks"][1:])
                    ws_player = log.get("player")
                    ws_tags = log.get("tags")
                    ws_password = log.get("password")
                    break

        if not (bool(log_url) or bool(webhook_urls) or bool(session_cookie)):
            logger.error("Something required isn't configured properly!")
            for var in [("LOG_URL", log_url), ("WEBHOOK_URL", webhook_urls), ("SESSION_COOKIE", session_cookie)]:
                logger.error(f"{var[0]}: {var[1]}")
            raise SystemExit(1)

        api_cfg = (cfg or {}).get("bot", {}).get("archipelago", {}) or {}
        api_token = os.getenv("ITEMLOG_API_TOKEN") or api_cfg.get("itemlog_api_token")

        session = cls(
            log_url=log_url,
            session_cookie=session_cookie,
            spoiler_url=seed_url,
            webhook_urls=webhook_urls,
            msg_webhooks=msg_webhooks,
            meta_webhook=meta_webhook[0],
            cfg=cfg,
            sqlcon=connect_db(cfg) if cfg else None,
            api_token=api_token,
            api_cors_origin=api_cfg.get("itemlog_api_cors_origin"),
            websocket=api_cfg.get("itemlog_websocket", True),
            ws_player=ws_player,
            ws_tags=ws_tags,
            ws_password=ws_password,
        )
        configure_logging(session)
        return session

    # ------------------------------------------------------------------ lifecycle

    def subscribe_events(self) -> None:
        if not self._subscribed:
            event_emitter.on("milestone", self.handle_milestone_message)
            # event_emitter.on("sphere_completion", self.handle_sphere_message)
            self._subscribed = True

    def unsubscribe_events(self) -> None:
        if self._subscribed:
            event_emitter.off("milestone", self.handle_milestone_message)
            self._subscribed = False

    def start(self) -> "ItemLogSession":
        """Spawn the release/collect threads and the watcher (non-blocking)."""
        if self._threads:
            raise RuntimeError(f"itemlog {self.room_id} is already running")
        self.subscribe_events()
        self._stop.clear()
        for target, name in (
            (self.process_releases, f"itemlog-releases-{self.room_id}"),
            (self.process_collects, f"itemlog-collects-{self.room_id}"),
            (lambda: self.watch_log(self.log_url, self.interval), f"itemlog-watch-{self.room_id}"),
            (self._ws_flush_loop, f"itemlog-wsflush-{self.room_id}"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        if self.websocket and self.ws is None:
            self.ws = RoomWebsocket(
                self,
                self.hostname,
                self.room_id,
                player=self.ws_player,
                tags=self.ws_tags,
                password=self.ws_password,
                status_url=self.api_url,
            )
            self.ws.game_name = getattr(self.game, "game", None)
            self.ws.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """Ask the loops to finish; wait briefly, then unhook from the emitter."""
        self._stop.set()
        if self.ws is not None:
            self.ws.stop(timeout=timeout)
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads.clear()
        self.unsubscribe_events()
        if self.http is not None:
            self.http.stop()

    def run_forever(self) -> None:
        """The old ``__main__``: blocking, until Ctrl-C or stop()."""
        logger.info(f"logging messages from AP Room ID {self.room_id}")
        try:
            self.start()
            while any(t.is_alive() for t in self._threads):
                time.sleep(1)
        except KeyboardInterrupt:
            self.stop()

    def drain_outbox(self) -> list[Outbound]:
        """Return every message queued since the last call (for self.sink users)."""
        messages = []
        while True:
            try:
                messages.append(self.outbox.get_nowait())
            except queue.Empty:
                return messages

    def _emit(self, kind: str, content: str, username: Optional[str] = None) -> bool:
        """True if a sink consumed the message (nothing to post to webhooks)."""
        if self.sink is not None:
            self.sink(Outbound(kind=kind, content=content, username=username))
            return True
        return False

    # ------------------------------------------------------------------ methods (from module functions)

    # ------------------------------------------------------------------ websocket packets

    def set_id_maps(self, maps: dict) -> None:
        """Install the room's id -> name maps (item/location ids are per datapackage)."""
        self.id_maps = maps
        logger.info(
            "ID maps set: "
            + ", ".join(f"{g} ({len(m.get('items', {}))} items / {len(m.get('locations', {}))} locations)"
                        for g, m in maps.items())
        )

    def resolve_item_id(self, game: str, item_id: int):
        """Name for an item id in a game's datapackage (None if unknown)."""
        return (self.id_maps.get(game, {}).get("items") or {}).get(item_id)

    def resolve_location_id(self, game: str, location_id: int):
        """Name for a location id in a game's datapackage (None if unknown)."""
        return (self.id_maps.get(game, {}).get("locations") or {}).get(location_id)

    def handle_ws_packet(self, pkt: dict) -> None:
        """One packet from the room websocket (see cmds/ap_scripts/itemlog_ws.py).

        Phase 2: checked_locations from Connected/RoomUpdate are applied to the game state
        (location.is_checked only - Item.found, inventory and the announcement messages
        stay with the HTML log parser, whose `if Item.found: continue` guard would skip
        them if we marked items found here). Everything else is logged/counted.
        """
        cmd = pkt.get("cmd")
        if cmd == "Connected":
            checked = pkt.get("checked_locations") or []
            missing = pkt.get("missing_locations") or []
            self.ws_snapshot = {"checked": len(checked), "missing": len(missing)}
            self._ws_players = {
                p.get("slot"): p.get("name") or p.get("alias") for p in (pkt.get("players") or [])
            }
            self._ws_team = pkt.get("team")
            name = self._ws_players.get(pkt.get("slot"))
            self._ws_me = name or self._ws_me
            if name:
                self.ws_checked[name] = {int(i) for i in checked}
                self._apply_ws_checked(name)
            logger.info(
                f"Websocket snapshot: {len(checked)} checked / {len(missing)} missing "
                f"(team {pkt.get('team')}, slot {pkt.get('slot')}, player {name})"
            )
        elif cmd == "RoomUpdate":
            if "checked_locations" in pkt:
                # after a check this is the delta; update_checked_locations (release/collect)
                # sends the full list - union is right for both, as CommonClient does
                ids = {int(i) for i in pkt.get("checked_locations") or []}
                name = self._ws_me
                if name is None and len(self._ws_players) == 1:
                    name = next(iter(self._ws_players.values()))
                if name:
                    bucket = self.ws_checked.setdefault(name, set())
                    new = ids - bucket
                    bucket |= ids
                    if new:
                        logger.info(f"Websocket RoomUpdate: {len(new)} new check(s) for {name}")
                        self._apply_ws_checked(name)
            else:
                keys = sorted(k for k in pkt if k != "cmd")
                logger.debug(f"Websocket RoomUpdate: {keys}")
        elif cmd == "PrintJSON":
            ptype = pkt.get("type") or "?"
            self.ws_json_types[ptype] = self.ws_json_types.get(ptype, 0) + 1
            text = ""
            for part in pkt.get("data") or []:
                if part.get("text"):
                    text = part["text"]
                    break
            if ptype == "ItemSend":
                # item sends are batched (~3s) so a burst becomes one message; the
                # parsed line runs the same branch the HTML log line would
                line = self._ws_item_send_line(pkt)
                if line is not None:
                    with self._ws_line_lock:
                        self._ws_item_lines.append(line)
                        if self._ws_item_since is None:
                            self._ws_item_since = time.time()
            elif ptype in ("Chat", "Goal", "Release", "Collect", "Join", "Part") and text:
                # chat and goals stay live; releases also open the release buffer
                self._process_ws_lines([self._ws_line(f"Notice (all): {text}")])
            else:
                logger.debug(f"Websocket PrintJSON[{ptype}]: {text[:140]}")
        elif cmd == "Bounced":
            self.ws_bounces += 1
            tags = pkt.get("tags") or []
            data = pkt.get("data") or {}
            if "DeathLink" in tags:
                self._handle_deathlink(data)
            elif data:
                logger.info(f"Websocket Bounced {tags}: {str(data)[:200]}")
            else:
                # CommonClient's 100s keepalive: {"cmd": "Bounce", "slots": [slot]} with no data
                logger.debug(f"Websocket Bounced {tags} (no data)")
        elif cmd == "ConnectionRefused":
            logger.error(f"Websocket connection refused: {pkt.get('errors')}")
        else:
            logger.debug(f"Websocket packet {cmd}: {json.dumps(pkt)[:200]}")

    def _handle_deathlink(self, data: dict) -> None:
        """A DeathLink bounce: {time, source, cause} - deaths never show in the room log."""
        when = data.get("time")
        if when is not None and when == self._last_deathlink_time:
            return
        self._last_deathlink_time = when
        source = data.get("source") or "someone"
        cause = (data.get("cause") or "").strip()
        logger.info(f"[DeathLink] {source}: {cause or '(no cause given)'}")
        if cause.startswith(source):
            # e.g. "Splatoonic was defeated by an envoy." - the cause already names the player
            text = f"\U0001f480 **{source}**{cause[len(source):]}"
        else:
            text = f"\U0001f480 **{source}** died" + (f": {cause}" if cause else " (DeathLink)")
        with self._ws_process_lock:
            self.message_buffer.append(text)
            self._flush_message_buffer()

    def _apply_ws_checked(self, player_name: str) -> None:
        """Mark locations the websocket reports as checked (id -> name via id_maps).

        Sets `location.is_checked` on the spoiler's Item objects and refreshes the counts;
        idempotent, and the log parser's own path (Item.found / collect_item) is untouched.
        """
        ids = self.ws_checked.get(player_name) or set()
        player = self.game.players.get(player_name)
        if not ids or player is None:
            return
        id_map = (self.id_maps.get(getattr(player, "game", None)) or {}).get("locations") or {}
        spoiler = self.game.spoiler_log.get(player_name) or {}
        changed = 0
        unknown = 0
        for lid in ids:
            name = id_map.get(lid)
            if name is None:
                unknown += 1
                continue
            item = spoiler.get(name)
            if item is None:
                continue
            loc = getattr(item, "location", None)
            if loc is not None and loc.is_checked is not True:
                loc.is_checked = True
                changed += 1
        if changed:
            player.update_locations(self.game)
            self.game.update_locations()
            logger.info(
                f"Websocket marked {changed} location check(s) for {player_name} "
                f"({player.collected_locations}/{player.total_locations})"
            )
        if unknown:
            logger.debug(f"Websocket: {unknown} checked id(s) not in the {getattr(player, 'game', None)} id map")

    # ------------------------------------------------------------------ local state file
    # last_line (and a few other bits) used to live only in archipelago.ap_all_rooms, which
    # needs the room row the bot creates for guild integration - a room without one never
    # persisted anything (pushdb is an UPDATE that quietly matched 0 rows). Keep the
    # itemlog's own progress on disk next to the rest of the per-room cache.

    @property
    def state_path(self) -> pathlib.Path:
        return pathlib.Path(f".cache/{self.room_id}/state.json")

    def load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="UTF-8"))
        except (OSError, ValueError):
            return {}

    def save_state(self, **changes) -> None:
        state = self.load_state()
        state.update({k: v for k, v in changes.items() if v is not None})
        state["updated"] = datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = pathlib.Path(str(self.state_path) + ".tmp")
            tmp.write_text(json.dumps(state, indent=1, default=str), encoding="UTF-8")
            os.replace(tmp, self.state_path)
        except OSError as e:
            logger.warning(f"Could not write state file {self.state_path}: {e}")

    def goaled(self, player):
        return self.game.players[player].is_finished()

    def dim_if_goaled(self, p):
        return "-# " if self.goaled(p) else ""

    def parse_to_datetime(self, timestamp_str: str) -> datetime:
        return dateparser.parse(
            timestamp_str[:-3],  # strip milliseconds
            settings={
                "TIMEZONE": timezones.get(self.hostname, "Etc/UTC"),
                "TO_TIMEZONE": local_timezone,
                "RETURN_AS_TIMEZONE_AWARE": True,
            },
        )

    def process_spoiler_log(self, seed_url):

        spoiler_url = f"https://{self.hostname}/dl_spoiler/{self.seed_id}"

        spoiler_log = requests.get(spoiler_url, timeout=10)
        spoiler_text = spoiler_log.text.split("\n")

        parse_mode = "Seed Info"
        working_player = None
        current_sphere: int = None
        sphere_item_count = 0
        solo_mode = False  # single-player spoilers have no (player)/(receiver) annotations

        regex_patterns = {
            "location": re.compile(r"^\s*(.+) \((.+?)\): (.+) \((.+?)\)$"),
            # single-player format: "Location: Item" (no player/receiver annotations)
            "solo_location": re.compile(r"^\s*(.+?):\s*(.+)$"),
            "starting_item": re.compile(r"^\s*(.+) \((.+?)\)$"),
            "pokemon_locations": re.compile(r"^Wild Pokemon \((.+?)\):$"),
        }

        def parse_to_type(s):
            # Try int, float, bool, list, dict, or fallback to str
            try:
                return ast.literal_eval(s)
            except Exception:
                return s

        def parse_line(line):
            current_key, value = line.strip().split(":", 1)
            value_str = value.lstrip()
            key = current_key.strip().replace("_", " ")

            return key, value_str

        def smart_split(s):
            # Split on commas, ignoring those inside [], (), or {}
            parts = []
            bracket_level = 0
            curr = []
            for char in s:
                if char in "[({":
                    bracket_level += 1
                elif char in "])}":
                    bracket_level -= 1
                if char == "," and bracket_level == 0:
                    parts.append("".join(curr).strip())
                    curr = []
                else:
                    curr.append(char)
            if curr:
                parts.append("".join(curr).strip())
            return parts

        def parse_value(value_str):
            # Dict-like pattern: key: value, key: value, ...
            if (
                "," in value_str
                and ":" in value_str
                and not value_str.startswith("[")
                and not value_str.startswith("{")
            ):
                items = smart_split(value_str)
                result = {}
                for item in items:
                    if ":" in item:
                        k, v = item.split(":", 1)
                        v_parsed = parse_to_type(v.strip())
                        result[k.strip()] = v_parsed
                    else:
                        result[item] = None
                return result
            # Otherwise, try to parse as list/dict/etc.
            return parse_to_type(value_str)

        for line in spoiler_text:
            line = str(line)
            if len(line) == 0:
                continue

            if line.startswith("Archipelago Version"):
                parse_mode = "Seed Info"
            if (
                line.startswith("Player ")
                and working_player != line.strip().split(":", 1)[1].strip()
            ):
                if any(
                    line.startswith(broken)
                    for broken in ["Player Sacrifice Limit", "Player Summon Limit"]
                ):
                    continue  # for now, TODO handle game options starting with "Player"
                parse_mode = "Players"

                working_player = line.strip().split(":", 1)[1].strip()
                logger.info(f"Parsing settings for player {working_player}")
            if not solo_mode and re.match(r"^Players:\s*1\s*$", line.strip()):
                # One-player spoiler: no "Player N: name" blocks, and Locations / Spheres
                # lines are written "Location: Item" without the (player)/(receiver) parts.
                solo_mode = True
                if len(self.game.players) == 1:
                    working_player = next(iter(self.game.players))
                parse_mode = "Players"
                continue
            if line == "Locations:":
                parse_mode = "Locations"
                logger.info("Parsing multiworld locations")
                continue
            if line == "Starting Items:":
                parse_mode = "Starting Items"
                logger.info("Parsing starting items")
                continue
            if line in [
                "Entrances:",
                "Medallions:",
                "Fairy Fountain Bottle Fill:",
                "Shops:",
                "Level Layout",
                "Animal Friends",
                "MIAB Locations:",
                "Charm Notches:",
            ]:
                parse_mode = None
            if any(
                line.startswith(category)
                for category in [
                    "Dungeon Entrances",
                    "Spicy Mycena Waffles map",
                    "Pokémon locations",
                ]
            ):
                parse_mode = None
                continue
            if line.startswith("Spoiler and info for [Jigsaw]"):
                parse_mode = "Jigsaw Info"
                working_player_num = 0
                try:
                    working_player_num = int(line.rsplit(" ", 1)[-1].strip()) - 1
                    working_player = self.game.players[
                        list(self.game.players.keys())[working_player_num]
                    ].name
                    logger.info(f"Parsing Jigsaw settings for player {working_player}")
                except (ValueError, IndexError):
                    logger.error(f"Error parsing Jigsaw player number from line: {line}")
                    working_player = None
                continue
            if match := regex_patterns["pokemon_locations"].match(line):
                parse_mode = "Pokemon Locations"
                working_player = match.group(1)
                self.game.players[working_player].settings["Wild Pokemon Locations"] = {}
                logger.info(f"Parsing Pokemon locations for player {working_player}")
            if line.strip() == "Playthrough:":
                parse_mode = "Spheres"
                self.game.spheres = {}
            if line.strip() == "Unreachable Progression Items:":
                parse_mode = None  # we don't need to parse this information for item tracking, and it can be complex to do so accurately
                continue

            match parse_mode:
                case "Seed Info":
                    if line.startswith("Celeste (Open World) APWorld"):
                        continue  # don't need to record apworld version information
                    if line.startswith("Archipelago"):
                        self.game.version_generator = line.split(" ")[2]
                        self.game.seed = parse_to_type(line.split(" ")[-1])
                        logger.info(f"Parsing seed {self.game.seed}")
                        logger.info(
                            f"Generated on Archipelago version {self.game.version_generator}"
                        )
                        if self.sqlcon:
                            with self.sqlcon.cursor() as cursor:
                                self.game.pushdb(cursor, "archipelago.ap_all_rooms", "seed", self.game.seed)
                                self.game.pushdb(
                                    cursor,
                                    "archipelago.ap_all_rooms",
                                    "version",
                                    self.game.version_generator,
                                )
                                self.sqlcon.commit()
                    else:
                        try:
                            current_key, value = line.strip().split(":", 1)
                            if "," in value.lstrip():
                                # Parse as a list
                                self.game.world_settings[current_key.strip()] = [
                                    parse_to_type(v.strip())
                                    for v in value.lstrip().split(",")
                                ]
                            else:
                                self.game.world_settings[current_key.strip()] = parse_to_type(
                                    value.lstrip()
                                )
                        except ValueError as e:
                            logger.error("Error parsing line:")
                            logger.error(line)
                            logger.error(f"Error: {e}")
                            continue

                case "Players":
                    try:
                        key, value_str = parse_line(line)
                        if key.startswith("Player "):
                            # Extract the player ID from Player header
                            if is_int(key.split(" ", 1)[1]):
                                self.game.players[working_player].id = int(key.split(" ", 1)[1])
                                continue
                        if (
                            key
                            in [
                                "Excluded Locations",
                                "Local Items",
                                "Non-Local Items",
                                "Priority Locations",
                                "Start Hints",
                                "Start Location Hints",
                            ]
                            and len(value_str) == 0
                        ):
                            self.game.players[working_player].settings[key] = list()
                            continue
                        if (
                            key
                            in [
                                "Item Links",
                                "Plando Items",
                                "Start Inventory",
                                "Start Inventory from Pool",
                            ]
                            and len(value_str) == 0
                        ):
                            self.game.players[working_player].settings[key] = dict()
                            continue
                        self.game.players[working_player].settings[key] = parse_value(value_str)
                        if (
                            type(self.game.players[working_player].settings[key]) == str
                            and "," in self.game.players[working_player].settings[key]
                        ):
                            # Comma-separated string (no brackets), parse as list
                            self.game.players[working_player].settings[key] = smart_split(
                                self.game.players[working_player].settings[key]
                            )

                        # Mycena Settings
                        if key == "Required eggs" and self.game.players[working_player].game == "SMW: Spicy Mycena World":
                            value = value.split(" ")
                            self.game.players[working_player].settings["Yoshi Egg Count"] = value[-1]

                    except ValueError as e:
                        logger.error(f"Error parsing line:")
                        logger.error(line)
                        logger.error(f"Error: {e}")
                        continue
                case "Locations":
                    match = regex_patterns["location"].match(line) or (
                        solo_mode and regex_patterns["solo_location"].match(line)
                    )
                    if match:
                        groups = match.groups()
                        if len(groups) == 4:
                            item_location, sender, item, receiver = groups
                        else:  # solo: "Location: Item" - the sole player is both sides
                            item_location, item = groups[0].strip(), groups[1].strip()
                            sender = receiver = working_player
                        item_location = item_location.lstrip()
                        ItemObject = self.game.get_or_create_item(
                            self.game.players[sender],
                            self.game.players[receiver],
                            item,
                            item_location,
                            received_timestamp=self.start_time,
                        )

                        if item_location == item and sender == receiver:
                            continue  # Most likely an event, can be skipped
                        if ItemObject.location.is_checkable is False:
                            # If the item is not checkable, we don't need to store it
                            # But we can't delete it just yet until the checkable database is more complete
                            # TODO uncomment this when this is safer to do
                            # del ItemObject
                            # continue
                            pass
                        else:
                            if self.game.players[sender].name == sender:
                                self.game.players[sender].add_spoiler(ItemObject)
                            if self.game.players[receiver].name == receiver:
                                self.game.players[receiver].add_spoiler(ItemObject)

                        ItemObject.location.db_add_location()

                        if sender not in self.game.spoiler_log:
                            self.game.spoiler_log.update({sender: {}})
                        self.game.spoiler_log[sender].update({item_location: ItemObject})
                case "Starting Items":
                    match = regex_patterns["starting_item"].match(line)
                    if match:
                        item, receiver = match.groups()
                    elif solo_mode and working_player:
                        # solo spoilers list bare item names
                        item, receiver = line.strip(), working_player
                    else:
                        continue
                    ItemObj = self.game.get_or_create_item(
                        "Archipelago",
                        self.game.players[receiver],
                        item,
                        "Starting Items",
                        received_timestamp=self.start_time,
                    )
                    self.game.players[receiver].inventory.append(ItemObj)
                    self.game.add_to_sphere(ItemObj, 0, self.game.players[receiver])
                case "Jigsaw Info":
                    try:
                        key, value_str = parse_line(line)
                        self.game.players[working_player].settings[key] = parse_to_type(
                            value_str
                        )
                    except ValueError as e:
                        if line.startswith("Spoiler and info for [Jigsaw]"):
                            # Not a problem, just the header
                            continue
                        else:
                            logger.error(f"Error parsing Jigsaw line: {line}")
                            raise e
                case "Pokemon Locations":
                    # Some Pkmn games list the locations of wild Pokemon in the spoiler log
                    if match := regex_patterns["location"].match(line):
                        try:
                            key, value_str = parse_line(line)
                            self.game.players[working_player].settings["Wild Pokemon Locations"][
                                key
                            ] = parse_to_type(value_str)
                        except ValueError as e:
                            logger.error(f"Error parsing Pokemon location line: {line}")
                            logger.error(f"Error: {e}")
                            continue
                case "Spheres":
                    # Sphere indicator line: `0: {`
                    if match := re.match(r"^(\d+): \{$", line):
                        previous_sphere = current_sphere
                        if previous_sphere is not None:
                            logger.info(f"Parsed sphere {previous_sphere} with {sphere_item_count} items")

                        sphere_item_count: int = 0
                        current_sphere = int(match.group(1))
                        logger.info(f"Parsing sphere {current_sphere}")
                        self.game.spheres[current_sphere] = []
                        continue
                    elif line == "}" or line == "Playthrough:":
                        continue # end of sphere/junk messages
                    # Sphere 0 is the starting inventory
                    elif match := (
                        regex_patterns["location"].match(line)
                        or (solo_mode and regex_patterns["solo_location"].match(line))
                    ):
                        groups = match.groups()
                        if len(groups) == 4:
                            item_location, sender, item, receiver = groups
                        else:  # solo: "Location: Item"
                            item_location, item = groups[0].strip(), groups[1].strip()
                            sender = receiver = working_player
                        item_location = item_location.lstrip()
                        s_player = self.game.get_player(sender)
                        r_player = self.game.get_player(receiver)
                        if s_player is None or r_player is None:
                            logger.warning(
                                f"Skipping sphere {current_sphere} line with unknown player: {line}"
                            )
                            continue
                        item = self.game.get_or_create_item(s_player,r_player,item,item_location,get_only=True)
                        if item is not None:
                            sphere_item_count += 1
                            self.game.add_to_sphere(item, current_sphere, s_player)
                        else:
                            logger.warning(f"Failed to find item for sphere {current_sphere}: {item} from {sender} to {receiver} at {item_location}")
                    elif match := regex_patterns["starting_item"].match(line):
                        item_name, receiver = match.groups()
                        r_player = self.game.get_player(receiver)
                        item = self.game.get_or_create_item(
                            "Archipelago", r_player, item_name, "Starting Items", get_only=True
                        )
                        if item is not None and r_player is not None:
                            sphere_item_count += 1
                            self.game.add_to_sphere(item, current_sphere, r_player)
                        else:
                            # (the old message here named sender/item_location - locals of the
                            # branch above - so a miss raised UnboundLocalError)
                            logger.warning(
                                f"Failed to find starting item for sphere {current_sphere}: "
                                f"{item_name} for {receiver!r}"
                            )
                    else:
                        logger.warning(f"Unrecognized line in sphere {current_sphere}: {line}")
                        continue

                case _:
                    continue

        # Handle odd settings (cast to bool, etc)
        for player in self.game.players.values():
            for setting, value in player.settings.items():
                if type(value) != str:
                    continue
                try:
                    if value.lower() in ["yes", "on"]:
                        player.settings[setting] = True
                    elif value.lower() in ["no", "off"]:
                        player.settings[setting] = False
                    else:
                        pass
                except ValueError:
                    pass

        # Some game-specific handling
        for player in self.game.players.values():
            if player.game == "gzDoom":
                try:
                    # Fix Win Conditions dict breaking
                    original = player.settings["Win conditions"]
                    winsettings = {"nrof-maps": None, "specific-maps": None}
                    logger.info(f"Attempting to parse GZDoom win conditions: {original}")
                    player.settings["Win conditions"] = {}

                    # match something like 'nrof-maps: 175'
                    option_regex = re.compile(r"^ ?(.+?): (.+)$")

                    for option in original.split(","):
                        logger.info(f"Option: '{option}'")

                        if match := option_regex.match(option):
                            key, val = match.groups()
                            player.settings["Win conditions"][key] = val

                    player.settings["Win conditions"] = winsettings
                except ValueError as err:
                    pass
                try:
                    # Determine the real Included Levels list by Level Access items
                    levelaccess_mapname_match = re.compile(r"Level Access \((.+?)\)")
                    # if player.settings['Win conditions'].get('specific-maps', False):
                    #     goal_patterns = list(player.settings['Win conditions']['specific-maps'])
                    #
                    #     included_working_list = []
                    #     goal_working_list = []
                    #
                    #     for location in player.locations.keys():
                    #         map_name = None
                    #         if not location.startswith("Level Access ("): continue
                    #
                    #         if match := levelaccess_mapname_match.match(str(location)):
                    #             map_name = match.group(1)
                    #             included_working_list.add(map_name)
                    #
                    #             # If the map matches any of the goal patterns, add it to the goal list
                    #             for pattern in goal_patterns:
                    #                 if fnmatch.fnmatch(map_name, pattern):
                    #                     goal_working_list.add(map_name)
                    #
                    #     # Remove duplicates and update Included Levels
                    #     complete_level_list = included_working_list
                    #     logger.info(f"Expanded gzDoom Included Levels for {player.name}: {complete_level_list}")
                    #     logger.info(f"Expanded gzDoom Goal Levels for {player.name}: {goal_working_list}")
                    #     player.settings["Included levels"] = complete_level_list
                    #     player.stats.set_stat("all_levels", complete_level_list)
                    #     player.stats.set_stat("goal_levels", goal_working_list)
                    #     player.settings['Win conditions']['specific-maps'] = goal_working_list
                except KeyError as err:
                    logger.error(err, exc_info=True)
            if player.game == "SMW: Spicy Mycena Waffles" and not len(player.slot_data):
                try:
                    total_egg_requirement = int(player.settings["Yoshi Egg Count"] + len([l for l in player.spoilers["locations"] if l.name.endswith("(Hidden Egg)")]))
                    logger.info(f"Player {player.name}'s Golden Egg Requirement calculated as {total_egg_requirement}")
                except Exception as err:
                    logger.error(f"Failed to calculate true Golden Egg Requirement for {player.name}: {str(err)}", err)

        # One call per slot now that its spoiler and settings are loaded - the home for per-seed setup
        # that is not a per-send decision (target values from slot_data, requirements derived from
        # spoiler locations, name tables, layout priming). Handlers keep results in ctx.state().
        for player in self.game.players.values():
            if not isinstance(player, Player) or not player.settings:
                continue
            if get_handler_fuzzy(player.game) is None:
                continue
            dispatch(
                player.game,
                "on_slot_loaded",
                self._handler_context_for(None, player=player),
                default=None,
            )

        # checks the websocket reported before the spoiler log was parsed
        for _ws_name in list(self.ws_checked):
            self._apply_ws_checked(_ws_name)

        logger.info("Done parsing the spoiler log")

    def process_new_log_lines(self, new_lines, skip_msg: bool = False, line_offset: int = 0):
        """Process a slice of the room's log buffer.

        `line_offset` is the position of `new_lines[0]` in the full buffer, so a handler can key on the
        absolute line number (the same counter `archipelago.ap_all_rooms.last_line` stores).
        """

        # Regular expressions for different log message types
        regex_patterns = {
            "sent_items": re.compile(
                r"\[(.*?)]: \(Team #\d\) (\L<players>) sent (.*?(?= to)) to (\L<players>) \((.+)\)$",
                players=self.game.players.keys(),
            ),
            "item_hints": re.compile(
                r"\[(.*?)]: Notice \(Team #\d\): \[Hint]: (\L<players>)\'s (.*) is at (.*) in (\L<players>)\'s World(?: at (?P<entrance>(.+)))?\. \((?P<hint_status>(.+))\)$",
                players=self.game.players.keys(),
            ),
            "goals": re.compile(
                r"\[(.*?)\]: Notice \(all\): (.*?) \(Team #\d\) has completed their goal\.$"
            ),
            "releases": re.compile(
                r"\[(.*?)\]: Notice \(all\): (.*?) \(Team #\d\) has released all remaining items from their world\.$"
            ),
            "collects": re.compile(
                r"\[(.*?)\]: Notice \(all\): (.*?) \(Team #\d\) has collected their items from other worlds\.$"
            ),
            "messages": re.compile(r"\[(.*?)\]: Notice \(all\): (.*?): (.+)$"),
            "room_shutdown": re.compile(r"\[(.*?)\]: Shutting down due to inactivity.$"),
            "room_spinup": re.compile(r"\[(.*?)\]: Hosting game at (.+?)$"),
            "joins": re.compile(
                r"\[(.*?)\]: Notice \(all\): (.*?) \(Team #\d\) (playing|viewing|tracking) (.+?) has joined. Client\(([0-9\.]+)\), (?P<tags>.+)\.$"
            ),
            "parts": re.compile(
                r"\[(.*?)\]: Notice \(all\): (.*?) \(Team #\d\) has left the game\. Client\(([0-9\.]+)\), (?P<tags>.+)\.$"
            ),
        }

        def live_classification(item, item_index=None, timestamp=None):
            response = item.classification
            setting = item.receiver.settings

            # A game handler may resolve any class the database cannot answer: rows stored as NULL and
            # rows stored as `conditional progression` (progression only under some options). The inline
            # rules below remain the fallback for games that have not migrated yet.
            if response is None or response == "conditional progression":
                ctx = None
                proposal = None
                if get_handler_fuzzy(item.game) is not None:
                    ctx = self._handler_context_for(item, timestamp, item_index, player=item.receiver)
                    proposal = dispatch(
                        item.game, "resolve_classification", ctx, item, response, default=None
                    )
                    if proposal is None and response == "conditional progression":
                        # Deprecated pre-v2.1 hook name, still honoured.
                        proposal = dispatch(
                            item.game,
                            "resolve_conditional_progression",
                            ctx,
                            item,
                            default=None,
                        )
                if proposal is not None:
                    response = proposal.classification

            if response == "conditional progression":
                # Progression in certain settings, otherwise useful/filler
                # if item.game == "gzDoom":
                #     # Weapons : extra copies can be filler
                #     if isinstance(item, Item) and player.get_item_count(item.name) > 1:
                #         response = "filler"
                # Silksong's conditional items are resolved by its own handler now: the tables and the
                # world's conditions live in cmds/ap_scripts/game_handlers/silksong.py.
                # After checking everything, if not re-classified, it's probably progression
                if response == "conditional progression":
                    response = "progression"

            # Persist the outcome for every path, not just the conditional one: a handler that resolved a
            # NULL or conditional row replaced `response`, and the write used to sit inside the guard above.
            if response is not None:
                item.classification = response
            return item

        for line_no, line in enumerate(new_lines, start=line_offset):
            line_start_time = time.time_ns()  # for performance logging
            if match := regex_patterns["sent_items"].match(line):
                timestamp, sender, item, receiver, item_location = match.groups()

                timestamp = self.parse_to_datetime(timestamp)

                # Mark item as collected
                try:
                    Item = self.game.get_or_create_item(
                        self.game.players[sender],
                        self.game.players[receiver],
                        item,
                        item_location,
                        received_timestamp=timestamp,
                    )
                    if Item.found:
                        continue  # log attempted to reprocess an item already found
                    self.game.players[sender].collect_item(Item)
                    self.game.spoiler_log[sender].update({item_location: Item})

                    # If it was hinted, update the player's hint table
                    for hintitem in self.game.players[receiver].hints["receiving"]:
                        if item_location == hintitem.location:
                            del hintitem
                            Item.hinted = True
                            break
                    for hintitem in self.game.players[sender].hints["sending"]:
                        if item_location == hintitem.location:
                            del hintitem
                            Item.hinted = True
                            break

                except KeyError as e:
                    logger.error(
                        f"""Sent Item Object Creation error. Parsed item name: '{item}', Receiver: '{receiver}', Location: '{item_location}', Error: '{str(e)}'""",
                        e,
                        exc_info=True,
                    )
                    logger.error(f"Line being parsed: {line}")

                # Update location totals
                Item.location.db_add_location(True)
                self.game.players[sender].update_locations(self.game)
                self.game.update_locations()

                # Live-Classify if the item is Conditional Progression
                Item = live_classification(Item, line_no, timestamp)

                icon: str = None
                item_with_icon = lambda item, icon: f"{icon} {item}" if bool(icon) else item

                match Item.classification:
                    case "progression":
                        icon = "<:progression:1424290927735869461>"
                    case "trap":
                        icon = "<:trapitem:1450760161286295734>"
                    case "filler":
                        icon = "<:filler:1461179676365164729>"
                    case "currency":
                        icon = "<:coin:1469865094665207879>"
                    case None:
                        icon = "<:unclassified:1450498207032283357>"
                    case _:
                        pass

                if not skip_msg:
                    logger.info(
                        f"{sender}: ({str(self.game.players[sender].collected_locations)}/{str(self.game.players[sender].total_locations)}/{str(round(self.game.players[sender].collection_percentage, 2))}%) {item_location} -> {receiver}'s {item} ({Item.classification})"
                    )

                # By vote of spotzone: if it's filler, don't post it.
                # 2026-01-15 amendment: specific locations might be important (goal-bearing). Game
                # handlers decide that now - Spyro 3 Skill Points (spyro3.py), Simon Tatham's
                # (simon_tathams.py) and Here Comes Niko! friends (here_comes_niko.py) are the first
                # migrations. One context is built for the whole send: the post decision below and the
                # announcements at the end of this branch both use it.
                send_game = getattr(Item.location, "game", None) or getattr(Item, "game", None)
                handler_ctx = None
                send_event = None
                if get_handler_fuzzy(send_game) is not None:
                    handler_ctx = self._handler_context_for(Item, timestamp, line_no)
                    send_event = SendEvent(
                        ctx=handler_ctx,
                        sender=sender,
                        receiver=receiver,
                        item=Item,
                        location=Item.location,
                        classification=Item.classification,
                        is_filler=Item.is_filler(),
                        is_currency=Item.is_currency(),
                        skip_msg=skip_msg,
                        in_release=sender in self.release_buffer,
                        in_collect=receiver in self.collect_buffer,
                    )
                handler_decision = dispatch(
                    send_game, "should_post_item_send", handler_ctx, send_event, default=None
                )
                if handler_decision is not None:
                    if not handler_decision.post:
                        continue
                    logger.debug(
                        f"Handler claimed a {Item.classification} send "
                        f"({handler_decision.reason}): {item_location}"
                    )
                # original rule
                elif Item.is_filler() or Item.is_currency():
                    continue

                # If this is part of a release, send it there instead
                if (
                    sender in self.release_buffer
                    and not skip_msg
                    and (timestamp - self.release_buffer[sender]["timestamp"] <= RELEASE_DELTA)
                ):
                    self.release_buffer[sender]["items"][receiver].append(Item)
                    logger.debug(f"Adding {item} for {receiver} to release buffer.")
                elif (  # Or if it is part of a collect
                    receiver in self.collect_buffer
                    and not skip_msg
                    and (timestamp - self.collect_buffer[receiver]["timestamp"] <= RELEASE_DELTA)
                ):
                    self.collect_buffer[receiver]["items"][sender].append(Item)
                    logger.debug(f"{Item.location.name} was collected by {receiver}.")
                else:
                    # Update item name based on settings for special items
                    location = item_location
                    if bool(self.game.players[receiver].settings):
                        try:
                            item = handle_item_tracking(self.game, self.game.players[receiver], Item)
                            location = handle_location_tracking(
                                self.game, self.game.players[sender], Item
                            )
                        except KeyError as e:
                            logger.error(
                                f"Couldn't do tracking for item {item} or location {location}:",
                                e,
                                exc_info=True,
                            )

                    # Update the message appropriately
                    if Item.classification == "trap":
                        trap_messages: list[str] = []

                        def random_nontrap_item(player: Player) -> str:
                            """Get the name of a random non-trap item from the player's spoiler log.
                            Useful for extra flavor in trap messages."""

                            non_trap_items: list[str] = [
                                it.name
                                for it in self.game.item_instance_cache.values()
                                if it.classification not in ["trap", "currency", "filler"]
                                and it.receiver == player
                                and it.found is False
                            ]

                            if len(non_trap_items) == 0:
                                return "a mysterious item"
                            return str(random.choice(non_trap_items))

                        def trapmsg_substvars(
                            string: str, sender: str, receiver: str, trap: str
                        )  -> str:
                            string = string.replace("$s", sender)
                            string = string.replace("$r", receiver)

                            # Full trap name
                            string = string.replace("$t", trap)
                            # Trap name without the 'Trap' suffix, if it had one
                            string = string.replace("$T", trap.replace(" Trap", ""))

                            # Some random non-trap item from the receiver's spoiler log
                            # Jokes!
                            string = string.replace(
                                "$i", random_nontrap_item(self.game.players[receiver])
                            )

                            return string

                        if sender == receiver:
                            trap_messages = [
                                "**$s** needed more challenge, and collected **their own $t**",
                                "**$s** thought it was $i, but it was I, **$t**!",
                                "**$s** is a FOOL! (collected a **$t**)",
                                "**$s** was **$T'd!**",
                                "A **$t** destroyed **$s's** world (and everything inside)",
                                "**$s** tested out **their own $t**. It works!",
                                "Let **$s** appreciate you the subtle strategy of taking this **$t**",
                                "**$s**? Is... is that the **$t**...?",
                                "**$s** is here for a **$T** time, not a long time",
                            ]
                        else:
                            trap_messages = [
                                "$s slapped **$r** around a bit with **a large $t**",
                                "**$r**: Congratulations On Your **$t**! Love, $s",
                                "$s, did **$r** *really* deserve that **$t**?",
                                "$s definitely *did not* send **$r** a **$t**",
                                "**$r**, is this a good time for a **$t** from $s?",
                                "**$r** received a demo of what it's like to get a **$t** from $s",
                                "$s destroyed **$r's** world (and everything inside) with a **$t**",
                                "**$r**: Do you have $i? Because $s has **$t**",
                                "$s offered **$r** a **$t** they have no chance of avoiding",
                                "$s innovates **$r's** game - look how our new **$t** changes the experience",
                            ]

                        message = random.choice(trap_messages)
                        message = (
                            self.dim_if_goaled(receiver)
                            + trapmsg_substvars(
                                message, sender, receiver, item_with_icon(item, icon)
                            )
                            + f" ({location})"
                        )
                        if not skip_msg:
                            self.message_buffer.append(message.replace("_", r"\_"))
                    else:
                        if sender == receiver:
                            message = f"**{sender}** found **their own {
                                'hinted '
                                if bool(self.game.spoiler_log[sender][item_location].hinted)
                                else ''
                            }{item_with_icon(item, icon)}** ({location})"
                        elif bool(self.game.spoiler_log[sender][item_location].hinted):
                            message = f"{self.dim_if_goaled(receiver)}{sender} found **{receiver}'s hinted {item_with_icon(item, icon)}** ({location})"
                        else:
                            message = f"{self.dim_if_goaled(receiver)}{sender} sent **{item_with_icon(item, icon)}** to **{receiver}** ({location})"
                        if not skip_msg:
                            self.message_buffer.append(message.replace("_", r"\_"))

                    # Last thing this send does: let handlers announce something now that the item has
                    # landed - area access, level completion, or (the motivating example) a hinted item
                    # becoming checkable. Announcements render in the log channel only; they are not
                    # dispatched through the chat handler. Dedupe state lives in each handler's own
                    # namespace, so a replayed prefix after a crash does not repeat one.
                    if handler_ctx is not None and send_event is not None:
                        for announcement in dispatch_announcements(
                            send_game, handler_ctx, send_event
                        ):
                            logger.info(f"[ANNOUNCE:{announcement.kind}] {announcement.text}")
                            if not skip_msg:
                                self.message_buffer.append(announcement.text)

                    # Handle completion milestones
                    # if game.players[sender].collection_percentage == 100 and game.players[sender].is_finished() is False:
                    #     message = f"**That was their last check! They're probably just waiting to finish now...**"
                    #     message_buffer.append(message)
                    # ^ this is the kind of thing that belongs in a handler's on_item_send now.

            elif match := regex_patterns["item_hints"].match(line):
                timestamp = match.groups()[0]
                receiver = match.groups()[1]
                item = match.groups()[2]
                item_location = match.groups()[3]
                sender = match.groups()[4]
                if match.group("entrance"):
                    entrance = match.group("entrance")
                else:
                    entrance = None
                if match.group("hint_status"):
                    hint_status = match.group("hint_status")

                if hint_status == "found":
                    continue

                Item = self.game.get_or_create_item(
                    self.game.players[sender],
                    self.game.players[receiver],
                    item,
                    item_location,
                    entrance=entrance,
                )
                if item_location not in self.game.spoiler_log[sender]:
                    self.game.spoiler_log[sender][item_location] = Item
                else:
                    Item = self.game.spoiler_log[sender].get(item_location)

                # Store the hint in the player's hints dictionary
                self.game.players[sender].add_hint("sending", Item)
                self.game.players[receiver].add_hint("receiving", Item)
                self.game.spoiler_log[sender][item_location].hint()

                if Item.is_filler() or Item.is_currency():
                    continue

                # A game handler may suppress this hint (see cmds/ap_scripts/game_handlers/): a hint
                # fires the moment an item appears in a shop or a pack, usually right before the player
                # buys it. The Balatro exclusion below is the first case of that rule - migrating it to
                # balatro.py would retire it from here.
                if dispatch(
                    getattr(Item.location, "game", None) or getattr(Item, "game", None),
                    "should_skip_hint",
                    self._handler_context_for(Item, timestamp, line_no),
                    Item,
                    default=None,
                ):
                    continue
                # Balatro shop items are hinted as soon as they appear and are usually bought right away, so skip their hints
                if Item.location.game == "Balatro" and any(
                    [
                        Item.location.name.startswith(shop)
                        for shop in ["Shop Item", "Consumable Item"]
                    ]
                ):
                    continue

                item_location = handle_location_tracking(
                    self.game, self.game.players[sender], Item, True
                )

                message = Item.to_hint_text()

                requirements_text = join_words(
                    format_requirements(
                        Item.location.requirements, getattr(Item.location, "costs", None)
                    )
                )
                if requirements_text:
                    message += f"\n> -# This will require {requirements_text} to obtain."
                if bool(Item.location.description):
                    message += f"\n> -# {Item.location.description}"

                if (
                    not skip_msg
                    and self.game.players[receiver].is_finished() is False
                    and not Item.found
                ):
                    self.message_buffer.append(message)
                    logger.info(
                        f"[HINT] {sender}: {item_location} -> {receiver}'s {item} ({Item.classification})"
                    )

            elif match := regex_patterns["goals"].match(line):
                timestamp, sender = match.groups()
                if sender not in self.game.players:
                    self.game.players[sender] = {"goaled": True}
                was_goaled = bool(getattr(self.game.players[sender], "goaled", False))
                self.game.players[sender].goaled = True
                self.game.players[sender].finished_percentage = self.game.players[
                    sender
                ].collection_percentage

                message = f"**{sender} has finished!** That's {len([p for p in self.game.players.values() if p.is_goaled()])}/{len(self.game.players)} goaled! ({len([p for p in self.game.players.values() if p.is_finished()])}/{len(self.game.players)} including releases)"
                if (
                    self.game.players[sender].collected_locations
                    == self.game.players[sender].total_locations
                ):
                    message += (
                        f"\n**Wow!** {sender} 100%ed their game before finishing, too!"
                    )
                if not skip_msg and not was_goaled:
                    logger.info(f"{sender} has finished their game.")
                    self.message_buffer.append(message)
            elif match := regex_patterns["releases"].match(line):
                timestamp, sender = match.groups()
                was_released = bool(getattr(self.game.players[sender], "released", False))
                self.game.players[sender].released = True
                if not skip_msg and not was_released:
                    logging.info(f"{sender} has released their remaining items.")
                    self.release_buffer[sender] = {
                        "timestamp": self.parse_to_datetime(timestamp),
                        "items": defaultdict(list),
                    }
            elif match := regex_patterns["collects"].match(line):
                timestamp, receiver = match.groups()
                was_collected = bool(getattr(self.game.players[receiver], "collected", False))
                self.game.players[receiver].collected = True
                if not skip_msg and not was_collected:
                    logging.info(f"{receiver} has collected their remaining items.")
                    self.collect_buffer[receiver] = {
                        "timestamp": self.parse_to_datetime(timestamp),
                        "items": defaultdict(list),
                    }
            elif match := regex_patterns["room_shutdown"].match(line):
                self.game.running = False
                if not skip_msg:
                    logger.info("Room has spun down due to inactivity.")
            elif match := regex_patterns["room_spinup"].match(line):
                timestamp, address = match.groups()
                self.game.running = True
                if not skip_msg:
                    logger.info(f"Room has spun up at {address}.")
                if address != self.seed_address:
                    if self.seed_address is None:
                        seed_address_was = None
                    else:
                        seed_address_was = self.seed_address
                    self.seed_address = address
                    self.save_state(seed_address=address)
                    logger.info(f"Seed URI has changed: {address}")
                    if not skip_msg:
                        with self.sqlcon.cursor() as cursor:
                            self.game.pushdb(
                                cursor,
                                "archipelago.ap_all_rooms",
                                "port",
                                self.seed_address.split(":")[1],
                            )
                            self.sqlcon.commit()
                        if seed_address_was is not None:
                            message = f"**The seed address has changed.** Use this updated address: `{address}`"
                            self.send_meta("Archipelago", message)
                            self.message_buffer.append(message)
                if self.start_time is None:
                    self.start_time = self.parse_to_datetime(timestamp)
                    if self.start_time is None:
                        logger.error(
                            f"Failed to parse start time from timestamp: {timestamp}"
                        )
                    logger.info(f"Start time set to {self.start_time} (epoch)")
                    if self.start_time is not None:
                        self.save_state(start_time=self.start_time.isoformat())

                    # Update "Starting Items" timestamps
                    for player in self.game.players.values():
                        for item in player.inventory:
                            if (
                                item.location.name == "Starting Items"
                                and item.location.player == "Archipelago"
                            ):
                                item.received_timestamp = self.start_time
            elif match := regex_patterns["messages"].match(line):
                timestamp, sender, message = match.groups()
                if self.msg_webhooks:
                    if message.startswith("!"):
                        continue  # don't send commands
                    else:
                        chat_key = (sender, message)
                        now = time.time()
                        if now - self._chat_seen.get(chat_key, 0) < 300:
                            continue  # already sent via the websocket just now
                        self._chat_seen[chat_key] = now
                        if not skip_msg and sender in self.game.players:
                            logger.info(f"[CHAT] {sender}: {message}")
                            self.send_chat(sender, message)

            elif match := regex_patterns["joins"].match(line):
                timestamp, player, verb, playergame, client_version, tags = match.groups()

                timestamp = self.parse_to_datetime(timestamp)

                try:
                    tags = ast.literal_eval(tags)
                except (json.JSONDecodeError, ValueError, SyntaxError):
                    logger.error(f"Failed to parse player tags. {player}: {tags!r}")
                if verb == "playing":
                    # only the real client owns the tag list / the online flag: our own
                    # Tracker websocket joins (and other observers) must not touch either
                    if isinstance(tags, list):
                        self.game.players[player].tags = tags
                    if not skip_msg:
                        logger.info(f"{player} ({playergame}) is online.")
                        self.game.players[player].set_online(True, timestamp)
                elif verb == "tracking" or (isinstance(tags, list) and "Tracker" in tags):
                    if not skip_msg:
                        logger.info(f"{player} is checking what is in logic.")

            elif match := regex_patterns["parts"].match(line):
                timestamp, player, version, tags = match.groups()

                timestamp = self.parse_to_datetime(timestamp)

                try:
                    tag_list = ast.literal_eval(tags)
                except (json.JSONDecodeError, ValueError, SyntaxError):
                    tag_list = []
                if isinstance(tag_list, list) and any(
                    t in tag_list for t in ("Tracker", "TextOnly", "HintGame")
                ):
                    # an observer connection left; the player's real client may still be up
                    logger.debug(f"{player} observer ({tag_list}) left - online flag left alone")
                else:
                    if not skip_msg:
                        logger.info(f"{player} is offline.")
                    self.game.players[player].set_online(False, timestamp)

            else:
                # Unmatched lines
                logger.debug(f"Unparsed line: {line}")

            line_end_time = time.time_ns()

            # If the line processing took more than 5 ms, log it

            if line_end_time - line_start_time > 5_000_000:
                logger.debug(
                    f"Processing line took {(line_end_time - line_start_time) / 1_000_000} ms: {line}"
                )

    def log_to_file(self, message):

        os.makedirs("logs", exist_ok=True)  # Ensure logs directory exists
        with open(f"logs/{self.room_id}.md", "a", encoding="UTF-8") as log_file:
            log_file.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} - {message}\n")

    def send_chat(self, sender, message):
        if self._emit("chat", message, sender):
            return
        payload = {"username": sender, "content": message}

        for webhook in self.msg_webhooks:
            if webhook is None or webhook == "":
                continue
            try:
                if "discord.com" not in webhook:
                    payload["content"] = re.sub(r"<:\S+:\d+>", "", payload["content"])
                if "/slack" in webhook:
                    payload["text"] = payload["content"]
                    del payload["content"]
                response = requests.post(webhook, json=payload, timeout=5)
                response.raise_for_status()
                # log_to_file(message)  # Log the message to a file
            except requests.RequestException as e:
                logging.error(f"Error sending chat message to webhook: {e}")

    def send_log(self, message):
        if self._emit("log", message):
            return
        payload = {"content": message}

        for webhook in self.webhook_urls:
            if webhook is None or webhook == "":
                continue
            try:
                if "/slack" in webhook:
                    payload["text"] = payload["content"]
                    payload["text"] = payload["text"].replace("<:progression:1424290927735869461>", ":archipelago_progression:")
                    payload["text"] = payload["text"].replace("<:trapitem:1450760161286295734>", ":archipelago_trap:")
                    payload["text"] = payload["text"].replace("<:filler:1461179676365164729>", ":archipelago_filler:")
                    payload["text"] = payload["text"].replace("<:coin:1469865094665207879>", ":coin:")
                    payload["text"] = payload["text"].replace("<:unclassified:1450498207032283357>", ":archipelago_unclassified:")
                    del payload["content"]
                elif "discord.com" not in webhook:
                    payload["content"] = re.sub(r"<:\S+:\d+>", "", payload["content"])
                response = requests.post(webhook, json=payload, timeout=5)
                response.raise_for_status()
                # log_to_file(message)  # Log the message to a file
            except requests.RequestException as e:
                logging.error(f"Error sending log message to webhook: {e}")

    def send_meta(self, sender, message):
        if self._emit("meta", message, sender):
            return
        if not self.meta_webhook:
            return
        payload = {"username": sender, "content": message}

        try:
            response = requests.post(self.meta_webhook[0], json=payload, timeout=5)
            response.raise_for_status()
            # log_to_file(message)  # Log the message to a file
        except requests.RequestException as e:
            logging.error(f"Error sending meta message to webhook: {e}")

    def send_release_messages(self):

        for sender, data in self.release_buffer.copy().items():
            if len(data) == 0:
                continue
            if time.time() - data["timestamp"].timestamp() > 1:
                message = f"**{sender}** has released their remaining items."
                initial_msg = message
                running_message = message
                for receiver, items in data["items"].items():
                    if self.game.players[receiver].is_finished():
                        continue
                    item_counts = defaultdict(int)
                    for item in items:
                        if item.is_filler():
                            continue
                        item_counts[item.name] += 1
                    item_list = ", ".join(
                        [
                            f"{item} (x{count})" if count > 1 else item
                            for item, count in item_counts.items()
                        ]
                    )
                    # A receiver whose whole share was filler/currency has nothing to list;
                    # an empty "receives:" line is noise, so skip that receiver entirely.
                    if not item_counts:
                        continue
                    running_message += (
                        f"\n{self.dim_if_goaled(receiver)}**{receiver}** receives: {item_list}"
                    )
                    if len(running_message) > MAX_MSG_LENGTH:
                        self.send_log(message)
                        message = running_message.replace(message, "")
                        time.sleep(1)
                    else:
                        message = running_message
                if message == initial_msg:
                    # Nothing summarisable went to a player who still needs it (all filler, or
                    # every receiver already finished). Drop the entry: it used to `return`
                    # here, which abandoned the whole buffer - one empty release then blocked
                    # every later release summary for the rest of the seed.
                    del self.release_buffer[sender]
                    continue
                else:
                    self.send_log(message)
                    logger.info(f"{sender} release sent.")
                del self.release_buffer[sender]

    def send_collection_messages(self):

        for receiver, data in self.collect_buffer.copy().items():
            if len(data) == 0:
                continue
            if time.time() - data["timestamp"].timestamp() > 1:
                message = f"**{receiver}** has collected their items from the multiworld."
                initial_msg = message
                running_message = message
                for sender, items in data["items"].items():
                    if self.game.players[sender].is_finished():
                        continue
                    loc_list = ", ".join([i.location.name for i in items])
                    running_message += f"\n{self.dim_if_goaled(sender)}**{sender}**, {len(items)} locations collected: {loc_list}"
                    if len(running_message) > MAX_MSG_LENGTH:
                        self.send_log(message)
                        message = running_message.replace(message, "")
                        time.sleep(1)
                    else:
                        message = running_message
                if message == initial_msg:
                    # Same deadlock as send_release_messages(): drop the entry instead of
                    # abandoning every sender still queued behind it.
                    del self.collect_buffer[receiver]
                    continue
                else:
                    self.send_log(message)
                    logger.info(f"{receiver} collection sent.")
                del self.collect_buffer[receiver]

    def fetch_log(self, url):
        try:
            cookies = {"session": self.session_cookie}
            response = requests.get(url, cookies=cookies, timeout=15)
            response.raise_for_status()
            return response.text.splitlines()
        except requests.RequestException as e:
            logger.error(f"Error fetching log file: {e}")
            return False

    def handle_milestone_message(self, message):
        self.message_buffer.append(message)

    def handle_sphere_message(self, message):
        self.message_buffer.append(message)

    def _flush_message_buffer(self) -> bool:
        """Post message_buffer to the log webhook (joined; chunked on MAX_MSG_LENGTH).

        Returns True when the buffer was sent and cleared, False when the send failed.
        The buffer is snapshotted and cleared under the process lock: the log poll thread and
        the websocket flush thread both call this, and without the lock both could send the
        same buffered message twice (seen once on a solo TUNIC run).
        """
        if not self.message_buffer:
            return True
        with self._ws_process_lock:
            if not self.message_buffer:
                return True
            messages = list(self.message_buffer)
            self.message_buffer.clear()
        all_messages = "\n".join(messages)
        try:
            if len(all_messages) > MAX_MSG_LENGTH:
                logger.warning(
                    f"Message buffer exceeded {MAX_MSG_LENGTH} characters, splitting into chunks."
                )
                chunks = []
                current_chunk = ""
                for msg in messages:
                    if (
                        len(current_chunk)
                        + len(msg)
                        + (1 if current_chunk else 0)
                        > MAX_MSG_LENGTH
                    ):
                        if current_chunk:
                            chunks.append(current_chunk)
                        current_chunk = msg
                    else:
                        if current_chunk:
                            current_chunk += "\n" + msg
                        else:
                            current_chunk = msg
                if current_chunk:
                    chunks.append(current_chunk)
                for i, chunk in enumerate(chunks):
                    self.send_log(chunk)
                    logger.debug(f"sent chunk {i + 1}/{len(chunks)} ({len(chunk)} chars) to webhook")
                    if i < len(chunks) - 1:
                        time.sleep(2)
            else:
                self.send_log(all_messages)
                logger.debug(
                    f"sent {len(messages)} messages ({len(all_messages)} chars) to webhook"
                )
        except requests.RequestException:
            with self._ws_process_lock:
                self.message_buffer[:0] = messages  # put them back at the front for a retry
            return False
        return True

    def _flush_release_collect_buffers(self) -> None:
        """Send release / collect summaries whose RELEASE_DELTA window has passed."""
        if len(self.release_buffer) > 0:
            if any(
                datetime.now(ZoneInfo("UTC")).astimezone() - self.release_buffer[sender]["timestamp"] > RELEASE_DELTA
                for sender in self.release_buffer.keys()
            ):
                logger.info("Release buffer period has already passed, sending.")
                self.send_release_messages()

        if len(self.collect_buffer) > 0:
            if any(
                datetime.now(ZoneInfo("UTC")).astimezone() - self.collect_buffer[sender]["timestamp"] > RELEASE_DELTA
                for sender in self.collect_buffer.keys()
            ):
                logger.info("Collect buffer period has already passed, sending.")
                self.send_collection_messages()

    # ------------------------------------------------------------------ websocket -> log lines

    def _ws_line(self, text: str) -> str:
        """A room-log-shaped line: "[<utc timestamp>]: <text>" (like the log page)."""
        ts = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return f"[{ts}]: {text}"

    def _ws_item_send_line(self, pkt: dict) -> Optional[str]:
        """Rebuild the room's "sent" log line for an ItemSend PrintJSON packet."""
        item_info = pkt.get("item") or {}
        sender = self._ws_players.get(item_info.get("player"))
        receiver = self._ws_players.get(pkt.get("receiving"))
        if not sender or not receiver:
            return None
        s_player = self.game.players.get(sender)
        r_player = self.game.players.get(receiver)
        iname = self.resolve_item_id(getattr(r_player, "game", None), item_info.get("item"))
        lname = self.resolve_location_id(getattr(s_player, "game", None), item_info.get("location"))
        if not iname or not lname:
            logger.debug(
                f"Websocket ItemSend ids could not be resolved (item {item_info.get('item')}, "
                f"location {item_info.get('location')}) - leaving it to the log poll"
            )
            return None
        team = (self._ws_team or 0) + 1
        return self._ws_line(f"(Team #{team}) {sender} sent {iname} to {receiver} ({lname})")

    def _process_ws_lines(self, lines: list[str]) -> None:
        """Feed lines derived from websocket packets through the normal log parser."""
        if not lines:
            return
        with self._ws_process_lock:
            self.process_new_log_lines(lines)
            self._flush_message_buffer()

    def _ws_flush_loop(self) -> None:
        """Timer for item-send batching and release/collect summary flushes."""
        while not self._stop.wait(0.5):
            self._ws_tick()
        self._ws_tick(final=True)

    def _ws_tick(self, final: bool = False) -> None:
        lines: Optional[list[str]] = None
        with self._ws_line_lock:
            if self._ws_item_lines:
                due = (
                    final
                    or bool(self.release_buffer)
                    or bool(self.collect_buffer)
                    or (self._ws_item_since is not None
                        and time.time() - self._ws_item_since >= WS_ITEM_BATCH_INTERVAL)
                )
                if due:
                    lines = list(self._ws_item_lines)
                    self._ws_item_lines.clear()
                    self._ws_item_since = None
        if lines:
            self._process_ws_lines(lines)
        with self._ws_process_lock:
            self._flush_release_collect_buffers()

    def watch_log(self, url, interval):

        last_line = 0

        self.game.fetch_room_api()
        self.game.fetch_static_tracker()
        self.game.fetch_slot_data()

        if self.seed_url:
            logger.info("Processing spoiler log.")
            self.game.has_spoiler = True
            self.process_spoiler_log(self.seed_url)
            for player in self.game.players.values():
                # We're going to 'collapse' player spheres here:
                # If any player has *no* items in a sphere, delete that sphere
                # That way we can still have accurate sphere counts and milestones without
                # worrying about players having different sphere distributions
                player.collapse_spheres()

        if pathlib.Path(f".cache/{self.room_id}").exists():
            for player in self.game.players.values():
                if pathlib.Path(f".cache/{self.room_id}/{player.name}.json").exists():
                    logger.info(f"Restoring uploaded data for {player.name}...")
                    with open(f".cache/{self.room_id}/{player.name}.json") as file:
                        player.upload_data = json.loads(file.read())

        previous_lines = self.fetch_log(url)

        if not previous_lines:
            # Sleep and try again until we get something (or the session is stopped)
            while not previous_lines and not self._stop.is_set():
                self._stop.wait(15)
                previous_lines = self.fetch_log(url)
            if not previous_lines:
                return

        logger.info("Parsing existing log lines before we start watching it...")

        # Get the last line number we processed: the local state file first (works
        # without a DB row / DB connection), then the database, whichever is further on.
        disk_state = self.load_state()
        try:
            last_line = max(last_line, int(disk_state.get("last_line") or 0))
        except (TypeError, ValueError):
            pass
        if self.seed_address is None:
            self.seed_address = disk_state.get("seed_address")
        if self.start_time is None and disk_state.get("start_time"):
            try:
                self.start_time = datetime.fromisoformat(disk_state["start_time"])
            except ValueError:
                pass
        if not DEBUG and self.sqlcon:
            with self.sqlcon.cursor() as cursor:
                try:
                    last_line = max(last_line, int(self.game.pulldb(cursor, "archipelago.ap_all_rooms", "last_line")))
                except TypeError:
                    # Last Line probably hasn't been set yet; this room is new
                    pass
        logger.info(f"Resuming from log line {last_line} (state file: {self.state_path})")

        self.process_new_log_lines(previous_lines[:last_line], True, line_offset=0)  # Read for hints etc

        if pathlib.Path(f".cache/{self.room_id}").exists() and pathlib.Path(f".cache/{self.room_id}/spoiled_items.json").exists():
            with open(f".cache/{self.room_id}/spoiled_items.json", "r") as file:
                        for line in file:
                            # Parse "PlayerName`ItemName`LocationName" into a dict with keys "player", "item", and "location"
                            try:
                                receiver, item, sender, location = line.strip().split("`")
                                self.game.spoiler_log[sender][location].spoiled = True
                            except ValueError:
                                logger.error(f"Failed to parse spoiled item line: {line.strip()}")
        self.release_buffer = {}
        self.collect_buffer = {}
        logger.info(f"Initial log lines: {len(previous_lines[:last_line])}")
        logger.info(
            f"Log lines queued up for processing: {len(previous_lines[last_line:])}"
        )
        for p in self.game.players.values():
            p.update_locations(self.game)
            p.on_item_collected(None)
        self.game.update_locations()
        logger.info(f"Total Checks: {self.game.total_locations}")
        logger.info(f"Checks Collected: {self.game.collected_locations}")
        logger.info(f"Completion Percentage: {round(self.game.collection_percentage, 2)}%")
        logger.info(f"Total Players: {len(self.game.players)}")
        logger.info(f"Seed Address: {self.seed_address}")
        logger.info(f"Logging messages to {len(self.webhook_urls)} webhook(s).")
        logger.info(f"Logging chats to {len(self.msg_webhooks)} webhook(s).")

        if not DEBUG:
            with self.sqlcon.cursor() as cursor:
                try:
                    self.game.pushdb(
                        cursor, "archipelago.ap_all_rooms", "port", self.seed_address.split(":")[1]
                    )
                    self.sqlcon.commit()
                except AttributeError:
                    # Seed Address not processed/set yet
                    pass

        self.message_buffer.clear()  # Clear buffer in case we have any old messages

        # classification_thread = threading.Thread(target=save_classifications)
        # classification_thread.start()

        logger.info("Ready!")
        if self.serve_http:
            self.start_http()

        tracker_sleep_count = 10

        ### Main Loop
        while not self._stop.is_set():
            if tracker_sleep_count >= 10 and self.game.running is False:
                self.game.fetch_tracker()
                tracker_sleep_count = 0
            if self._stop.wait(interval):
                break
            current_lines = self.fetch_log(url)
            if current_lines is False:
                # if fetch fails we don't want it to sync back '0' and then re-read the entire log file
                pass
            elif len(current_lines) > last_line:
                new_lines = current_lines[last_line:]
                if len(new_lines) > 0:
                    # same lock as the websocket path: both threads run process_new_log_lines
                    # and must not look at Item.found at the same time
                    with self._ws_process_lock:
                        self.process_new_log_lines(new_lines, line_offset=last_line)
                    tracker_sleep_count += 1
                if self.message_buffer and self._flush_message_buffer():
                    # sync last_line if the messages went out
                    if len(current_lines) > last_line:
                        last_line = len(current_lines)
                        self.save_state(last_line=last_line)
                        if self.sqlcon:
                            with self.sqlcon.cursor() as cursor:
                                self.game.pushdb(
                                    cursor,
                                    "archipelago.ap_all_rooms",
                                    "last_line",
                                    len(current_lines),
                                )
                                self.sqlcon.commit()

            with self._ws_process_lock:
                self._flush_release_collect_buffers()

            if (
                len(self.message_buffer) == 0
                and bool(current_lines)
                and len(current_lines) > last_line
            ):
                # If we have no messages to send but the log has updated, sync last_line anyway
                last_line = len(current_lines)
                self.save_state(last_line=last_line)

            # Check if all players have finished
            if (
                all(p.is_finished() for p in self.game.players.values())
                and len(self.message_buffer) == 0
                and len(self.release_buffer) == 0
                and len(self.collect_buffer) == 0
            ):
                logger.info(
                    "All players have finished and are offline, and there's no more messages in the buffers to process. We're done here."
                )

                # Some maintenance items before we exit
                for p in self.game.players.values():
                    if p.released is True:
                        # Any locations not 'checked' by this point should be marked as uncheckable
                        logger.debug(
                            f"{p.name} ({p.game}) released, marking remaining unchecked locations as uncheckable."
                        )
                        for loc in p.spoilers["locations"].values():
                            location = loc.location
                            if location.found is False and location.is_checkable is None:
                                logger.info(
                                    f"Marking {p.game}: {location.name} as uncheckable."
                                )
                                location.db_add_location(is_check=False)

                # We're done
                logger.info("All done. Keeping the API open until stopped. Goodnight!")
                while not self._stop.wait(600):
                    pass
                break
            logger.debug(f"Message buffer has {len(self.message_buffer)} messages queued.")

    def process_releases(self):
        logger.info("Watching for releases.")

        while not self._stop.wait(10):
            while len(self.release_buffer) > 0 and not self._stop.wait(self.interval):
                with self._ws_process_lock:
                    self.send_release_messages()

    def process_collects(self):
        logger.info("Watching for collects.")

        while not self._stop.wait(10):
            while len(self.collect_buffer) > 0 and not self._stop.wait(self.interval):
                with self._ws_process_lock:
                    self.send_collection_messages()

    def safe_globals(self):
        # Only show non-private, non-callable session attributes
        return {
            k: repr(v)
            for k, v in vars(self).items()
            if not k.startswith("__")
            and not callable(v)
            and k not in ("outbox", "sink")
        }

    def inspect(self):
        """Plain-text dump of the session's attributes (debug)."""
        import pprint

        return pprint.pformat(self.safe_globals())

    def get_game(self):
        """The full game state (the same shape /inspectgame has always returned)."""
        return self.game.to_dict()

    def spoil_item(self, player_name: str, item: str):
        """Reveal the location of a specific item in a player's spoiler log.
        Marks the item as 'spoiled'."""
        player = self.game.get_player(player_name)
        if player is None:
            return {"error": f"Player '{player_name}' not found"}, 404

        for item_location, item_obj in self.game.spoiler_log[player_name].items():
            if item_obj.name == item:
                item_obj.spoiled = True

                if not pathlib.Path(f".cache/{self.room_id}").exists():
                    pathlib.Path(f".cache/{self.room_id}").mkdir(parents=True, exist_ok=True)
                with open(f".cache/{self.room_id}/spoiled_items.json", "a") as file:
                    file.write(f"{player_name}`{item}`{item_obj.location.player}`{item_location}\n")

                return {
                    "player": player_name,
                    "item": item,
                    "location": item_location,
                    "hint_text": item_obj.to_hint_text(),
                }, 200

        return {"error": f"Item '{item}' not found in {player_name}'s spoiler log"}, 404

    def refresh_classifications(self, game_name: Optional[str] = None, item_name: Optional[str] = None):
        """Re-read classifications from the DB (optionally narrowed to a game/item).

        Was the /refreshclassifications route; the bot can now call this directly.
        """
        try:
            processed, updated = self.game.refresh_classifications(
                game=game_name, item_name=item_name
            )
            msg = f"Refreshed classifications. Processed={processed}, Updated={updated}."
            if game_name:
                msg = f"Refreshed classifications for game='{game_name}'{f", item='{item_name}'" if item_name else ''}. Processed={processed}, Updated={updated}."
            return msg, 200
        except Exception as e:
            logger.exception(f"Failed to refresh classifications: {e}")
            return f"Error refreshing classifications: {e}", 500

    def upload_data(self, slotname: str, data: Any = None):
        """Store tracked progress pushed by a player's client (e.g. Universal Tracker)."""
        logger.debug(f"Available players: {list(self.game.players.keys())}")
        logger.debug(f"Player names: {[p.name for p in self.game.players.values()]}")

        player = self.game.get_player(slotname)

        if player is None:
            logger.error(f"Couldn't find player '{slotname}' to upload data to")
            logger.error(f"Available: {[p.name for p in self.game.players.values()]}")
            return {"error": f"Player {slotname} not found"}, 404

        try:
            if not isinstance(data, dict):
                return {"error": "Invalid JSON format, expected a dictionary"}, 400

            player.upload_data = data

            if not pathlib.Path(f".cache/{self.room_id}").exists():
                pathlib.Path(f".cache/{self.room_id}").mkdir(parents=True, exist_ok=True)
            with open(f".cache/{self.room_id}/{player.name}.json", "w") as file:
                file.write(json.dumps(data))

            return {"message": f"Data uploaded successfully for player {slotname}"}, 200
        except Exception as e:
            logger.error(f"Error uploading data for player {slotname}: {e}")
            return {"error": str(e)}, 500

    def get_progress(self):
        """Get overall multiworld progress for all players."""
        try:
            progress_data = {
                "total_percentage": self.game.collection_percentage,
                "collected_locations": self.game.collected_locations,
                "total_locations": self.game.total_locations,
                "progress_bar": create_progress_bar(self.game.collection_percentage),
                "players": {}
            }

            for player_name, player in self.game.players.items():
                progress_data["players"][player_name] = {
                    "game": player.game,
                    "percentage": player.collection_percentage,
                    "collected_locations": player.collected_locations,
                    "total_locations": player.total_locations,
                    "progress_bar": create_progress_bar(player.collection_percentage),
                    "is_finished": player.is_finished(),
                    "goaled": player.goaled,
                    "released": player.released,
                    "collected": player.collected
                }

            return progress_data, 200
        except Exception as e:
            logger.error(f"Error getting progress: {e}")
            return {"error": str(e)}, 500

    def get_player_progress(self, player_name: str):
        """Get progress for a specific player."""
        try:
            player = self.game.get_player(player_name)

            if player is None:
                return {"error": f"Player '{player_name}' not found"}, 404

            progress_data = {
                "player_name": player.name,
                "game": player.game,
                "percentage": player.collection_percentage,
                "collected_locations": player.collected_locations,
                "total_locations": player.total_locations,
                "progress_bar": create_progress_bar(player.collection_percentage),
                "is_finished": player.is_finished(),
                "goaled": player.goaled,
                "released": player.released,
                "collected": player.collected
            }

            return progress_data, 200
        except Exception as e:
            logger.error(f"Error getting progress for player {player_name}: {e}")
            return {"error": str(e)}, 500

    def get_state(self):
        """Compact room state: progress, spheres, hints, goal flags.

        No spoiler data and no inventories - the full detail stays on /inspectgame.
        This is what a poller (or the bot) should read when it only needs to know how
        far along each slot is and what has been hinted.
        """
        game = self.game
        return {
            "room_id": game.room_id,
            "seed": game.seed,
            "running": game.running,
            "websocket": self.ws.status() if self.ws is not None else None,
            "id_maps": {
                g: {"items": len(m.get("items") or {}), "locations": len(m.get("locations") or {})}
                for g, m in (self.id_maps or {}).items()
            },
            "ws_checked": {n: len(ids) for n, ids in (self.ws_checked or {}).items()},
            "start_timestamp": game.start_timestamp,
            "version_generator": game.version_generator,
            "version_server": game.version_server,
            "world_settings": game.world_settings,
            "current_sphere": game.current_sphere,
            "collected_locations": game.collected_locations,
            "total_locations": game.total_locations,
            "collection_percentage": game.collection_percentage,
            "spheres": {
                str(k): len(v) for k, v in (game.spheres or {}).items()
            },
            "players": {
                name: {
                    "game": p.game,
                    "id": p.id,
                    "collection_percentage": p.collection_percentage,
                    "collected_locations": p.collected_locations,
                    "total_locations": p.total_locations,
                    "finished_percentage": p.finished_percentage,
                    "goaled": p.goaled,
                    "released": p.released,
                    "collected": p.collected,
                    "online": p.online,
                    "last_online": p.last_online.timestamp() if p.last_online else None,
                    "current_sphere": p.current_sphere,
                    "hints": {
                        "sending": [i.to_dict() for i in p.hints.get("sending", [])],
                        "receiving": [i.to_dict() for i in p.hints.get("receiving", [])],
                    },
                    "stats": p.stats.to_dict(),
                }
                for name, p in game.players.items()
            },
        }

    def start_http(self):
        """Start the aiohttp API in its own thread (no-op if already running)."""
        if self.http is None:
            self.http = ItemLogApi(
                self,
                token=self.api_token,
                cors_origin=self.api_cors_origin,
            )
        port = self.http.start_in_thread()
        self.api_port = port
        self.save_state(flask_port=port)
        # The DB column and the bot's existing code call this flask_port; keep the name.
        if self.sqlcon and not getattr(self, "_port_pushed", False):
            try:
                with self.sqlcon.cursor() as cursor:
                    self.game.pushdb(cursor, "archipelago.ap_all_rooms", "flask_port", port)
                    self.sqlcon.commit()
                self._port_pushed = True
            except Exception:
                logger.exception("Could not store the API port in ap_all_rooms")
        return port

    def _handler_context_for(self,
        item: Any, timestamp: Any = None, item_index: Any = None, player: Any = None
    ) -> HandlerContext:
        """Build the HandlerContext for one event (protocol v2 game handlers).

        `player` selects whose settings the context carries: the location's owner on the send path (the
        slot that owns the check, e.g. where "Completion Goal" lives for a Niko friend check), or
        `item.receiver` for classification, which is keyed on the item's own game and the receiver's
        options - matching what live_classification() has always read.

        `item_index` is the line's absolute position in the room's log buffer (the counter
        `archipelago.ap_all_rooms.last_line` stores), passed down from process_new_log_lines so a handler's
        dedupe_key survives a replayed prefix.
        """
        location = getattr(item, "location", None)
        owner = player if player is not None else getattr(location, "player", None)
        to_epoch = getattr(timestamp, "timestamp", None)
        if callable(to_epoch):
            ts: Optional[float] = float(to_epoch())
        elif isinstance(timestamp, (int, float)):
            ts = float(timestamp)
        else:
            ts = None
        return HandlerContext(
            game=getattr(owner, "game", None)
            or getattr(location, "game", None)
            or getattr(item, "game", None)
            or "",
            player=owner,
            itemlog=self.game,
            slot=getattr(owner, "id", None),
            player_name=getattr(owner, "name", None),
            seed_name=self.seed_address,
            timestamp=ts,
            item_index=item_index,
            settings=getattr(owner, "settings", None) or {},
        )


# --- pure helpers (unchanged from ap_itemlog.py) ---

def is_int(s) -> bool:
    try:
        int(s)
        return True
    except ValueError:
        return False


def join_words(words: list):
    if not words:
        return ""
    if not isinstance(words, list):
        logger.error(...)
        return str(words)
    if len(words) > 2:
        return "%s, and %s" % (", ".join(words[:-1]), words[-1])
    if len(words) == 2:
        return " and ".join(words)
    return str(words[0])


def create_progress_bar(percentage: float, width: int = 20) -> str:
    """Create a text-based progress bar representation.

    Args:
        percentage: Progress as a percentage (0-100)
        width: Width of the progress bar in characters

    Returns:
        A string representation of the progress bar
    """
    filled = int((percentage / 100) * width)
    bar = "█" * filled + "░" * (width - filled)
    return f"[{bar}] {percentage:.1f}%"



def main() -> int:
    """Standalone entry point (what ``python ap_itemlog.py`` does)."""
    session = ItemLogSession.from_env()
    session.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
