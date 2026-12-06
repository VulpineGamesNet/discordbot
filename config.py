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
    )
