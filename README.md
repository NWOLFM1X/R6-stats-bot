# R6 Stats Discord Bot

Pycord bot that links Discord users to Rainbow Six Siege accounts, stores
every link in SQLite, and updates Discord rank roles from the R6Data API.

## Requirements

- Python 3.10 or newer
- A Discord bot token
- An R6Data API key from <https://r6data.com>
- Discord permissions for viewing channels, sending messages, managing roles,
  and optionally managing nicknames

Install dependencies:

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Configuration

Create a `.env` file in the project root:

```env
DISCTOKEN=your_discord_bot_token
APIKEY=your_r6data_api_key
OWNER_ID=your_discord_user_id
BAN_CHECK_ROLE_ID=role_allowed_to_use_checkban
R6DATA_MIN_INTERVAL_SECONDS=15
R6DATA_MAX_CONCURRENT_REQUESTS=1
R6DATA_CACHE_REFRESH_CONCURRENCY=1
R6DATA_SEASONAL_STATS_TTL_SECONDS=21600
R6DATA_FULL_STATS_TTL_SECONDS=86400
R6DATA_BAN_STATUS_TTL_SECONDS=86400
R6DATA_ALLOW_UNLINKED_STATS_LOOKUPS=0
ROLE_UPDATE_INTERVAL_MINUTES=360
ROLE_UPDATE_CONCURRENCY=8
```

`OWNER_ID`, `BAN_CHECK_ROLE_ID`, `R6DATA_MIN_INTERVAL_SECONDS`,
`R6DATA_MAX_CONCURRENT_REQUESTS`, `R6DATA_CACHE_REFRESH_CONCURRENCY`,
`R6DATA_SEASONAL_STATS_TTL_SECONDS`, `R6DATA_FULL_STATS_TTL_SECONDS`,
`R6DATA_BAN_STATUS_TTL_SECONDS`, `R6DATA_ALLOW_UNLINKED_STATS_LOOKUPS`,
`ROLE_UPDATE_INTERVAL_MINUTES`, and `ROLE_UPDATE_CONCURRENCY` have defaults
in the code and are optional.

## Discord Setup

Enable Server Members Intent in the Discord Developer Portal. Message Content
Intent is not needed because the bot uses slash commands.

Invite the bot with both the `bot` and `applications.commands` OAuth scopes.
Its role must be above the rank roles it manages.

## Commands

| Command | Access | Description |
| --- | --- | --- |
| `/link username` | Everyone | Link a Ubisoft account. |
| `/unlink` | Everyone | Remove your link and rank roles. |
| `/minrank` | Everyone | Show your linked account's rank. |
| `/stats player` | Everyone | Show R6Data stats for a player. |
| `/leaderboard [category]` | Everyone | Rank linked server members by rank points or KD. |
| `/bugreport message` | Everyone | Send a report to the bot owner. |
| `/r6help` | Everyone | Show command help. |
| `/reload` | Owner | Run the rank-role update immediately. |
| `/remove member` | Owner/admin | Remove another member's link. |
| `/checkban member` | Owner/admin/configured role | Check ban status. |

`/leaderboard` defaults to rank. Select the KD category with
`/leaderboard category:kd`. Pages contain 10 linked server members each.

## Database

Links are stored in `databases/links.db` in the `linked_users` table. Discord
IDs and Ubisoft IDs are unique, so one Discord user cannot link multiple
accounts and one Ubisoft account cannot be shared by multiple Discord users.

At every startup, records from `users.json` are synchronized into SQLite.
The old `jsons/users.json` location is also supported. New records are
inserted, changed records are updated, and Ubisoft accounts already owned by
another Discord user are skipped.

Startup also checks SQLite integrity. If the database is corrupt, the damaged
file is preserved as `databases/links.corrupt-<timestamp>.db`, readable links
are restored into a clean database, and `users.json` is synchronized as usual.

## Stats Cache

Raw `fullStats` and `seasonalStats` API responses are stored in
`databases/links.db`, in the SQLite `r6_stats_cache` table, for every linked
Ubisoft account. `isBanned` responses are cached only when `/checkban` requests
them because that endpoint may be unavailable on free R6Data plans.

The rank-role loop refreshes this SQLite cache first, then updates roles from
the cached snapshot. By default the loop runs every 360 minutes. It only
requests stale or missing cache fields: `seasonalStats` every 21600 seconds
and `fullStats` every 86400 seconds. If one endpoint temporarily fails, the
last valid response for that endpoint is retained in the new snapshot. A
rate-limit response stops the remaining refresh queue and preserves untouched
entries. Linking a new account stores its existing `fullStats` response
immediately but does not queue a full refresh for all linked accounts.
Unlinking removes its cache entry.

Linked-account commands and rank-role updates read from this cache instead of
making live stats API calls. `/stats player` uses cached data by default and
does not make live lookups for unlinked players unless
`R6DATA_ALLOW_UNLINKED_STATS_LOOKUPS=1` is set. `/checkban` fetches on demand
when no cached ban response exists or the cached ban response is stale.
`/reload` manually refreshes stale cache fields before updating rank roles. The
rank leaderboard only shows linked players with more than 0 rank points.

The supported JSON shape is:

```json
{
  "DISCORD_USER_ID": {
    "ubiId": "UBISOFT_PROFILE_ID",
    "ubiName": "UbisoftName",
    "discordName": "DiscordName",
    "platform": "uplay"
  }
}
```

## API and Async IO

R6Data requests use one shared `aiohttp` session. Requests are asynchronous, so
Discord interactions remain responsive while the bot waits for the API.

The API client uses:

- `fullStats` to resolve accounts and show player stats
- `seasonalStats` to fetch current rank and rank points
- `isBanned` to check ban status

The client serializes requests and spaces them using
`R6DATA_MIN_INTERVAL_SECONDS`. A 429 response activates a shared cooldown for
the returned `retryAfter` duration, preventing queued commands or refresh
workers from sending more requests during the block. The cooldown is also
stored in `databases/r6data_cooldown.json`, so restarting the bot during a
long block does not immediately hit the API again.

The scheduled cache and role update processes each linked Ubisoft account
once, even when the Discord user is present in multiple servers. API requests
and Discord role edits use bounded concurrency, unchanged members cause no
Discord write, and overlapping cache refresh requests are combined.

## Start

```powershell
.venv\Scripts\python.exe main.py
```

Slash commands are registered globally and work in every server where the bot
was invited with the `applications.commands` scope. Discord can take some time
to propagate newly registered global commands.

On startup, the bot force-publishes its global commands once and removes stale
guild-only copies from servers it can access. This migrates commands previously
registered with `debug_guilds`.

## Deploy to Cybrancee

`deploy_to_cybrancee.py` uploads the bot files to a Cybrancee/Pterodactyl
server using the Client API. It excludes local secrets and state by default:
`.env`, `.venv`, `databases`, logs, Python caches, and `test.py`.

Set these values in PowerShell:

```powershell
$env:CYBRANCEE_PANEL_URL="https://your-panel-url"
$env:CYBRANCEE_SERVER_ID="your-server-id"
$env:CYBRANCEE_API_KEY="your-client-api-key"
```

Preview the upload:

```powershell
.venv\Scripts\python.exe deploy_to_cybrancee.py --dry-run
```

Upload and restart the server:

```powershell
.venv\Scripts\python.exe deploy_to_cybrancee.py --restart
```

Use `--remote-path /some/folder` if the bot should be uploaded somewhere other
than the server root. The remote server still needs its own `.env` configured
in the panel because local `.env` is not uploaded by default.
