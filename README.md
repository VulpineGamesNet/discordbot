# Minecraft Discord Bot

Two-way Discord ↔ Minecraft bridge. One bot process serves **any number of
Minecraft servers**, each with its own Discord channel, RCON endpoint and MySQL
database.

Currently bridging:

| Server | Modpack | Minecraft | Loader |
|---|---|---|---|
| ATM10 | All The Mods 10 | 1.21.1 | NeoForge |
| DeceasedCraft | DeceasedCraft — Urban Zombie Apocalypse (Beta 5.10.x) | 1.20.1 | Forge |
| RLCraft | RLCraft 2.9.3 (`bridge = "vanilla"`) | 1.12.2 | Forge |

## How it works

```
Minecraft ──chat/join/leave──> MySQL discord_events ──poll──> bot ──webhook──> Discord
Discord   ──message──────────> bot ──RCON /discordmsg──────> Minecraft
                               bot ──RCON /getstats───────> TPS, players, uptime
```

The Minecraft half is a KubeJS script — see [`minecraft/`](minecraft/). Both
halves live in this repo so they version together.

### Packs without KubeJS (`bridge = "vanilla"`)

KubeJS does not exist for Minecraft 1.12.2, so a server like RLCraft runs with
nothing installed in the pack:

```
Minecraft ──chat/join/leave──> latest.log ──tail (log_path)──> bot ──webhook──> Discord
Discord   ──message──────────> bot ──RCON tellraw @a──────────> Minecraft
                               bot ──RCON list uuids + forge tps──> players, TPS
                               bot ──panel client API─────────> uptime (once per boot)
```

- Chat is read from the lines the server itself logs (`<name> text`,
  `name joined the game`, `name left the game`) under the `DedicatedServer` /
  `MinecraftServer` logger only, so mod output that happens to look like chat
  is not relayed. Avatars use the uuid from the `UUID of player … is …` login
  line, falling back to the name.
- Discord messages arrive in game looking exactly like `/discordmsg`'s
  (`[Discord] name: text`), sent as UTF-8 so a full 256-character message in any
  script fits 1.12's 1460-byte RCON packet.
- Needs `log_path` (mount the log *directory*); takes no `database_url`.
  Uptime needs the `[pterodactyl]` table; without it, it counts from when the
  bot first saw the server up.

## Features

Per server:
- Chat relay both directions, with player skin avatars on the Discord side
- `@name` typed in game pings that Discord member (`@everyone` and roles never ping)
- Join / leave embeds
- Channel topic showing TPS, player count and uptime
- Server online / restarting notifications (with debounce so a restart isn't spammy)
- DM to the owner when a server stays offline past `down_alert_after` (default
  5 min) and an all-clear when it comes back - see [Down alerts](#down-alerts)
- `/players` slash command — resolves which server from the channel it was run in
- `/restart [minutes]` and `/restart-cancel` for holders of that server's Admin
  role - in-game countdown, then a restart through the Pterodactyl panel, watched
  until the server answers again - see [Restarting a server](#restarting-a-server)

If one server's RCON or database is down, the others keep working.

## Setup

1. **Minecraft side** — install the KubeJS script on each server first, per
   [`minecraft/README.md`](minecraft/README.md). Without it the bot has no
   `getstats` / `discordmsg` to call.

2. **Config**
   ```bash
   cp config.example.toml config.toml   # channels, RCON hosts, server names
   cp .env.example .env                 # token, RCON passwords, database URLs
   ```
   `config.toml` holds one `[[servers]]` block per Minecraft server. Secrets stay
   in `.env` and are pulled in via `${VAR}` placeholders — a missing variable is
   a startup error, never a silent empty password.

3. **Run**
   ```bash
   docker compose up -d --build
   ```
   Look for `Loaded bridge <name> -> channel <id>` per server in the logs.

   Or without Docker: `uv run python bot.py` (set `BOT_CONFIG` to use a config
   path other than `./config.toml`).

## Sending RCON commands

```bash
uv run python rcon.py "Vulpine ATM10" getstats
uv run python rcon.py "Vulpine ATM10" kubejs reload server-scripts
```

The reload argument differs per KubeJS major version — ATM10 (KubeJS 7) wants
`server-scripts` with a hyphen, DeceasedCraft (KubeJS 6) wants `server_scripts`
with an underscore.

Reloading re-runs the KubeJS script bodies, but **does not** rebuild the command
tree — edits to `getstats` / `discordmsg` / `discordstatus` need a full Minecraft
server restart to take effect.

## Down alerts

The channel embeds (`is restarting...` / `is now online`) are for players and
fire on every bounce. The down alert is a different audience: a DM to one
person, sent only when an outage needs a human.

```toml
[discord]
alert_user_id = 123456789012345678   # omit to disable

[defaults]
down_alert_after = 300               # seconds offline before the DM
```

`down_alert_after` is counted **from the moment the server is marked offline**,
not from the first failed RCON check. That is deliberate: wings restarts a
crashed server by itself in roughly three minutes, so the window is a wait for
that automatic recovery to fail. Anchoring on the first failure would spend the
grace on detection instead — a wedged server answers the TCP connect and then
times out, so one check can cost 30s and detection lands well after the outage
began.

- Recovery inside the window: no DM at all, nobody is woken up.
- Recovery after the DM: an all-clear DM follows, with how long it was down.
- One DM per outage, however long it lasts.
- A bot restarted *during* an outage still alerts — the offline mark does not
  depend on having watched the server go down.

The bot can only DM someone who shares a server with it. If the DM fails
(closed DMs, wrong id) it is logged and the bridge keeps running; it is never
retried, because neither cause is fixable at runtime. With no `alert_user_id`
set, the alert is written to the log instead.

## Modpack release DMs

Give a `[[servers]]` block the pack it runs and the owner (`alert_user_id`) is
DMed when that pack gets a new **release** on CurseForge (betas and alphas are
ignored):

```toml
curseforge_project_id = 925200            # "Project ID" on the pack page
curseforge_slug       = "all-the-mods-10" # last part of its URL, for the link
```

Every `[modpack_watch].interval` seconds (default 21600, 6 h) the bot lists the
project's newest files and compares the newest release with the last one it
reported, kept in `[modpack_watch].state_file` (`/app/state/modpack_watch.json`,
the `./state` mount in `docker-compose.yml`):

- **First check of a pack**: the newest release becomes the baseline, and one
  "Now watching ... latest release is X" DM confirms the setup works.
- **A newer release**: one DM with an embed: version, link to the file, release
  date, whether a server pack is attached yet, and the changelog. If several
  came out since the last check, one DM about the newest names the rest.
- **The state moves on only once the DM is sent**, so with closed DMs the same
  notice is retried at the next check instead of being lost.

It reads the CurseForge *website* API (`www.curseforge.com/api/v1/mods/...`),
which needs no API key but is not a published API. A pack whose check fails
4 times in a row (a day at the default interval) is DMed once, with an
all-clear when it works again, so a change on their side cannot quietly end the
notices.

Create `./state` owned by the container uid before the first `docker compose
up` (`mkdir state && sudo chown 997:988 state`). Otherwise docker creates it
root-owned and every save fails: logged, not fatal, but a bot restart would
then re-baseline and could miss an update released in between.

## In-game announcements

Optional `[announcements]` table (see `config.example.toml`): one rotation of
clickable `tellraw` messages for every server, the same mechanism whatever the
pack, replacing per-pack KubeJS announcer scripts.

- Each server shows the `[[announcements.messages]]` meant for it (`servers`,
  absent = all), in config order, one per `interval_minutes` (default 60).
- Slots are counted from the Unix epoch: 60 fires every UTC hour at :00, 120 on
  even hours. A bot restart neither shifts the schedule nor restarts the
  rotation, and skips the slot it starts in.
- With `only_when_players_online` (default) an offline or empty server is
  skipped, judged from the stats poll - no extra RCON.
- Per server: `announce = false`, `announce_interval_minutes = N`.
- Parts take `text`, a Minecraft colour name, `bold`/`italic`/`underlined`, and
  `command = "/x"` or `url = "https://..."` (with an automatic "Click to ..."
  hover, or `hover = "..."`). 1.12.2 (vanilla bridge) gets the legacy hover form.
- tellraw never reaches the server log, so every slot is logged per server:
  `docker logs minecraft-discord-bot 2>&1 | grep Announcement`.

## Restarting a server

`/restart` in a bridged channel restarts that channel's server after a countdown
(default 5 minutes, `/restart minutes:3` for 3, range 1-60). `/restart-cancel`
stops the countdown as long as the restart signal has not gone out yet. One
restart per server at a time: a second `/restart` is refused until the first is
cancelled or done. Lives in `restart.py`, apart from the bridge.

```toml
[pterodactyl]
url     = "https://panel.example.com"
api_key = "${PTERODACTYL_API_KEY}"     # client key, Account -> API Credentials
```

Without a `[pterodactyl]` table the two commands are not registered at all. The
server id sent to the panel is `pterodactyl_id`, defaulting to `rcon_host`,
which under Pterodactyl already is the server uuid.

What happens:

0. **Ask the panel first.** A wrong `pterodactyl_id`, a bad key or an
   unreachable panel is refused on the spot, not discovered after a five
   minute countdown. So is a server the panel does not report as `running`.
1. **Countdown in game** over vanilla `tellraw`: at 10m 5m 2m 1m 30s, then
   10..1, then `Restarting now!`. No script on the server is involved, so it
   works on any pack.
2. **RCON pause flag up, then the `restart` power signal.** If the server has a
   `pause_flag`, the bot writes `{"shutdown": true}` to it and waits 6 s for
   commands in flight (its own polls, the votifier's) to drain, because a
   vanilla stop with an RCON command in flight parks the RCON thread and never
   exits - on 2026-09-25 ATM10 sat saved-but-alive for the full ten minutes of
   wings' stop timeout. Then wings runs the egg's stop (a console `stop` on
   ATM10, a SIGINT on DeceasedCraft), kills it if that hangs, and starts it
   again. The bot never sends a `stop` itself, and wings sees a wanted restart,
   not a crash. The flag is cleared the moment the old process is gone, before
   the watch below starts asking RCON. The flag directory must be mounted
   writable for this; a read-only mount is logged and the restart goes ahead
   without the pause.
3. **Watch.** Down means the panel has moved past `stopping` - a server that is
   still saving keeps answering RCON, so neither signal alone counts. Panel
   never leaves `running` for 90s: `kill`. Panel stuck in `stopping`: `kill`
   only after 10 minutes, wings' own limit, because a slow save must never be
   killed. Panel `offline` for 30s, or no RCON answer 5 minutes after it went
   down: `start`. A boot the panel reports as `starting` gets 15 minutes.
   Past that: give up.

Independently of `/restart`, the server-log watcher (`log_path`) recognises a
stop that has finished saving and will not exit, whoever started it - panel
Stop, `/restart`, an in-game `stop`. `Waited N seconds attempting force stop!`
is vanilla's RCON thread refusing to die after the save; `All dimensions are
saved` followed by 90 s of still `stopping` is the same hang without the line
(DeceasedCraft). Either sends one `kill` through the panel. Kill bypasses wings'
power lock, so a `/restart` or panel restart in progress simply continues to the
boot; a panel Stop stays stopped. The owner is DMed. Nothing is lost: nothing
that reaches the world runs after the save line.

The channel gets one embed when a restart is scheduled and one if it is
cancelled; the usual `is restarting...` / `is now online` embeds follow from the
status poll as always. `alert_user_id` is DMed on schedule, cancel, back-up (with
how long it took) and failure. A bot restart forgets a countdown in progress.

### Who may run it

The bot creates one role per server, named `<server name> Admin` - `Vulpine
ATM10 Admin`, `Vulpine DC Admin` - on startup if missing, and deletes a
`... Admin` role that matches no configured server **if the audit log shows
this bot created it**. A hand-made role is never touched, whatever it is
called. Renaming a server therefore drops the old role together with whoever
held it. The bot needs **Manage Roles** for the roles and **View Audit Log**
for the cleanup; without the latter stale roles are only logged. The audit
log keeps 45 days, so a role left over from a rename older than that is logged
too, and deleting it is up to you. Assign the roles to people by hand.

The guild owner may always run the commands. Everyone else needs the Admin role
of the server behind the channel; the bot checks this itself, so a `Vulpine DC
Admin` running `/restart` in the ATM10 channel is refused.

Discord does not let a bot restrict who *sees* a slash command by role. The
commands are registered as administrator-only, which hides them from everyone
else; to let the Admin roles see them, do this once per role in **Server
Settings → Integrations → (the bot) → `/restart` and `/restart-cancel`**.

## Adding a server

Append a `[[servers]]` block to `config.toml`, add its two secrets to `.env`,
install the KubeJS script on that server, `docker compose restart`. No code
change and no slash-command re-sync. A `bridge = "vanilla"` server needs only
its RCON password in `.env`, no KubeJS, and its log directory mounted in
`docker-compose.yml` (a new mount is `docker compose up -d`, not a restart).

## Discord bot permissions

Per bridged channel: **View Channel**, Send Messages, Embed Links, Attach
Files, Read Message History, Manage Webhooks, Manage Channels (for the topic).
Server-wide: Manage Roles and View Audit Log, for the `/restart` Admin roles.
Enable the **Message Content Intent** in the Developer Portal. Without Manage
Webhooks, create a webhook by hand and set `webhook_url` in that server's block.

**If Minecraft chat reaches Discord but Discord chat never reaches Minecraft,
check View Channel first.** Posting happens through a webhook, which keeps
working without it, so join/leave embeds and relayed chat all look healthy —
but Discord only delivers message events for channels the bot can see, so
`on_message` never fires and the bot logs nothing at all. A total absence of
`Relaying message from ...` lines for one channel is the signature.

## Development

```bash
uv sync
uv run pytest
```

Requires Python 3.11+ (config parsing uses stdlib `tomllib`).
