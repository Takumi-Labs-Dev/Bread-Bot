# Bread

A global Discord trading bot. Anyone can invite it, an administrator runs one command, and
Bread builds its own categories, channels and staff role. Members post trades from a panel,
others accept them, and each accepted trade gets a private ticket channel where both traders
vouch for each other. Built with Python 3.12, discord.py 2.x, aiosqlite and SQLite.

<p align="center"><img src="assets/panel_banner.png" alt="Bread" width="600"></p>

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
- **Works in any number of servers.** The token is the only setting. Each server's channels
  are stored by ID, so renaming or moving them changes nothing.
- **Pixel-art look.** A cozy bakery theme with its own pixel emoji (a gift, magnifier, star,
  hourglass, shield and more). At startup Bread uploads them to the bot's *application emojis*,
  which work in every server with nothing for server owners to install. If that fails, plain
  Unicode emoji are used instead.
- **Embeds with banners.** The panel, every trade post and every ticket have their own banner
  (pixel art drawn by `tools/make_assets.py`). `/setup banner` swaps in your own image.

## Slash commands

| Command | Who | What it does |
| --- | --- | --- |
| `/item add`, `/item rename`, `/item remove`, `/item list` | Staff | Manage the catalog |
| `/item import` | Staff | Import a `.txt` file with one `Weapons > Assault > M4A1` per line |
| `/setup start` | Administrators, Manage Server | Build everything (see below). Safe to run again. |
| `/setup panel` | Staff | Post the *Create Trade* panel again |
| `/setup banner` | Staff | Use your own banner image everywhere, or `default` to go back |
| `/tradeban`, `/tradeunban` | Staff | Ban or unban a member from trading |
| `/profile`, `/leaderboard`, `/stats` | Everyone | Vouches, ratings, ranks and server totals |
| `/search`, `/mytrades` | Everyone | Find open trades, list your own |
| `/wishlist add`, `/wishlist remove`, `/wishlist list` | Everyone | Get a DM when an item is posted |
| `/report` | Everyone | Send a report to the log channel |

"Staff" means members with the server's staff role (made by `/setup start`) or the Administrator permission.
Permissions are checked in every callback, not only by hiding buttons.

## Setup

### 1. Create the application

1. Open the [Discord Developer Portal](https://discord.com/developers/applications), create an application named **Bread** and add a **Bot**.
2. Under **Bot**, press **Reset Token** and copy it. This is the only value Bread needs.
3. Under **Bot > Privileged Gateway Intents**, turn on both of these (see [Intents](#required-intents)):
   - **Server Members Intent**
   - **Message Content Intent**
4. Turn **Public Bot** on if you want anyone to be able to invite it.
5. Upload `assets/bread_avatar.png` as the icon and `assets/bread_bot_banner.png` as the banner.

### 2. Give it the token

**On Windows, the easy way:** double-click `setup.bat`. It checks that Docker Desktop is running,
asks for the bot token, writes `.env`, then builds and starts the bot and prints the invite link.
Run it again any time to rebuild (choose **K** to keep your token, or **R** to enter a new one;
the old file is saved as `.env.bak`).

Or create a `.env` file by hand, next to `docker-compose.yml`:

```env
DISCORD_TOKEN=...
```

Never commit `.env`. It is in `.gitignore` and `.dockerignore`, so it stays out of git and out of the image.

### 3. Run it

With Docker:

```sh
docker compose up -d --build
docker compose logs -f
```

The log prints an **Invite link** with the right scopes and permissions. The database is
stored in `./data/bot.db` on the host (mounted at `/app/data`), so it survives rebuilds and
restarts.

Without Docker (Python 3.12):

```sh
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python bot.py
```

### 4. Set up a server

Add Bread with the invite link. Then an administrator (or anyone with Manage Server) runs:

```
/setup start
```

Bread builds, and remembers by ID:

| What | Default name | Who can see it |
| --- | --- | --- |
| **Category A** | 🍞 Trading | Everyone, read only |
| Trade panel channel | `trade-panel` | Everyone, read only. Holds the *Create Trade* panel. |
| Trade channel | `trades` | Everyone, read only. Every trade is posted here as an embed. |
| **Category B** | 🎫 Trade Tickets | Staff and the traders in each ticket |
| Log channel | `bread-logs` | Staff only. Transcripts, reports and bans. |
| Staff role | Bread Staff | Mentionable, so *Call Staff* can ping it |

- **Rename or move anything.** Bread tracks everything by ID, so new names change nothing.
- **Use an existing role as staff:** `/setup start staff_role:@Mods`.
- **Run it again** to repair a server: anything still there is kept, anything deleted is
  rebuilt, and the panel is replaced (never duplicated). A setup that failed halfway resumes
  where it stopped.

Then give the staff role to your moderators and fill the catalog with `/item import` (or
`/item add`). Optionally run `/setup banner` with your own image URL.

## Required intents

| Intent | Type | Why |
| --- | --- | --- |
| Server Members | Privileged | Detects traders leaving the server and resolves members for tickets and profiles |
| Message Content | Privileged | Ticket transcripts include what people wrote |
| Guilds (default) | Standard | Channels, roles and slash commands |

Both privileged intents must be switched on in the Developer Portal. Without them the bot
stops at startup and logs which one is missing. A bot that is in 100 or more servers must be verified by Discord to keep using privileged
intents, so a widely shared Bread needs that verification. Below 100 servers, switching them
on in the portal is enough.

## Bot permissions

The invite link in the log already asks for these. The permission integer is `268553232`.

| Permission | Where | Used for |
| --- | --- | --- |
| View Channels | Trade channel, log channel, ticket category | Seeing the channels |
| Send Messages | Trade channel, log channel, tickets | Posts, panel, ticket messages |
| Embed Links | Trade channel, log channel | Trade posts, profiles and reports are embeds |
| Attach Files | Panel, trade channel, tickets, log channel | The banner images and ticket transcripts |
| Read Message History | Tickets | Building transcripts |
| Manage Channels | Server | `/setup start` builds the categories and channels, and tickets are created and deleted |
| Manage Roles | Server | `/setup start` creates the staff role, and each ticket sets who can see it |

The bot does not need Administrator, Kick or Ban, and it never changes member roles.

Notes:

- If you later add your own channel-level denies, keep the bot allowed in the trade
  channels, the log channel and the ticket category. Channel denies override server permissions.
- **Call Staff** pings the staff role. The role `/setup start` creates is mentionable. If you
  pick your own role with `staff_role`, make it mentionable or give the bot *Mention Everyone*.
  The bot only ever allows a ping for the staff role, never for anything a user typed.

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

`tests/test_setup_flow.py` covers `/setup start` from a server where nothing exists: what it
builds, who can see what, renames, re-runs, a failure halfway and the banner files.
`tests/test_e2e_flow.py` runs the whole bot against a fake Discord: real bot, real cogs, real
SQLite, discord.py's own button routing. It restarts the bot in the middle of a trade to prove
posts and tickets keep working, and checks permissions, Discord size limits and mention safety.

## Project layout

```
bot.py            starts the bot, loads cogs, syncs global commands, logs the invite link
config.py         the token, and the per-server settings type
branding.py       banner files, colours and footer shared by every embed
setup.bat         Windows helper: asks for the token, writes .env, runs docker compose
database.py       all SQL (SQLite at data/bot.db)
cogs/admin.py     catalog, /setup start, the panel and the banner command
cogs/trades.py    the builder and trade posts
cogs/tickets.py   tickets, vouching, cancel/resolve/close
cogs/profiles.py  profiles and leaderboard
cogs/extras.py    search, wishlists, reports, bans, stats, expiry
assets/           the panel, trade and ticket banners (sent with the messages), the avatar and
                  bot banner for the Developer Portal, and emoji/ (the pixel emoji set)
tools/make_assets.py   redraws everything in assets/ (needs only Pillow)
```
