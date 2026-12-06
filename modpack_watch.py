"""DM the owner when a server's modpack gets a new release on CurseForge.

Each [[servers]] block with ``curseforge_project_id`` is watched. Every
``[modpack_watch].interval`` seconds (6 h by default) the bot lists the
project's newest files and compares the newest *release* (not beta or alpha)
with the last one it reported, kept in ``state_file``:

- no entry yet: the newest release becomes the baseline and the owner gets one
  "now watching" DM naming it, so a fresh setup visibly works;
- a newer file id: one DM with the version, a link, the release date, whether a
  server pack is attached, and the changelog. Several releases since the last
  check are one DM about the newest, naming the others;
- the same file: nothing.

The state only moves on once the DM went out, so closed DMs mean the same
notice is retried at the next check rather than lost. With no
``alert_user_id`` it is logged and the state moves on.

It reads the CurseForge *website's* JSON API (www.curseforge.com/api/v1), the
one the project pages load and the pack-update runbooks already use. It needs
no API key, but nothing promises it stays the same, so a check that keeps
failing is DMed once (FAILURES_BEFORE_ALERT in a row) instead of failing
quietly forever, with an all-clear when it works again.
"""

import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime
from typing import Optional

import aiohttp
import discord
from discord.ext import commands, tasks

logger = logging.getLogger("discord_mc_bot.modpack_watch")

RELEASE = 1  # CurseForge releaseType: 1 release, 2 beta, 3 alpha


class CurseForge:
    """The two calls of the CurseForge website API this needs."""

    BASE = "https://www.curseforge.com/api/v1/mods"
    # The site answers a plain client UA too, but a browser-like one is what it
    # is built for and least likely to be turned away.
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (compatible; minecraft-discord-bot modpack watch)",
        "Accept": "application/json",
    }

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.timeout = aiohttp.ClientTimeout(total=30)

    async def _get(self, url: str) -> dict:
        async with self.session.get(url, headers=self.HEADERS, timeout=self.timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} from {url}")
            return await resp.json(content_type=None)

    async def releases(self, project_id: int) -> list[dict]:
        """Release files of a project, newest first."""
        data = await self._get(
            f"{self.BASE}/{project_id}/files"
            "?pageIndex=0&pageSize=20&sort=dateCreated&sortDescending=true"
        )
        files = data.get("data")
        if not isinstance(files, list):
            raise RuntimeError(f"unexpected files response for project {project_id}")
        releases = [f for f in files if f.get("releaseType") == RELEASE and "id" in f]
        return sorted(releases, key=lambda f: f["id"], reverse=True)

    async def changelog(self, project_id: int, file_id: int) -> str:
        """The file's changelog, as HTML."""
        data = await self._get(f"{self.BASE}/{project_id}/files/{file_id}/change-log")
        return data.get("changelogBody") or ""


def changelog_text(body: str, limit: int = 1500) -> str:
    """CurseForge changelog HTML -> Discord markdown, cut to ``limit``."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", body)
    text = re.sub(
        r'(?is)<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"[{re.sub(r'<[^>]+>', '', m.group(2)).strip()}]({m.group(1)})",
        text,
    )
    text = re.sub(r"(?i)<li\b[^>]*>", "\n• ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|ul|ol|h\d)>", "\n", text)
    text = re.sub(r"(?i)<h\d\b[^>]*>", "\n**", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    text = re.sub(r"\n\n(?=• )", "\n", text)  # </li><li> leaves a blank line between bullets
    # A heading opened with ** above has no closing pair; drop stray ones.
    text = re.sub(r"\*\*(?=\n|$)", "", text)
    if len(text) > limit:
        text = text[: limit - 1].rsplit("\n", 1)[0].rstrip() + "\n…"
    return text


def released_at(file: dict) -> str:
    """Discord relative timestamp for a file's dateCreated, or the raw value."""
    raw = file.get("dateCreated", "")
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return raw or "unknown"
    return f"<t:{int(when.timestamp())}:f> (<t:{int(when.timestamp())}:R>)"


class Pack:
    """One CurseForge project and the servers that run it."""

    def __init__(self, project_id: int, slug: str, servers: list[str]):
        self.project_id = project_id
        self.slug = slug
        self.servers = servers
        self.failures = 0
        self.alerted = False

    @property
    def label(self) -> str:
        return ", ".join(self.servers)

    def file_url(self, file_id: int) -> str:
        if self.slug:
            return f"https://www.curseforge.com/minecraft/modpacks/{self.slug}/files/{file_id}"
        return f"https://www.curseforge.com/projects/{self.project_id}"


class ModpackWatch(commands.Cog):
    """Background check, no commands."""

    FAILURES_BEFORE_ALERT = 4  # one day at the default 6 h interval
    EMBED_COLOR = 0xF16436  # CurseForge orange

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.cfg = bot.config.modpack_watch
        self.session: Optional[aiohttp.ClientSession] = None
        self.cf: Optional[CurseForge] = None
        self.packs: dict[int, Pack] = {}
        for server in bot.config.servers:
            cf = server.curseforge
            if not cf:
                continue
            name = server.minecraft.server_name
            pack = self.packs.get(cf.project_id)
            if pack:
                pack.servers.append(name)
                pack.slug = pack.slug or cf.slug
            else:
                self.packs[cf.project_id] = Pack(cf.project_id, cf.slug, [name])
        self.state: dict[str, dict] = {}

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession()
        self.cf = CurseForge(self.session)
        self.state = self.load_state()
        self.check.change_interval(seconds=self.cfg.interval)
        self.check.start()
        logger.info(
            "Modpack watch loaded: %s, every %ss",
            ", ".join(f"{p.label} (project {p.project_id})" for p in self.packs.values()),
            self.cfg.interval,
        )

    async def cog_unload(self) -> None:
        self.check.cancel()
        if self.session:
            await self.session.close()

    # --- state -----------------------------------------------------------

    def load_state(self) -> dict[str, dict]:
        try:
            with open(self.cfg.state_file, encoding="utf-8") as f:
                state = json.load(f)
            if isinstance(state, dict):
                return state
            logger.error("%s is not a JSON object - starting from scratch", self.cfg.state_file)
        except FileNotFoundError:
            logger.info("No %s yet - every pack starts with a baseline", self.cfg.state_file)
        except (OSError, ValueError) as e:
            logger.error("Could not read %s (%s) - starting from scratch", self.cfg.state_file, e)
        return {}

    def save_state(self) -> None:
        """Write via a temp file + rename, so a crash never leaves half a file."""
        tmp = f"{self.cfg.state_file}.tmp"
        try:
            os.makedirs(os.path.dirname(self.cfg.state_file) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=2, sort_keys=True)
            os.replace(tmp, self.cfg.state_file)
        except OSError as e:
            # Not fatal: the next check still compares against memory. Only a
            # bot restart would forget, and then the baseline DM says so.
            logger.error("Could not write %s: %s", self.cfg.state_file, e)

    # --- the check -------------------------------------------------------

    @tasks.loop(hours=6)
    async def check(self) -> None:
        await self.check_all()

    @check.before_loop
    async def _before_check(self) -> None:
        await self.bot.wait_until_ready()

    @check.error
    async def _check_error(self, error: BaseException) -> None:
        logger.error("Modpack watch loop died: %s - restarting it", error)
        await asyncio.sleep(60)
        self.check.restart()

    async def check_all(self) -> None:
        for pack in self.packs.values():
            try:
                await self.check_pack(pack)
            except Exception as e:
                await self.failed(pack, e)
            else:
                await self.recovered(pack)

    async def check_pack(self, pack: Pack) -> None:
        releases = await self.cf.releases(pack.project_id)
        if not releases:
            raise RuntimeError(f"project {pack.project_id} lists no release files")
        latest = releases[0]
        key = str(pack.project_id)
        seen = self.state.get(key)

        if seen is None:
            sent = await self.dm(
                text=(
                    f"Now watching **{pack.label}** for modpack updates. Latest release on "
                    f"CurseForge: **{latest.get('displayName', latest['id'])}** "
                    f"({released_at(latest)}). You will get a DM when a newer one is out."
                )
            )
            logger.info("%s: baseline is %s (%s)", pack.label, latest.get("displayName"), latest["id"])
        else:
            new = [f for f in releases if f["id"] > int(seen.get("file_id", 0))]
            if not new:
                logger.info("%s: no new release (latest %s)", pack.label, latest.get("displayName"))
                return
            logger.info("%s: new release %s (%s)", pack.label, latest.get("displayName"), latest["id"])
            sent = await self.dm(embed=await self.release_embed(pack, latest, new[1:]))

        if sent:
            self.state[key] = {"file_id": latest["id"], "name": latest.get("displayName", "")}
            self.save_state()

    async def release_embed(self, pack: Pack, file: dict, older: list[dict]) -> discord.Embed:
        name = file.get("displayName") or file.get("fileName") or str(file["id"])
        try:
            notes = changelog_text(await self.cf.changelog(pack.project_id, file["id"]))
        except Exception as e:
            logger.warning("%s: changelog for %s not fetched: %s", pack.label, file["id"], e)
            notes = ""
        embed = discord.Embed(
            title=f"New modpack release: {name}",
            url=pack.file_url(file["id"]),
            description=notes or "No changelog on the file.",
            color=self.EMBED_COLOR,
        )
        embed.add_field(name="Server", value=pack.label, inline=True)
        embed.add_field(name="Released", value=released_at(file), inline=True)
        embed.add_field(
            name="Server pack",
            value="attached" if file.get("hasServerPack") else "**none yet**",
            inline=True,
        )
        if older:
            embed.add_field(
                name="Also released since the last check",
                value="\n".join(f.get("displayName", str(f["id"])) for f in older)[:1024],
                inline=False,
            )
        embed.set_footer(text=f"CurseForge project {pack.project_id} · file {file['id']}")
        return embed

    async def failed(self, pack: Pack, error: Exception) -> None:
        pack.failures += 1
        logger.warning("%s: modpack check failed (%s in a row): %s", pack.label, pack.failures, error)
        if pack.failures >= self.FAILURES_BEFORE_ALERT and not pack.alerted:
            pack.alerted = await self.dm(
                text=(
                    f"Modpack update check for **{pack.label}** has failed {pack.failures} times "
                    f"in a row, so new releases are not being noticed. Last error: `{error}`"
                )
            )

    async def recovered(self, pack: Pack) -> None:
        if pack.alerted:
            await self.dm(text=f"Modpack update check for **{pack.label}** is working again.")
        pack.failures = 0
        pack.alerted = False

    async def dm(self, text: Optional[str] = None, embed: Optional[discord.Embed] = None) -> bool:
        """DM the owner. True when sent, or when there is nobody to send it to
        (then it is logged), so the state still moves on. Never raises."""
        user_id = self.bot.config.alert_user_id
        if not user_id:
            logger.warning(
                "Owner DM not sent - [discord].alert_user_id is not set: %s",
                text or (embed.title if embed else ""),
            )
            return True
        try:
            user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
            await user.send(content=text, embed=embed)
            logger.info("Owner DM sent to %s", user_id)
            return True
        except Exception as e:
            logger.error("Owner DM to %s failed: %s", user_id, e)
            return False
