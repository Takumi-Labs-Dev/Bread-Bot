# Bread

A Discord trading bot. Members post trades from a panel, others accept them, and each
accepted trade gets a private ticket channel where both traders vouch for each other.
Built with Python 3.12, discord.py 2.x, aiosqlite and SQLite.

## What it does

- **Item catalog** (`Category > Subcategory > Item`), managed by staff and bulk-loaded from a `.txt` file.
- **Trade posts.** A *Create Trade* button on a panel opens a builder (dropdowns or typed items,
  quantity 1 to 1,000,000, optional note of up to 300 characters, preview). Limits: 5 open
  listings per member, a 2 minute cooldown between posts, listings expire after 7 days.
- **Tickets.** *Accept* creates a private channel for the two traders, staff and the bot.
  Buttons: Vouch, Cancel Trade (both traders must agree), Call Staff, Close Ticket and
  Resolve (staff only). The trade completes once both traders have vouched.
- **Profiles and leaderboard**, **search**, **wishlists** (DM when a matching trade is posted),
  **reports**, **trade bans** and **server stats**.
- Transcripts of closed tickets go to the log channel.
- Posts, the panel and ticket buttons keep working after a restart.

## Slash commands

| Command | Who | What it does |
| --- | --- | --- |
| `/item add`, `/item rename`, `/item remove`, `/item list` | Staff | Manage the catalog |
| `/item import` | Staff | Import a `.txt` file with one `Weapons > Assault > M4A1` per line |
| `/setup panel` | Staff | Post the *Create Trade* panel in the trade channel |
| `/setup banner` | Staff | Set the banner image shown on trade posts |
| `/tradeban`, `/tradeunban` | Staff | Ban or unban a member from trading |
| `/profile`, `/leaderboard`, `/stats` | Everyone | Vouches, ratings, ranks and server totals |
| `/search`, `/mytrades` | Everyone | Find open trades, list your own |
| `/wishlist add`, `/wishlist remove`, `/wishlist list` | Everyone | Get a DM when an item is posted |
| `/report` | Everyone | Send a report to the log channel |

"Staff" means members with the staff role (`STAFF_ROLE_ID`) or the Administrator permission.
Permissions are checked in every callback, not only by hiding buttons.

## Setup

### 1. Create the application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications), create an application and add a **Bot**.
2. Copy the bot token. This is `DISCORD_TOKEN`.
3. Under **Bot > Privileged Gateway Intents**, turn on both of these (see [Intents](#required-intents)):
   - **Server Members Intent**
   - **Message Content Intent**
4. Invite the bot with the scopes `bot` and `applications.commands` and the permissions in
   [Bot permissions](#bot-permissions).

### 2. Prepare the server

Turn on Developer Mode (User Settings > Advanced), then right-click each item and choose
**Copy ID**.

| Variable | What it is |
| --- | --- |
| `DISCORD_TOKEN` | The bot token |
| `GUILD_ID` | Your server. Commands are synced to this server only. |
| `TRADE_CATEGORY_ID` | Category A, the category that holds the trade channel |
| `TRADE_CHANNEL_ID` | Channel A, where the panel and trade posts live |
| `TICKET_CATEGORY_ID` | Category B, where private ticket channels are created |
| `STAFF_ROLE_ID` | The staff role |
| `LOG_CHANNEL_ID` | Where transcripts and reports are sent. Keep it staff-only. |

**On Windows, the easy way:** double-click `setup.bat`. It checks that Docker Desktop is running,
asks you to paste each value above, writes `.env` for you, then builds and starts the bot.
Run it again any time to rebuild (choose **K** to keep your saved settings, or **R** to
re-enter them; the old file is saved as `.env.bak`). Skip to [First use](#4-first-use) afterwards.

Or put them in a `.env` file by hand, next to `docker-compose.yml`:

```env
DISCORD_TOKEN=...
GUILD_ID=...
TRADE_CATEGORY_ID=...
TRADE_CHANNEL_ID=...
TICKET_CATEGORY_ID=...
STAFF_ROLE_ID=...
LOG_CHANNEL_ID=...
```

Never commit `.env`. It is in `.gitignore` and `.dockerignore`, so it stays out of git and out of the image.

### 3. Run it

With Docker:

```sh
docker compose up -d --build
docker compose logs -f
```

The database is stored in `./data/bot.db` on the host (mounted at `/app/data`), so it
survives rebuilds and restarts.

Without Docker (Python 3.12):

```sh
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

### 4. First use

1. In your server, run `/item import` with a `.txt` file (or `/item add`) to fill the catalog.
2. Optionally run `/setup banner` with an image URL.
3. In the trade channel, run `/setup panel`. It checks the bot's permissions in that channel
   and tells you what is missing.

## Required intents

| Intent | Type | Why |
| --- | --- | --- |
| Server Members | Privileged | Detects traders leaving the server and resolves members for tickets and profiles |
| Message Content | Privileged | Ticket transcripts include what people wrote |
| Guilds (default) | Standard | Channels, roles and slash commands |

Both privileged intents must be switched on in the Developer Portal. Without them the bot
stops at startup and logs which one is missing. A bot that is in 100 or more servers must be verified by Discord to keep using privileged
intents. A bot used in one server doesn't.

## Bot permissions

Grant these when inviting the bot. The permission integer for the invite link is `268553232`.

| Permission | Where | Used for |
| --- | --- | --- |
| View Channels | Trade channel, log channel, ticket category | Seeing the channels |
| Send Messages | Trade channel, log channel, tickets | Posts, panel, ticket messages |
| Embed Links | Trade channel, log channel | Trade posts, profiles and reports are embeds |
| Attach Files | Log channel, tickets | Ticket transcripts |
| Read Message History | Tickets | Building transcripts |
| Manage Channels | Ticket category (category B) | Creating and deleting ticket channels |
| Manage Roles | Ticket category (category B) | Setting who can see each ticket. Discord requires it to set channel overwrites. |

The bot does not need Administrator, Kick or Ban, and it never changes member roles.

Notes:

- Make sure the bot's role is allowed in the trade channel, the log channel and the ticket
  category, not only on the server as a whole. Channel-level denies override server permissions.
- **Call Staff** pings the staff role. Discord only notifies a role that is *mentionable*, or
  when the bot has *Mention Everyone*. Either make the staff role mentionable, or give the bot
  that permission. The bot only ever allows a ping for the staff role, never for anything a
  user typed.

## Safety

- Mentions are off by default (`AllowedMentions.none()`). `@everyone`, `@here`, and user or
  role mentions typed into item names, notes, comments or reports are escaped and never ping.
  The only intentional pings are the two traders and the staff role in their own ticket.
- Slow work (creating channels, imports, transcripts) answers Discord first, then continues.
- Every SQL statement is parameterized.
- Two people accepting the same trade at once get one ticket.

## Tests

```sh
pip install -r requirements.txt
python -m unittest discover -s tests -t .
```

`tests/test_e2e_flow.py` runs the whole bot against a fake Discord: real bot, real cogs, real
SQLite, discord.py's own button routing. It restarts the bot in the middle of a trade to prove
posts and tickets keep working, and checks permissions, Discord size limits and mention safety.

## Project layout

```
bot.py            starts the bot, loads cogs, syncs commands to GUILD_ID
config.py         reads the environment
setup.bat         Windows helper: asks for the values, writes .env, runs docker compose
database.py       all SQL (SQLite at data/bot.db)
cogs/admin.py     catalog and /setup commands
cogs/trades.py    the builder and trade posts
cogs/tickets.py   tickets, vouching, cancel/resolve/close
cogs/profiles.py  profiles and leaderboard
cogs/extras.py    search, wishlists, reports, bans, stats, expiry
```
