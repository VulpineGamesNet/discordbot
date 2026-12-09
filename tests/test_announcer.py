"""Tests for the rotating in-game announcements."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from announcer import MAX_COMMAND_BYTES, Announcer, tellraw_command
from config import (
    Announcement,
    AnnouncementPart,
    AnnouncementsConfig,
    BotConfig,
    load_config,
)
from tests.test_bot import make_server_config

HOUR_MS = 3_600_000
# 2026-12-09 00:00:00 UTC, a whole number of hours (and of 2-hour slots).
MIDNIGHT_MS = 1_796_774_400_000


def msg(msg_id, servers=None, text=None):
    return Announcement(
        id=msg_id,
        parts=[
            AnnouncementPart(text=f"[{msg_id}] ", color="gold", bold=True),
            AnnouncementPart(text=text or "hello", color="white"),
            AnnouncementPart(text=f"/{msg_id}", color="aqua", bold=True, command=f"/{msg_id}"),
        ],
        servers=servers or [],
    )


def make_bridge(name, channel_id, vanilla=False, players=1, online=True, announce=True, interval=None):
    server = make_server_config(name, channel_id=channel_id)
    server.announce = announce
    server.announce_interval_minutes = interval
    if vanilla:
        server.minecraft.bridge = "vanilla"
    bridge = MagicMock()
    bridge.config = server
    bridge.server_online = online
    bridge.last_stats = {"playerCount": players}
    bridge.send_rcon_command = AsyncMock(return_value="")
    bridge.log = MagicMock()
    return bridge


def make_cog(bridges, messages, interval=60, only_when_players_online=True):
    bot = MagicMock()
    bot.config = BotConfig(
        token="t",
        servers=[b.config for b in bridges],
        announcements=AnnouncementsConfig(
            messages=messages,
            interval_minutes=interval,
            only_when_players_online=only_when_players_online,
        ),
    )
    bot.bridges = {b.config.discord.channel_id: b for b in bridges}
    cog = Announcer(bot)
    cog.build_rotations()
    return cog


def sent(bridge):
    """Message ids sent to a bridge, in order."""
    out = []
    for call in bridge.send_rcon_command.await_args_list:
        command = call.args[0]
        assert command.startswith("tellraw @a ")
        parts = json.loads(command[len("tellraw @a "):])
        out.append(parts[1]["text"].strip("[] "))
    return out


async def run(cog, start_ms, end_ms, step_ms=10_000):
    """Tick the cog every step_ms from start_ms through end_ms."""
    t = start_ms
    while t <= end_ms:
        await cog.tick(t)
        t += step_ms


class TestRender:
    def test_modern_hover_uses_contents(self):
        cmd = tellraw_command(msg("vote"), legacy=False)
        parts = json.loads(cmd[len("tellraw @a "):])
        assert parts[0] == ""
        assert parts[1] == {"text": "[vote] ", "color": "gold", "bold": True}
        assert parts[3]["clickEvent"] == {"action": "run_command", "value": "/vote"}
        assert parts[3]["hoverEvent"] == {"action": "show_text", "contents": "Click to run /vote"}

    def test_legacy_hover_uses_value(self):
        cmd = tellraw_command(msg("vote"), legacy=True)
        parts = json.loads(cmd[len("tellraw @a "):])
        assert parts[3]["hoverEvent"] == {"action": "show_text", "value": "Click to run /vote"}

    def test_url_part_and_explicit_hover(self):
        m = Announcement(
            id="d",
            parts=[AnnouncementPart(text="discord.gg/x", url="https://discord.gg/x", hover="Join us")],
        )
        parts = json.loads(tellraw_command(m, legacy=False)[len("tellraw @a "):])
        assert parts[1]["clickEvent"] == {"action": "open_url", "value": "https://discord.gg/x"}
        assert parts[1]["hoverEvent"]["contents"] == "Join us"

    def test_plain_part_has_no_events_or_false_flags(self):
        m = Announcement(id="p", parts=[AnnouncementPart(text="hi")])
        parts = json.loads(tellraw_command(m, legacy=False)[len("tellraw @a "):])
        assert parts[1] == {"text": "hi"}

    def test_unicode_not_escaped(self):
        m = Announcement(id="u", parts=[AnnouncementPart(text="Привіт")])
        assert "Привіт" in tellraw_command(m, legacy=True)


class TestRotation:
    async def test_first_slot_after_start_is_skipped(self):
        b = make_bridge("A", 1)
        cog = make_cog([b], [msg("vote"), msg("economy")])
        await cog.tick(MIDNIGHT_MS + 30 * 60_000)  # bot starts at 00:30
        await cog.tick(MIDNIGHT_MS + 59 * 60_000)
        assert sent(b) == []

    async def test_hourly_on_the_hour_in_order_and_wraps(self):
        b = make_bridge("A", 1)
        cog = make_cog([b], [msg("vote"), msg("economy"), msg("discord"), msg("rules")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 5 * HOUR_MS + 59 * 60_000)  # 23:59 -> 05:59
        # 00:00 is slot 0 mod 4 -> vote, then on around the list and back.
        assert sent(b) == ["vote", "economy", "discord", "rules", "vote", "economy"]

    async def test_same_slot_never_sent_twice(self):
        b = make_bridge("A", 1)
        cog = make_cog([b], [msg("vote")])
        await cog.tick(MIDNIGHT_MS - 1)
        for s in range(0, 600, 10):
            await cog.tick(MIDNIGHT_MS + s * 1000)
        assert sent(b) == ["vote"]

    async def test_restart_keeps_the_rotation_position(self):
        messages = [msg("vote"), msg("economy"), msg("discord"), msg("rules")]
        b = make_bridge("A", 1)
        cog = make_cog([b], messages)
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 2 * HOUR_MS + 60_000)  # 00, 01, 02
        # "Restart": a fresh cog, started mid-hour at 02:30.
        b2 = make_bridge("A", 1)
        cog2 = make_cog([b2], messages)
        await run(cog2, MIDNIGHT_MS + 2 * HOUR_MS + 30 * 60_000, MIDNIGHT_MS + 3 * HOUR_MS + 30 * 60_000)
        assert sent(b) == ["vote", "economy", "discord"]
        assert sent(b2) == ["rules"]  # 03:00, not back to vote

    async def test_per_server_message_lists(self):
        atm = make_bridge("Vulpine ATM10", 1)
        dc = make_bridge("Vulpine DC", 2)
        messages = [
            msg("vote"),
            msg("archive", servers=["Vulpine ATM10"]),
            msg("rules"),
        ]
        cog = make_cog([atm, dc], messages)
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 2 * HOUR_MS + 60_000)
        assert sent(atm) == ["vote", "archive", "rules"]
        assert sent(dc) == ["vote", "rules", "vote"]

    async def test_per_server_interval_override(self):
        fast = make_bridge("A", 1)
        slow = make_bridge("B", 2, interval=120)
        cog = make_cog([fast, slow], [msg("vote"), msg("rules")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 4 * HOUR_MS + 60_000)  # 00..04
        assert len(sent(fast)) == 5
        assert sent(slow) == ["vote", "rules", "vote"]  # 00, 02, 04

    async def test_announce_false_is_left_out(self):
        on = make_bridge("A", 1)
        off = make_bridge("B", 2, announce=False)
        cog = make_cog([on, off], [msg("vote")])
        assert [r.bridge for r in cog.rotations] == [on]
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        off.send_rcon_command.assert_not_awaited()

    async def test_vanilla_bridge_gets_legacy_hover(self):
        rl = make_bridge("Vulpine RLCraft", 3, vanilla=True)
        cog = make_cog([rl], [msg("vote")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        command = rl.send_rcon_command.await_args.args[0]
        assert '"value":"Click to run /vote"' in command
        assert '"contents"' not in command


class TestSkipping:
    async def test_no_players_skips_and_logs(self):
        b = make_bridge("A", 1, players=0)
        cog = make_cog([b], [msg("vote")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        b.send_rcon_command.assert_not_awaited()
        assert "no players online" in b.log.info.call_args.args[0]

    async def test_offline_skips_and_logs(self):
        b = make_bridge("A", 1, online=False)
        cog = make_cog([b], [msg("vote")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        b.send_rcon_command.assert_not_awaited()
        assert "server offline" in b.log.info.call_args.args[0]

    async def test_skipped_slot_still_advances_rotation(self):
        b = make_bridge("A", 1, players=0)
        cog = make_cog([b], [msg("vote"), msg("rules")])
        await cog.tick(MIDNIGHT_MS - 60_000)
        await cog.tick(MIDNIGHT_MS)  # vote slot, nobody on
        b.last_stats = {"playerCount": 2}
        await cog.tick(MIDNIGHT_MS + HOUR_MS)
        assert sent(b) == ["rules"]

    async def test_players_check_can_be_turned_off(self):
        b = make_bridge("A", 1, players=0)
        cog = make_cog([b], [msg("vote")], only_when_players_online=False)
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        assert sent(b) == ["vote"]

    async def test_sent_is_logged_with_slot_and_players(self):
        b = make_bridge("A", 1, players=3)
        cog = make_cog([b], [msg("vote"), msg("rules")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        fmt, *args = b.log.info.call_args.args
        assert "sent to %d player(s)" in fmt
        assert args == ["vote", "slot 1/2", 3]

    async def test_rcon_failure_logs_a_warning_and_does_not_retry(self):
        b = make_bridge("A", 1)
        b.send_rcon_command = AsyncMock(return_value=None)
        cog = make_cog([b], [msg("vote")])
        await cog.tick(MIDNIGHT_MS - 60_000)
        await cog.tick(MIDNIGHT_MS)
        await cog.tick(MIDNIGHT_MS + 10_000)
        assert b.send_rcon_command.await_count == 1
        assert "not delivered" in b.log.warning.call_args.args[0]

    async def test_one_server_failing_does_not_stop_the_others(self):
        bad = make_bridge("A", 1)
        bad.send_rcon_command = AsyncMock(side_effect=RuntimeError("boom"))
        good = make_bridge("B", 2)
        cog = make_cog([bad, good], [msg("vote")])
        await run(cog, MIDNIGHT_MS - 60_000, MIDNIGHT_MS + 60_000)
        assert sent(good) == ["vote"]
        bad.log.exception.assert_called_once()

    def test_oversize_message_is_left_out(self):
        b = make_bridge("A", 1)
        big = msg("big", text="x" * MAX_COMMAND_BYTES)
        cog = make_cog([b], [msg("vote"), big])
        assert [m.id for m in cog.rotations[0].messages] == ["vote"]

    def test_server_with_no_applicable_messages_has_no_rotation(self):
        b = make_bridge("B", 2)
        cog = make_cog([b], [msg("archive", servers=["A"])])
        assert cog.rotations == []


# --- config ---------------------------------------------------------------

BASE = """
[discord]
token = "t"

[[servers]]
name = "Alpha"
channel_id = 1
rcon_password = "p"
database_url = "mysql://u:p@h/db"
{alpha_extra}

[[servers]]
name = "Beta"
channel_id = 2
rcon_password = "p"
bridge = "vanilla"
log_path = "/tmp/latest.log"
"""

ANNOUNCEMENTS = """
[announcements]
interval_minutes = 60

[[announcements.messages]]
id = "vote"
parts = [
  {{ text = "[Vote] ", color = "gold", bold = true }},
  {{ text = "/vote", color = "aqua", bold = true, command = "/vote" }},
]

[[announcements.messages]]
id = "archive"
servers = ["Alpha"]
parts = [ {{ text = "$$1 each" }} ]
{extra}
"""


@pytest.fixture
def write(tmp_path):
    def _write(alpha_extra="", extra="", announcements=True):
        text = BASE.format(alpha_extra=alpha_extra)
        if announcements:
            text += ANNOUNCEMENTS.format(extra=extra)
        path = tmp_path / "config.toml"
        path.write_text(text)
        return str(path)

    return _write


class TestConfig:
    def test_absent_table_means_no_announcer(self, write):
        cfg = load_config(write(announcements=False), env_file=None)
        assert cfg.announcements is None
        assert all(s.announce and s.announce_interval_minutes is None for s in cfg.servers)

    def test_parses_messages_and_defaults(self, write):
        cfg = load_config(write(), env_file=None)
        a = cfg.announcements
        assert a.interval_minutes == 60
        assert a.only_when_players_online is True
        assert [m.id for m in a.messages] == ["vote", "archive"]
        assert a.messages[0].parts[1].command == "/vote"
        assert a.messages[1].servers == ["Alpha"]
        assert a.messages[1].parts[0].text == "$1 each"  # $$ escapes the placeholder syntax

    def test_per_server_keys(self, write):
        cfg = load_config(
            write(alpha_extra="announce = false\nannounce_interval_minutes = 120"), env_file=None
        )
        alpha, beta = cfg.servers
        assert alpha.announce is False and alpha.announce_interval_minutes == 120
        assert beta.announce is True and beta.announce_interval_minutes is None

    @pytest.mark.parametrize(
        "alpha_extra, extra, error",
        [
            ("announce = 0", "", "announce must be true or false"),
            ("announce_interval_minutes = 0", "", "from 1 to 1440"),
            ("announce_interval_minutes = 1441", "", "from 1 to 1440"),
            ("", '[[announcements.messages]]\nid = "vote"\nparts = [ { text = "x" } ]', "used twice"),
            ("", '[[announcements.messages]]\nid = "x"\nservers = ["Gamma"]\nparts = [ { text = "x" } ]', "no [[servers]] entry named 'Gamma'"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = []', "non-empty list"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { text = "x", colour = "red" } ]', "unknown key(s) colour"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { text = "x", color = "#ff0000" } ]', "not a Minecraft colour"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { text = "x", command = "vote" } ]', "must start with '/'"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { text = "x", url = "discord.gg/x" } ]', "https://"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { text = "x", command = "/a", url = "https://a" } ]', "not both"),
            ("", '[[announcements.messages]]\nid = "x"\nparts = [ { color = "red" } ]', "'text' is required"),
            ("", '[[announcements.messages]]\nparts = [ { text = "x" } ]', "'id' is required"),
        ],
    )
    def test_rejects_bad_config(self, write, alpha_extra, extra, error):
        with pytest.raises(ValueError, match=error.replace("[", r"\[").replace("]", r"\]").replace("(", r"\(").replace(")", r"\)")):
            load_config(write(alpha_extra=alpha_extra, extra=extra), env_file=None)

    def test_table_without_messages_is_an_error(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text(BASE.format(alpha_extra="") + "\n[announcements]\ninterval_minutes = 60\n")
        with pytest.raises(ValueError, match="at least one"):
            load_config(str(path), env_file=None)

    def test_example_config_parses_and_fits(self, monkeypatch):
        """The shipped example is the live rotation: it must load, and every
        message must fit the RCON limit on every server it is meant for."""
        for var in (
            "DISCORD_TOKEN", "ATM10_RCON_PASSWORD", "ATM10_DATABASE_URL",
            "DECEASEDCRAFT_RCON_PASSWORD", "DECEASEDCRAFT_DATABASE_URL",
            "RLCRAFT_RCON_PASSWORD", "PTERODACTYL_API_KEY",
        ):
            monkeypatch.setenv(var, "mysql://u:p@h/db" if "DATABASE" in var else "x")
        cfg = load_config("config.example.toml", env_file=None)
        ids = {
            s.minecraft.server_name: [
                m.id for m in cfg.announcements.messages
                if not m.servers or s.minecraft.server_name in m.servers
            ]
            for s in cfg.servers
        }
        assert ids == {
            "Vulpine ATM10": ["vote", "economy", "discord", "rules", "archive"],
            "Vulpine DC": ["vote", "economy-auction", "discord", "rules"],
            "Vulpine RLCraft": ["vote", "economy-auction", "discord", "rules"],
        }
        for m in cfg.announcements.messages:
            for legacy in (False, True):
                assert len(tellraw_command(m, legacy).encode()) < MAX_COMMAND_BYTES
