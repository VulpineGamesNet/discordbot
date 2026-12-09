"""Configuration loader for the Discord-Minecraft bridge bot.

Structural config lives in a TOML file (see config.example.toml). Secrets are
kept out of it via ``${VAR}`` placeholders that are expanded from the
environment (a ``.env`` file is loaded first, if present).
"""

import os
import tomllib
from dataclasses import dataclass, field, fields
from string import Template
from typing import Any, Optional

from dotenv import load_dotenv


@dataclass
class DiscordConfig:
    """Discord-side configuration for a single Minecraft server."""

    channel_id: int
    webhook_url: Optional[str] = None
    icon_url: str = ""


@dataclass
class MinecraftConfig:
    """Minecraft server configuration."""

    rcon_host: str
    rcon_port: int
    rcon_password: str
    server_name: str = "Minecraft Server"
    # Optional path to the server's latest.log, as seen from inside this
    # container. When set, the bot watches it for crash markers, which surface
    # a crash the moment it is written rather than waiting for RCON to fail -
    # and carry the reason with them. Mount the log *directory*, not the file:
    # a single-file bind mount pins the inode, so the container would keep
    # reading the pre-rotation file forever.
    log_path: str = ""
    # Optional path to the server's RCON pause flag, as seen from inside this
    # container. /restart writes {"shutdown": true} just before the power
    # signal and false once the old process is gone; while it is true neither
    # this bot nor the votifier sends any RCON.
    #
    # Vanilla parks the RCON thread forever if a command is in flight when the
    # server thread reaches rconThread.stop(), which hangs the stop until wings
    # SIGKILLs it at its ten-minute limit. The votifier has honoured this flag
    # since 2026-08-01; this bot polls every 2-5s and did not, which is why
    # panel stops kept hanging anyway. Unset (DeceasedCraft) means never pause.
    #
    # Mount the flag *directory*, not the file - same inode trap as log_path.
    # A pack update that recreates the directory would otherwise leave the
    # container reading an orphaned one, silently and forever.
    pause_flag: str = ""
    # Pterodactyl server identifier (short id or full uuid) for /restart.
    # Defaults to rcon_host, which under Pterodactyl is the server uuid.
    pterodactyl_id: str = ""
    # How the Minecraft half of the bridge is built.
    #   "kubejs"  - the KubeJS script under minecraft/: chat/join/leave arrive
    #               through the discord_events table, stats from /getstats,
    #               Discord messages go out through /discordmsg.
    #   "vanilla" - nothing installed in the pack, for loaders with no KubeJS
    #               (1.12.2 Forge): chat/join/leave are read from log_path,
    #               stats from vanilla "list uuids" + "forge tps", Discord
    #               messages go out as vanilla tellraw. Needs log_path; no
    #               database.
    bridge: str = "kubejs"


BRIDGE_MODES = ("kubejs", "vanilla")


@dataclass
class DatabaseConfig:
    """Database configuration for MySQL."""

    url: str = ""

    @property
    def async_url(self) -> str:
        """Get SQLAlchemy async connection URL."""
        # Convert jdbc:mysql:// to mysql+asyncmy://
        url = self.url
        if url.startswith("jdbc:mysql://"):
            url = url.replace("jdbc:mysql://", "mysql+asyncmy://", 1)
        elif url.startswith("mysql://"):
            url = url.replace("mysql://", "mysql+asyncmy://", 1)
        return url


@dataclass
class Settings:
    """Per-server tunables. Defaults come from the TOML [defaults] table."""

    stats_check_interval: int = 5  # seconds between RCON getstats polls
    max_message_length: int = 256  # truncation before relaying to Minecraft
    events_poll_interval: int = 2  # seconds between discord_events DB polls
    offline_threshold: int = 12  # consecutive failed stats checks before marking offline
    status_cooldown: int = 30  # seconds between online/offline status notifications
    # Grace period after the server is marked offline before the owner is DMed.
    # Wings restarts a crashed server on its own in about three minutes, so an
    # outage shorter than this needs no human and is not worth a ping.
    down_alert_after: int = 300  # seconds offline before the alert DM


@dataclass
class CurseForgeConfig:
    """The CurseForge modpack a server runs, watched for new releases."""

    project_id: int
    # URL slug, only used to link the new file
    # (curseforge.com/minecraft/modpacks/<slug>/files/<id>). Optional.
    slug: str = ""


@dataclass
class ServerConfig:
    """Everything the bot needs to bridge one Minecraft server."""

    discord: DiscordConfig
    minecraft: MinecraftConfig
    database: DatabaseConfig
    settings: Settings = field(default_factory=Settings)
    # Optional. With it, a new release of the pack is DMed to the owner.
    curseforge: Optional[CurseForgeConfig] = None
    # Rotating in-game announcements ([announcements]). False keeps this server
    # out of the rotation; the interval overrides [announcements].interval_minutes
    # for this server only.
    announce: bool = True
    announce_interval_minutes: Optional[int] = None


@dataclass
class ModpackWatchConfig:
    """How often CurseForge is asked, and where the last seen file is kept."""

    interval: int = 21600  # seconds between checks (6 h)
    # JSON file remembering the newest release already reported, per project.
    # It must survive a container recreate or an update released while the bot
    # was down is taken as the baseline and never reported - mount it.
    state_file: str = "/app/state/modpack_watch.json"


@dataclass
class PterodactylConfig:
    """Panel client API access, used by /restart to bounce a server."""

    url: str
    api_key: str


# Named colours only: hex colours arrived in 1.16, and RLCraft is 1.12.2.
TELLRAW_COLORS = frozenset({
    "black", "dark_blue", "dark_green", "dark_aqua", "dark_red", "dark_purple",
    "gold", "gray", "dark_gray", "blue", "green", "aqua", "red", "light_purple",
    "yellow", "white", "reset",
})
ANNOUNCEMENT_PART_KEYS = frozenset(
    {"text", "color", "bold", "italic", "underlined", "command", "url", "hover"}
)


@dataclass
class AnnouncementPart:
    """One coloured piece of an announcement. ``command`` runs that command
    when clicked, ``url`` opens the link; either gets a "Click to ..." hover
    unless ``hover`` says otherwise."""

    text: str
    color: str = ""
    bold: bool = False
    italic: bool = False
    underlined: bool = False
    command: str = ""
    url: str = ""
    hover: str = ""


@dataclass
class Announcement:
    """One entry of the rotation."""

    id: str
    parts: list[AnnouncementPart]
    # Server names this entry is shown on; empty means every server.
    servers: list[str] = field(default_factory=list)


@dataclass
class AnnouncementsConfig:
    """Rotating in-game announcements, the same mechanism on every server.

    Each server shows the entries meant for it, in config order, one per
    interval. Slots are counted from the Unix epoch, so 60 minutes lands on
    every UTC hour at :00 and 120 on even UTC hours, and a bot restart neither
    shifts the schedule nor restarts the rotation.
    """

    messages: list[Announcement]
    interval_minutes: int = 60
    only_when_players_online: bool = True


@dataclass
class BotConfig:
    """Bot-global configuration plus the list of bridged servers."""

    token: str
    servers: list[ServerConfig]
    guild_id: Optional[int] = None
    # Discord user DMed when a server stays offline past down_alert_after.
    # Optional: without it the alert is only logged and everything else works
    # unchanged.
    alert_user_id: Optional[int] = None
    # Optional. Without it the /restart module is not loaded at all.
    pterodactyl: Optional[PterodactylConfig] = None
    # Set when at least one server has a curseforge_project_id; None otherwise,
    # and then the modpack watcher is not loaded.
    modpack_watch: Optional[ModpackWatchConfig] = None
    # Optional. Without [announcements] the announcer is not loaded.
    announcements: Optional[AnnouncementsConfig] = None


# Keys of Settings, used to split per-server tunables from connection details.
_SETTINGS_FIELDS = {f.name for f in fields(Settings)}


def _expand(value: Any) -> Any:
    """Recursively expand ``${VAR}`` placeholders from the environment.

    A missing variable is a hard error - silently substituting an empty string
    would produce an empty RCON password or a broken database URL.
    """
    if isinstance(value, str):
        try:
            return Template(value).substitute(os.environ)
        except KeyError as e:
            raise ValueError(
                f"config references ${{{e.args[0]}}} but that environment variable is not set"
            ) from None
        except ValueError as e:
            raise ValueError(f"invalid placeholder in config value {value!r}: {e}") from None
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def _require(raw: dict, key: str, name: str) -> Any:
    """Fetch a required key from a [[servers]] table or raise."""
    value = raw.get(key)
    if value in (None, ""):
        raise ValueError(f"server '{name}': '{key}' is required")
    return value


def _server(raw: dict, defaults: dict) -> ServerConfig:
    """Build a ServerConfig from one [[servers]] table."""
    name = raw.get("name")
    if not name:
        raise ValueError("every [[servers]] entry needs a 'name'")

    overrides = {k: raw[k] for k in _SETTINGS_FIELDS & raw.keys()}
    settings = Settings(**{**defaults, **overrides})
    rcon_host = raw.get("rcon_host", "localhost")
    bridge = raw.get("bridge", "kubejs")
    if bridge not in BRIDGE_MODES:
        raise ValueError(
            f"server '{name}': bridge must be one of {', '.join(BRIDGE_MODES)}, not {bridge!r}"
        )
    vanilla = bridge == "vanilla"

    return ServerConfig(
        discord=DiscordConfig(
            channel_id=int(_require(raw, "channel_id", name)),
            webhook_url=raw.get("webhook_url") or None,
            icon_url=raw.get("icon_url", ""),
        ),
        minecraft=MinecraftConfig(
            rcon_host=rcon_host,
            rcon_port=int(raw.get("rcon_port", 25575)),
            rcon_password=_require(raw, "rcon_password", name),
            server_name=name,
            # The log is a vanilla bridge's only source of chat: without it
            # Discord -> Minecraft would work and the other way silently not.
            log_path=_require(raw, "log_path", name) if vanilla else raw.get("log_path", ""),
            pause_flag=raw.get("pause_flag", ""),
            pterodactyl_id=raw.get("pterodactyl_id") or rcon_host,
            bridge=bridge,
        ),
        # A vanilla bridge has no events table, so no database.
        database=DatabaseConfig(
            url=raw.get("database_url", "") if vanilla else _require(raw, "database_url", name)
        ),
        settings=settings,
        curseforge=_curseforge(raw, name),
        announce=_bool(raw.get("announce", True), f"server '{name}': announce"),
        announce_interval_minutes=(
            None
            if raw.get("announce_interval_minutes") is None
            else _interval(
                raw["announce_interval_minutes"], f"server '{name}': announce_interval_minutes"
            )
        ),
    )


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{where} must be true or false, not {value!r}")
    return value


def _interval(value: Any, where: str) -> int:
    """Whole minutes, 1 to a day."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1440:
        raise ValueError(f"{where} must be a whole number of minutes from 1 to 1440, not {value!r}")
    return value


def _announcement_part(raw: Any, where: str) -> AnnouncementPart:
    if not isinstance(raw, dict):
        raise ValueError(f'{where}: every part must be a table like {{ text = "..." }}')
    unknown = raw.keys() - ANNOUNCEMENT_PART_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
    if not isinstance(raw.get("text"), str) or raw["text"] == "":
        raise ValueError(f"{where}: 'text' is required")
    for key in ("color", "command", "url", "hover"):
        if not isinstance(raw.get(key, ""), str):
            raise ValueError(f"{where}: '{key}' must be a string")
    for key in ("bold", "italic", "underlined"):
        _bool(raw.get(key, False), f"{where}: {key}")
    color = raw.get("color", "")
    if color and color not in TELLRAW_COLORS:
        raise ValueError(f"{where}: color {color!r} is not a Minecraft colour name")
    if raw.get("command") and raw.get("url"):
        raise ValueError(f"{where}: a part can have 'command' or 'url', not both")
    if raw.get("command") and not raw["command"].startswith("/"):
        raise ValueError(f"{where}: command must start with '/'")
    if raw.get("url") and not raw["url"].startswith(("https://", "http://")):
        raise ValueError(f"{where}: url must start with https:// or http://")
    return AnnouncementPart(**raw)


def _announcements(
    raw: Optional[dict], servers: list[ServerConfig]
) -> Optional[AnnouncementsConfig]:
    """The [announcements] table, or None when it is absent."""
    if raw is None:
        return None
    unknown = raw.keys() - {"interval_minutes", "only_when_players_online", "messages"}
    if unknown:
        raise ValueError(f"[announcements]: unknown key(s) {', '.join(sorted(unknown))}")
    names = {s.minecraft.server_name for s in servers}
    messages = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(raw.get("messages") or [], start=1):
        where = f"[[announcements.messages]] #{i}"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a table")
        unknown = entry.keys() - {"id", "servers", "parts"}
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
        msg_id = entry.get("id")
        if not isinstance(msg_id, str) or not msg_id:
            raise ValueError(f"{where}: 'id' is required")
        where = f"announcement '{msg_id}'"
        if msg_id in seen_ids:
            raise ValueError(f"{where}: id is used twice")
        seen_ids.add(msg_id)
        targets = entry.get("servers", [])
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ValueError(f"{where}: 'servers' must be a list of server names")
        missing = [t for t in targets if t not in names]
        if missing:
            raise ValueError(f"{where}: no [[servers]] entry named {', '.join(map(repr, missing))}")
        parts_raw = entry.get("parts")
        if not isinstance(parts_raw, list) or not parts_raw:
            raise ValueError(f"{where}: 'parts' must be a non-empty list")
        parts = [
            _announcement_part(p, f"{where}, part {j}") for j, p in enumerate(parts_raw, start=1)
        ]
        messages.append(Announcement(id=msg_id, parts=parts, servers=targets))
    if not messages:
        raise ValueError("[announcements] needs at least one [[announcements.messages]] entry")
    return AnnouncementsConfig(
        messages=messages,
        interval_minutes=_interval(
            raw.get("interval_minutes", 60), "[announcements].interval_minutes"
        ),
        only_when_players_online=_bool(
            raw.get("only_when_players_online", True), "[announcements].only_when_players_online"
        ),
    )


def _curseforge(raw: dict, name: str) -> Optional[CurseForgeConfig]:
    """curseforge_project_id / curseforge_slug from a [[servers]] table."""
    project_id = raw.get("curseforge_project_id")
    if project_id in (None, ""):
        if raw.get("curseforge_slug"):
            raise ValueError(f"server '{name}': curseforge_slug needs curseforge_project_id")
        return None
    try:
        project_id = int(project_id)
    except (TypeError, ValueError):
        raise ValueError(
            f"server '{name}': curseforge_project_id must be a number, not {project_id!r}"
        ) from None
    return CurseForgeConfig(project_id=project_id, slug=raw.get("curseforge_slug", ""))


def load_config(path: str = "config.toml", env_file: Optional[str] = ".env") -> BotConfig:
    """
    Load configuration from a TOML file, expanding ``${VAR}`` from the environment.

    Args:
        path: Path to the TOML config file
        env_file: Optional .env file loaded before expansion (env wins over file)

    Returns:
        BotConfig with one ServerConfig per [[servers]] entry

    Raises:
        ValueError: If the config is missing, malformed, or incomplete
    """
    if env_file:
        load_dotenv(env_file)

    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raise ValueError(
            f"config file '{path}' not found - copy config.example.toml and fill it in"
        ) from None
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"config file '{path}' is not valid TOML: {e}") from None

    raw = _expand(raw)

    discord = raw.get("discord", {})
    token = discord.get("token")
    if not token:
        raise ValueError("[discord].token is required")

    # icon_url is a per-server display value, not a Settings field, so it is
    # pulled out before the rest of [defaults] is passed to Settings(**...).
    # An unknown key left in there raises TypeError naming the key, which is
    # exactly the error someone migrating from the old .env wants to see.
    defaults = dict(raw.get("defaults", {}))
    icon_default = defaults.pop("icon_url", "")

    servers_raw = raw.get("servers") or []
    if not servers_raw:
        raise ValueError("at least one [[servers]] entry is required")

    servers = []
    for entry in servers_raw:
        entry.setdefault("icon_url", icon_default)
        servers.append(_server(entry, defaults))

    seen: dict[int, str] = {}
    for server in servers:
        channel_id = server.discord.channel_id
        if channel_id in seen:
            raise ValueError(
                f"servers '{seen[channel_id]}' and '{server.minecraft.server_name}' "
                f"share channel_id {channel_id} - every server needs its own channel"
            )
        seen[channel_id] = server.minecraft.server_name

    ptero_raw = raw.get("pterodactyl")
    pterodactyl = None
    if ptero_raw:
        url, api_key = ptero_raw.get("url"), ptero_raw.get("api_key")
        if not url or not api_key:
            raise ValueError("[pterodactyl] needs both 'url' and 'api_key'")
        pterodactyl = PterodactylConfig(url=url.rstrip("/"), api_key=api_key)

    # An unknown key here raises TypeError naming it, like [defaults].
    watch_raw = raw.get("modpack_watch", {})
    modpack_watch = None
    if any(s.curseforge for s in servers):
        modpack_watch = ModpackWatchConfig(**watch_raw)
        if modpack_watch.interval < 600:
            raise ValueError("[modpack_watch].interval must be at least 600 seconds")

    return BotConfig(
        token=token,
        servers=servers,
        guild_id=int(discord["guild_id"]) if discord.get("guild_id") else None,
        alert_user_id=int(discord["alert_user_id"]) if discord.get("alert_user_id") else None,
        pterodactyl=pterodactyl,
        modpack_watch=modpack_watch,
        announcements=_announcements(raw.get("announcements"), servers),
    )
