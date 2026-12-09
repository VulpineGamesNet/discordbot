"""Rotating in-game announcements, the same mechanism on every server.

Replaces the per-pack KubeJS ``announcer.js`` scripts (and gives RLCraft, which
has no KubeJS, the same rotation). Configured in ``[announcements]``:

- every server shows the entries meant for it (``servers``, empty = all), in
  config order, one per interval;
- slots are counted from the Unix epoch, so 60 minutes lands on every UTC hour
  at :00 and 120 on even UTC hours. Which entry a slot shows follows from the
  slot number, so a bot restart neither shifts the schedule nor starts the
  rotation over;
- the slot the bot starts in is skipped (it may already have been announced
  before the restart), exactly like the KubeJS scripts did;
- with ``only_when_players_online`` an empty or offline server is skipped,
  judged from the player count the bridge's stats poll already keeps, so no
  extra RCON is sent;
- messages go out as vanilla ``tellraw @a`` over the bridge's RCON, which
  honours the shutdown pause flag like every other command the bot sends.

Every slot is logged per server - sent, skipped and why, or not delivered - so
the rotation can be checked from the bot log without anyone in game. tellraw
itself never reaches the server log.
"""

import json
import logging
import time
from typing import Optional

from discord.ext import commands, tasks

from config import Announcement, AnnouncementPart

logger = logging.getLogger("discord_mc_bot.announcer")

# RLCraft's 1.12.2 RCON reads one packet of at most 1460 bytes; stay clear of it.
MAX_COMMAND_BYTES = 1400


def render_part(part: AnnouncementPart, legacy: bool) -> dict:
    """One tellraw component. ``legacy`` writes the hover text as ``value``,
    the only form 1.12.2 reads; newer servers get ``contents``."""
    comp: dict = {"text": part.text}
    if part.color:
        comp["color"] = part.color
    for flag in ("bold", "italic", "underlined"):
        if getattr(part, flag):
            comp[flag] = True
    hover = part.hover
    if part.command:
        comp["clickEvent"] = {"action": "run_command", "value": part.command}
        hover = hover or f"Click to run {part.command}"
    elif part.url:
        comp["clickEvent"] = {"action": "open_url", "value": part.url}
        hover = hover or "Click to open the link"
    if hover:
        comp["hoverEvent"] = {"action": "show_text", ("value" if legacy else "contents"): hover}
    return comp


def tellraw_command(message: Announcement, legacy: bool) -> str:
    """``tellraw @a [...]``. The leading "" keeps the first part's style from
    being inherited by the rest. Not ASCII-escaped, like the chat relay."""
    parts = [""] + [render_part(p, legacy) for p in message.parts]
    return "tellraw @a " + json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


class ServerRotation:
    """One server's share of the rotation."""

    def __init__(self, bridge, messages: list[Announcement], interval_minutes: int):
        self.bridge = bridge
        self.messages = messages
        self.interval_ms = interval_minutes * 60 * 1000
        self.interval_minutes = interval_minutes
        self.last_slot: Optional[int] = None

    def slot(self, now_ms: int) -> int:
        return now_ms // self.interval_ms

    def message_for(self, slot: int) -> Announcement:
        return self.messages[slot % len(self.messages)]


class Announcer(commands.Cog):
    """Background loop, no commands."""

    TICK_SECONDS = 10  # how late after :00 a message can be

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.cfg = bot.config.announcements
        self.rotations: list[ServerRotation] = []

    def build_rotations(self) -> None:
        """One rotation per bridge that takes part. Called at load, once the
        bridges exist."""
        self.rotations = []
        for bridge in self.bot.bridges.values():
            server = bridge.config
            name = server.minecraft.server_name
            if not server.announce:
                logger.info("%s: announcements off (announce = false)", name)
                continue
            legacy = server.minecraft.bridge == "vanilla"
            messages = []
            for msg in self.cfg.messages:
                if msg.servers and name not in msg.servers:
                    continue
                size = len(tellraw_command(msg, legacy).encode("utf-8"))
                if size > MAX_COMMAND_BYTES:
                    logger.error(
                        "%s: announcement '%s' left out - %d bytes, over the %d-byte RCON limit",
                        name, msg.id, size, MAX_COMMAND_BYTES,
                    )
                    continue
                messages.append(msg)
            if not messages:
                logger.warning("%s: no announcements apply - nothing to rotate", name)
                continue
            interval = server.announce_interval_minutes or self.cfg.interval_minutes
            self.rotations.append(ServerRotation(bridge, messages, interval))
            logger.info(
                "%s: announcing every %d min: %s",
                name, interval, ", ".join(m.id for m in messages),
            )

    async def cog_load(self) -> None:
        self.build_rotations()
        self.loop.change_interval(seconds=self.TICK_SECONDS)
        self.loop.start()

    async def cog_unload(self) -> None:
        self.loop.cancel()

    @tasks.loop(seconds=10)
    async def loop(self) -> None:
        await self.tick(int(time.time() * 1000))

    @loop.before_loop
    async def _before_loop(self) -> None:
        await self.bot.wait_until_ready()

    @loop.error
    async def _loop_error(self, error: BaseException) -> None:
        logger.error("Announcer loop died: %s - restarting it", error)
        self.loop.restart()

    async def tick(self, now_ms: int) -> None:
        for rotation in self.rotations:
            try:
                await self.tick_server(rotation, now_ms)
            except Exception:
                rotation.bridge.log.exception("Announcement failed")

    async def tick_server(self, rotation: ServerRotation, now_ms: int) -> None:
        slot = rotation.slot(now_ms)
        if slot == rotation.last_slot:
            return
        first = rotation.last_slot is None
        rotation.last_slot = slot
        if first:
            # Started mid-slot: this one may already have gone out before the restart.
            return

        bridge = rotation.bridge
        message = rotation.message_for(slot)
        index = slot % len(rotation.messages) + 1
        where = f"slot {index}/{len(rotation.messages)}"
        players = (bridge.last_stats or {}).get("playerCount", 0) if bridge.server_online else 0

        if self.cfg.only_when_players_online:
            if not bridge.server_online:
                bridge.log.info("Announcement '%s' (%s) skipped: server offline", message.id, where)
                return
            if players <= 0:
                bridge.log.info("Announcement '%s' (%s) skipped: no players online", message.id, where)
                return

        legacy = bridge.config.minecraft.bridge == "vanilla"
        result = await bridge.send_rcon_command(tellraw_command(message, legacy))
        if result is None:
            bridge.log.warning(
                "Announcement '%s' (%s) not delivered: RCON paused or not answering",
                message.id, where,
            )
            return
        bridge.log.info(
            "Announcement '%s' (%s) sent to %d player(s)", message.id, where, players
        )
